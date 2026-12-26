"""Verify Studio carries only proxy-authenticated actors to ComfyUI."""
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from app.services import lifecycle, queue_service
    from app.core import comfyui_client as client_module
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    web = TestServer = lifecycle = queue_service = client_module = None


@unittest.skipIf(web is None, "requires Studio's aiohttp and Pillow dependencies")
class StudioIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_trusted_actor_is_forwarded_to_comfy_only_for_job(self):
        received = []
        async def prompt(request):
            received.append(dict(request.headers))
            return web.json_response({"prompt_id": "test-prompt"})
        app = web.Application()
        app.router.add_post("/prompt", prompt)
        server = TestServer(app)
        await server.start_server()
        try:
            client = client_module.ComfyUIClient(str(server.make_url("/")).rstrip("/"))
            actor = {"uid": "user-a", "name": "홍길동", "username": "hong"}
            context = lifecycle.CURRENT_ACTOR.set(actor)
            try:
                with patch.object(client_module, "COMFY_IDENTITY_TOKEN", "t" * 48):
                    self.assertEqual(await client.queue_prompt({}, "client"), "test-prompt")
            finally:
                lifecycle.CURRENT_ACTOR.reset(context)
            self.assertEqual(received[0]["X-Authentik-Uid"], "user-a")
            self.assertEqual(received[0]["X-Authentik-Name"], "홍길동")
            self.assertEqual(received[0]["X-Identity-Token"], "t" * 48)
        finally:
            await server.close()

    async def test_queued_user_activity_is_removed_on_cancel(self):
        actor = {"uid": "user-a", "name": "Alice", "username": "alice"}
        token = lifecycle.CURRENT_ACTOR.set(actor)
        try:
            await queue_service.enqueue(987654, {})
        finally:
            lifecycle.CURRENT_ACTOR.reset(token)
        self.assertEqual(queue_service.get_activity()["active_users"][0]["uid"], "user-a")
        with patch.object(queue_service.db, "update_generation_status"):
            self.assertTrue(await queue_service.request_cancel(987654))
        self.assertEqual(queue_service.get_activity()["active_users"], [])
        queue_service._job_queue.get_nowait()
        queue_service._cancel_requested.discard(987654)
