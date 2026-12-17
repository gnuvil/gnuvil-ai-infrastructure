"""No model, production database, credentials or non-loopback listeners required."""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request, ProxyHandler, build_opener
from urllib.error import HTTPError

import lease_proxy


class LeaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "platform.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE leases(id, service_id, expires_at, status);
            CREATE TABLE builtin_gpu_leases(lease_id, service, workload);
            CREATE TABLE gpu_lease_events(lease_id, event);
            INSERT INTO builtin_gpu_leases VALUES(1,'polystrata','{"targets":{"polystrata":["id","image","start"]}}');
        """)
        expires = datetime.now(timezone.utc) + timedelta(hours=1)
        self.db.execute("INSERT INTO leases VALUES(1,'builtin:polystrata',?,'ready')", (expires.isoformat(),))
        self.db.commit()
        self.sock = self.root / "control"
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.bind(str(self.sock))
        self.read = lease_proxy.current_lease

    def lease(self):
        return self.read(self.path, self.sock)

    def change(self, sql):
        with self.db:
            self.db.execute(sql)

    def test_only_ready(self):
        self.assertEqual(self.lease()[0], 1)
        for state in ("starting", "queued", "draining", "stopping", "completed", "recovery_required"):
            self.change(f"UPDATE leases SET status='{state}'")
            self.assertIsNone(self.lease())

    def test_invalid_state(self):
        for sql in ("UPDATE leases SET service_id='builtin:llamacpp'",
                    "UPDATE leases SET expires_at='2020-01-01T00:00:00+00:00'",
                    "UPDATE builtin_gpu_leases SET workload=NULL",
                    "INSERT INTO gpu_lease_events VALUES(1,'release_requested')"):
            with self.subTest(sql=sql):
                with sqlite3.connect(":memory:") as copy:
                    self.db.backup(copy)
                    copy.execute(sql)
                    copy.commit()
                with patch.object(lease_proxy.sqlite3, "connect", return_value=copy):
                    self.assertIsNone(self.lease())
        self.sock.unlink()
        self.assertIsNone(self.lease())

    @unittest.skipUnless(shutil.which("nginx"), "requires nginx")
    def test_local_nginx(self):
        class Backend(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200 if self.headers.get("Authorization") == "Bearer dummy" else 401)
                self.end_headers()

        backend = HTTPServer(("127.0.0.1", 0), Backend)
        self.addCleanup(backend.server_close)
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        self.addCleanup(backend.shutdown)
        with socket.socket() as temp:
            temp.bind(("127.0.0.1", 0))
            port = temp.getsockname()[1]
        cfg = Path(__file__).with_name("nginx.conf").read_text()
        cfg = cfg.replace("user www-data;", "").replace("192.168.50.14:8093", f"127.0.0.1:{port}")
        cfg = cfg.replace("192.168.50.0/24", "127.0.0.1").replace("127.0.0.1:8093", f"127.0.0.1:{backend.server_port}")
        cfg = cfg.replace("/run/gnuvil-polystrata-lan-proxy", str(self.root))
        cfg = cfg.replace("/var/cache/gnuvil-polystrata-lan-proxy", str(self.root))
        (self.root / "nginx.conf").write_text(cfg)
        (self.root / "auth.conf").write_text('proxy_set_header Authorization "Bearer dummy";')
        command = [shutil.which("nginx"), "-p", str(self.root), "-e", "stderr", "-c", str(self.root / "nginx.conf"), "-g", "daemon off;"]
        stop = threading.Event()
        opener = build_opener(ProxyHandler({}))

        def request(path):
            req = Request(f"http://127.0.0.1:{port}" + path, headers={"Host": "192.168.50.14"})
            with opener.open(req, timeout=1) as response:
                return response.status

        def listening(expected):
            for _ in range(50):
                with socket.socket() as client:
                    if (client.connect_ex(("127.0.0.1", port)) == 0) == expected:
                        return
                time.sleep(0.05)
            self.fail(f"Expected listening={expected}")

        with patch.object(lease_proxy, "current_lease", self.lease), patch.object(lease_proxy, "NGINX", command):
            self.change("UPDATE leases SET status='starting'")
            worker = threading.Thread(target=lease_proxy.serve, args=(stop,), daemon=True)
            worker.start()
            try:
                time.sleep(0.6)
                listening(False)
                self.change("UPDATE leases SET status='ready'")
                listening(True)
                self.assertEqual(request("/v1/models"), 200)
                with self.assertRaises(HTTPError) as denied:
                    request("/api/models")
                with denied.exception as response:
                    self.assertEqual(response.code, 404)
                self.change("UPDATE leases SET status='draining'")
                listening(False)
                self.assertTrue(worker.is_alive())
            finally:
                stop.set()
                worker.join(5)
