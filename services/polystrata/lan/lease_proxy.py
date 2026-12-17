"""Run the private Nginx listener only for a ready PolyStrata lease."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import signal
import sqlite3
import subprocess
import threading

DB = Path("/srv/ai-data/state/platform/platform.sqlite3")
SOCKET = Path("/run/gnuvil-polystrata/lifecycle.sock")
NGINX = ["/usr/sbin/nginx", "-c", "/etc/gnuvil-ai/polystrata-lan-proxy.conf", "-g", "daemon off;"]


def current_lease(db_path=DB, lifecycle=SOCKET):
    try:
        if not lifecycle.is_socket() or lifecycle.is_symlink():
            return None
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            rows = db.execute("""
                SELECT l.id, l.expires_at, b.workload
                FROM leases l JOIN builtin_gpu_leases b ON b.lease_id=l.id
                WHERE l.service_id='builtin:polystrata' AND b.service='polystrata'
                  AND l.status='ready' AND NOT EXISTS (
                    SELECT 1 FROM gpu_lease_events e
                    WHERE e.lease_id=l.id AND e.event='release_requested')
                LIMIT 2
            """).fetchall()
        if len(rows) != 1:
            return None
        lease_id, expires, proof = rows[0]
        if datetime.fromisoformat(expires) <= datetime.now(timezone.utc):
            return None
        target = json.loads(proof)["targets"]["polystrata"]
        if isinstance(target, list) and len(target) == 3 and all(isinstance(v, str) and v for v in target):
            return lease_id, target
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        # Missing, unreadable or incomplete controller state must close access.
        return None


def serve(stop):
    child = owner = None
    try:
        while not stop.is_set():
            lease = current_lease()
            if child and child.poll() is not None:
                raise RuntimeError("LAN proxy exited unexpectedly")
            if child and owner != lease:
                # Nginx closes listeners on QUIT but finishes active SSE responses.
                child.send_signal(signal.SIGQUIT)
                child.wait()
                child = owner = None
                print("LAN listener closed", flush=True)
                continue
            if lease and not child:
                child = subprocess.Popen(NGINX)
                owner = lease
                print("Starting LAN listener for lease", lease[0], flush=True)
            stop.wait(0.5)
    finally:
        if child and child.poll() is None:
            child.send_signal(signal.SIGQUIT)
            child.wait()


if __name__ == "__main__":
    stopping = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGQUIT):
        signal.signal(sig, lambda *_: stopping.set())
    serve(stopping)
