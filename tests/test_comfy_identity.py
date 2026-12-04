"""Integration of the pinned PromptQueue hook with authenticated HTTP requests."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
except ModuleNotFoundError:
    web = None

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("comfy_identity_test", ROOT / "services/comfyui/gnuvil_lifecycle/lifecycle.py")
comfy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(comfy)


@unittest.skipIf(web is None, "requires ComfyUI's aiohttp dependency")
class ComfyIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_prompt_actor_is_bound_to_request_and_headers_are_consumed(self):
        class Queue:
            def __init__(self):
                self.mutex = threading.RLock()
                self.queue = []
                self.currently_running = {}

            def put(self, item):
                self.queue.append(item)

            def get_tasks_remaining(self):
                return len(self.queue) + len(self.currently_running)

        app = web.Application()
        server = SimpleNamespace(app=app, prompt_queue=Queue(), queue_updated=lambda: None)
        seen = []

        async def prompt(request):
            seen.append(dict(request.headers))
            server.prompt_queue.put((1, (await request.json())["id"]))
            return web.json_response({"ok": True})

        app.router.add_post("/prompt", prompt)
        with tempfile.TemporaryDirectory() as directory, patch.object(comfy, "IDENTITY_TOKEN", "s" * 48):
            socket_path = Path(directory) / "lifecycle.sock"
            comfy.install(server, socket_path)
            client = TestClient(TestServer(app))
            try:
                await client.start_server()
            except PermissionError:
                self.skipTest("Sandbox denies local sockets")
            try:
                headers = {"X-Identity-Token": "s" * 48, "X-Authentik-Uid": "user-a", "X-Authentik-Name": "Alice"}
                async with client.post("/prompt", headers=headers, json={"id": "prompt-a"}) as response:
                    self.assertEqual(response.status, 200)
                self.assertNotIn("X-Identity-Token", seen[0])
                self.assertNotIn("X-Authentik-Uid", seen[0])
                reader, writer = await asyncio.open_unix_connection(str(socket_path))
                writer.write(b"GET /state HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                await writer.drain()
                response = await reader.read()
                writer.close()
                await writer.wait_closed()
                body = json.loads(response.split(b"\r\n\r\n", 1)[1])
                self.assertEqual(body["activity"]["active_users"][0]["uid"], "user-a")
                self.assertEqual(body["activity"]["active_users"][0]["queued"], 1)
            finally:
                await client.close()
