"""Studio admission must stay closed between a successful drain and shutdown."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("studio_lifecycle_test", ROOT / "services/studio/app/backend/app/services/lifecycle.py")
lifecycle = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(lifecycle)
except ModuleNotFoundError as error:
    if error.name != "aiohttp":
        raise
    lifecycle = None


@unittest.skipIf(lifecycle is None, "requires Studio's aiohttp dependency")
class StudioLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        lifecycle.drained, lifecycle.inflight, lifecycle.idle_since = False, 0, None
        self.queue = {"current": None, "queued": []}
        app = ModuleType("app")
        services = ModuleType("app.services")
        services.queue_service = SimpleNamespace(get_queue_snapshot=lambda: self.queue,
                                                 get_activity=lambda: {"active_users": [], "unknown_running": 0, "unknown_queued": 0})
        app.services = services
        self.patcher = patch.dict(sys.modules, {"app": app, "app.services": services})
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    async def test_queued_and_postprocessing_work_prevent_drain(self):
        for queue in ({"current": None, "queued": [42]}, {"current": 42, "queued": []}):
            self.queue = queue
            self.assertEqual(lifecycle.state("drain")["drained"], False)
            self.assertTrue(lifecycle.state()["busy"])

    async def test_request_in_flight_and_admission_gate(self):
        entered, finish = asyncio.Event(), asyncio.Event()
        async def app(scope, receive, send):
            entered.set()
            await finish.wait()
        middleware = lifecycle.AdmissionMiddleware(app)
        messages = []
        async def send(message):
            messages.append(message)
        scope = {"type": "http", "method": "POST"}
        task = asyncio.create_task(middleware(scope, None, send))
        await entered.wait()
        self.assertTrue(lifecycle.state("drain")["busy"])
        self.assertFalse(lifecycle.drained)
        finish.set()
        await task
        self.assertTrue(lifecycle.state("drain")["drained"])
        await middleware(scope, None, send)
        self.assertEqual(messages[0]["status"], 503)
        self.assertFalse(lifecycle.state("resume")["drained"])

    async def test_control_socket_serves_drain_and_resume(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(lifecycle, "SOCKET", Path(directory) / "lifecycle.sock"):
            try:
                runner = await lifecycle.start_control()
            except PermissionError:
                self.skipTest("Sandbox denies local Unix socket binding")
            try:
                async def call(method, path, body=b""):
                    reader, writer = await asyncio.open_unix_connection(str(lifecycle.SOCKET))
                    writer.write(f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
                    await writer.drain()
                    data = await reader.read()
                    writer.close()
                    await writer.wait_closed()
                    return data
                self.queue = {"current": 42, "queued": []}
                body = (await call("POST", "/drain", b'{"hold":true}')).split(b"\r\n\r\n", 1)[1]
                self.assertTrue(json.loads(body)["busy"])
                self.assertTrue(json.loads(body)["drained"])
                self.queue = {"current": None, "queued": []}
                self.assertTrue(json.loads((await call("POST", "/drain", b"{}")).split(b"\r\n\r\n", 1)[1])["drained"])
                self.assertFalse(json.loads((await call("POST", "/resume")).split(b"\r\n\r\n", 1)[1])["drained"])
            finally:
                await runner.cleanup()
