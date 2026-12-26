"""Verify Studio's GPU unload is limited to the configured Authentik usernames."""
import sys
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from fastapi import HTTPException
    from app.api import admin
    from app.services import lifecycle, vram_manager
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    HTTPException = admin = lifecycle = vram_manager = None


@unittest.skipIf(admin is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class StudioGpuAdminTests(unittest.IsolatedAsyncioTestCase):
    ADMIN = {"uid": "u-1", "name": "Admin", "username": "121214"}
    OTHER = {"uid": "u-2", "name": "Other", "username": "someone"}

    def as_actor(self, actor):
        token = lifecycle.CURRENT_ACTOR.set(actor)
        self.addCleanup(lifecycle.CURRENT_ACTOR.reset, token)

    def setUp(self):
        patcher = patch.object(admin, "GPU_ADMINS", frozenset({"121214"}))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = patch.object(admin, "comfyui_client").start()
        self.client.is_available = AsyncMock(return_value=True)
        self.client.free_memory = AsyncMock(return_value=True)
        self.client.stop_all = AsyncMock()
        self.queue = patch.object(admin, "queue_service").start()
        self.queue.get_queue_snapshot.return_value = {"current": None, "queued": []}
        self.queue.request_cancel = AsyncMock(return_value=True)
        # The first reading in a test is the loaded model (7000 MB), later ones after unloading (400 MB).
        self.loaded = True

        def reading():
            used, self.loaded = (7000 if self.loaded else 400), False
            return vram_manager.VramStatus(used, 16384)

        patch.object(admin.vram_manager, "read_vram", AsyncMock(side_effect=reading)).start()
        patch.object(admin.asyncio, "sleep", AsyncMock()).start()
        self.addCleanup(patch.stopall)

    async def test_me_reports_permission_per_user(self):
        self.as_actor(None)
        self.assertEqual(await admin.me(), {"user": None, "can_unload_gpu": False, "is_operator": False})
        self.as_actor(self.OTHER)
        self.assertFalse((await admin.me())["can_unload_gpu"])
        self.as_actor(self.ADMIN)
        self.assertTrue((await admin.me())["can_unload_gpu"])

    async def test_unload_refused_without_allowed_identity(self):
        for actor in (None, self.OTHER):
            self.as_actor(actor)
            with self.assertRaises(HTTPException) as caught:
                await admin.unload_gpu(admin.UnloadRequest())
            self.assertEqual(caught.exception.status_code, 403)
        self.client.free_memory.assert_not_awaited()

    async def test_empty_admin_list_refuses_everyone(self):
        self.as_actor(self.ADMIN)
        with patch.object(admin, "GPU_ADMINS", frozenset()):
            with self.assertRaises(HTTPException) as caught:
                await admin.unload_gpu(admin.UnloadRequest())
        self.assertEqual(caught.exception.status_code, 403)

    async def test_idle_unload_reports_vram_drop(self):
        self.as_actor(self.ADMIN)
        result = await admin.unload_gpu(admin.UnloadRequest())
        self.assertEqual((result["status"], result["vram_before_mb"], result["vram_after_mb"]), ("unloaded", 7000, 400))
        self.client.free_memory.assert_awaited_once()
        self.client.stop_all.assert_not_awaited()

    async def test_busy_unload_waits_unless_jobs_are_stopped(self):
        self.as_actor(self.ADMIN)
        # The running job also stays in `queued`; it must be counted once.
        self.queue.get_queue_snapshot.return_value = {"current": 5, "queued": [5, 6]}
        result = await admin.unload_gpu(admin.UnloadRequest(stop_jobs=False))
        self.assertEqual((result["status"], result["waiting_jobs"]), ("scheduled", 2))
        self.queue.request_cancel.assert_not_awaited()

        result = await admin.unload_gpu(admin.UnloadRequest(stop_jobs=True))
        self.assertEqual((result["status"], result["cancelled"]), ("unloaded", [5, 6]))
        self.client.stop_all.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
