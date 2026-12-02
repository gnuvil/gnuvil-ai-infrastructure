"""ComfyUI accepts prompts only from Image AI Studio (internal token), not from direct users."""
import importlib.util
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
spec = importlib.util.spec_from_file_location("comfy_studio_only_test", ROOT / "services/comfyui/gnuvil_lifecycle/lifecycle.py")
comfy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(comfy)

TOKEN = "s" * 48


class Queue:
    def __init__(self):
        self.mutex = threading.RLock()
        self.queue = []
        self.currently_running = {}

    def put(self, item):
        self.queue.append(item)

    def get_tasks_remaining(self):
        return len(self.queue) + len(self.currently_running)


@unittest.skipIf(web is None, "requires ComfyUI's aiohttp dependency")
class StudioOnlyTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, *, studio_only=True, token=TOKEN):
        app = web.Application()
        server = SimpleNamespace(app=app, prompt_queue=Queue(), queue_updated=lambda: None)
        self.accepted = []

        async def prompt(request):
            self.accepted.append(request.path)
            return web.json_response({"prompt_id": "p"})

        async def stats(_request):
            return web.json_response({"ok": True})

        app.router.add_post("/prompt", prompt)
        app.router.add_post("/api/prompt", prompt)
        app.router.add_get("/system_stats", stats)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for target, value in (("STUDIO_ONLY", studio_only), ("IDENTITY_TOKEN", token)):
            patcher = patch.object(comfy, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        comfy.install(server, Path(directory.name) / "lifecycle.sock")
        app.cleanup_ctx.clear()  # the host-only Unix control socket is not under test (and not available everywhere)
        client = TestClient(TestServer(app))
        try:
            await client.start_server()
        except PermissionError:
            self.skipTest("Sandbox denies local sockets")
        self.addAsyncCleanup(client.close)
        return client

    async def test_direct_prompt_without_token_is_refused(self):
        client = await self.start()
        for path in ("/prompt", "/api/prompt"):
            async with client.post(path, json={}) as response:
                self.assertEqual(response.status, 403)
                body = await response.json()
            self.assertEqual(body["error"]["type"], "studio_only")
            self.assertIn("Studio", body["error"]["message"])
        self.assertEqual(self.accepted, [])

    async def test_browser_style_identity_headers_do_not_bypass_it(self):
        # NPM adds the person but never the internal token.
        client = await self.start()
        headers = {"X-Authentik-Uid": "user-a", "X-Authentik-Name": "Alice", "X-Authentik-Username": "alice"}
        async with client.post("/prompt", headers=headers, json={}) as response:
            self.assertEqual(response.status, 403)
        async with client.post("/prompt", headers={**headers, "X-Identity-Token": "wrong" * 10}, json={}) as response:
            self.assertEqual(response.status, 403)
        self.assertEqual(self.accepted, [])

    async def test_studio_prompt_is_accepted_with_or_without_a_person(self):
        client = await self.start()
        async with client.post("/prompt", headers={"X-Identity-Token": TOKEN}, json={}) as response:
            self.assertEqual(response.status, 200)
        person = {"X-Identity-Token": TOKEN, "X-Authentik-Uid": "user-a", "X-Authentik-Name": "Alice"}
        async with client.post("/api/prompt", headers=person, json={}) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(self.accepted, ["/prompt", "/api/prompt"])

    async def test_duplicate_token_headers_are_refused(self):
        client = await self.start()
        async with client.post("/prompt", headers=[("X-Identity-Token", TOKEN), ("X-Identity-Token", TOKEN)], json={}) as response:
            self.assertEqual(response.status, 403)

    async def test_missing_server_token_refuses_everything_while_enabled(self):
        client = await self.start(token="")
        async with client.post("/prompt", headers={"X-Identity-Token": TOKEN}, json={}) as response:
            self.assertEqual(response.status, 403)

    async def test_switch_off_accepts_direct_prompts_again(self):
        client = await self.start(studio_only=False)
        async with client.post("/prompt", json={}) as response:
            self.assertEqual(response.status, 200)

    async def test_other_requests_are_untouched(self):
        client = await self.start()
        async with client.get("/system_stats") as response:
            self.assertEqual(response.status, 200)


if __name__ == "__main__":
    unittest.main()
