"""Studio's queue view and who may cancel which job."""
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
    from app.api import admin, queue as queue_api
    from app.services import lifecycle, queue_service
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    HTTPException = admin = queue_api = lifecycle = queue_service = None

ALICE = {"uid": "u-alice", "name": "Alice", "username": "alice"}
BOB = {"uid": "u-bob", "name": "Bob", "username": "bob"}
ADMIN = {"uid": "u-admin", "name": "Admin", "username": "121214"}


def row(generation_id, status="queued"):
    return {"id": generation_id, "status": status, "prompt": f"prompt {generation_id}", "model": "m.safetensors",
            "media_type": "image"}


@unittest.skipIf(queue_api is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class QueueViewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # job 1 is running (it also stays in the order list), 2 is Alice's, 3 is Bob's, 4 has no known sender
        for name, value in (
            ("_current_generation_id", 1),
            ("_queue_order", [1, 2, 3, 4]),
            ("_actors", {1: (ALICE, 100), 2: (ALICE, 101), 3: (BOB, 102)}),
        ):
            patcher = patch.object(queue_service, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(queue_service.db, "get_generation", side_effect=lambda i: row(i, "running" if i == 1 else "queued"))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(queue_api.db, "get_generation", side_effect=lambda i: row(i, "running" if i == 1 else "queued"))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(admin, "GPU_ADMINS", frozenset({"121214"}))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cancel_job = patch.object(queue_service, "request_cancel", AsyncMock(return_value=True)).start()
        patch.object(queue_api.comfyui_client, "get_queue_counts", AsyncMock(return_value={"running": 1, "pending": 3})).start()
        self.addCleanup(patch.stopall)

    def as_actor(self, actor):
        token = lifecycle.CURRENT_ACTOR.set(actor)
        self.addCleanup(lifecycle.CURRENT_ACTOR.reset, token)

    async def test_detail_lists_each_job_once_in_order(self):
        self.as_actor(ALICE)
        detail = await queue_api.queue_detail()
        self.assertEqual([j["id"] for j in detail["jobs"]], [1, 2, 3, 4])
        self.assertEqual([j["state"] for j in detail["jobs"]], ["running", "queued", "queued", "queued"])
        self.assertEqual([j["position"] for j in detail["jobs"]], [0, 1, 2, 3])
        self.assertEqual(detail["comfy"], {"running": 1, "pending": 3})
        self.assertNotIn("owner", detail["jobs"][0])
        self.assertNotIn("uid", str(detail["jobs"]))  # senders are shown by name only

    async def test_detail_marks_mine_and_cancellable_per_viewer(self):
        def flags(detail):
            return [(j["mine"], j["can_cancel"]) for j in detail["jobs"]]

        self.as_actor(ALICE)
        self.assertEqual(flags(await queue_api.queue_detail()), [(True, True), (True, True), (False, False), (False, True)])
        self.as_actor(ADMIN)
        detail = await queue_api.queue_detail()
        self.assertEqual(flags(detail), [(False, True)] * 4)
        self.assertTrue(detail["viewer"]["is_admin"])
        self.as_actor(None)
        detail = await queue_api.queue_detail()
        self.assertEqual(flags(detail), [(False, False), (False, False), (False, False), (False, True)])
        self.assertIsNone(detail["viewer"]["name"])

    async def test_owner_can_cancel_own_job(self):
        self.as_actor(ALICE)
        result = await queue_api.cancel(2)
        self.assertEqual(result["status"], "cancelling")
        self.cancel_job.assert_awaited_once_with(2)

    async def test_nobody_cancels_someone_elses_job(self):
        for actor in (ALICE, None):
            self.as_actor(actor)
            with self.assertRaises(HTTPException) as caught:
                await queue_api.cancel(3)
            self.assertEqual(caught.exception.status_code, 403)
        self.cancel_job.assert_not_awaited()

    async def test_operator_account_can_cancel_any_job(self):
        self.as_actor(ADMIN)
        await queue_api.cancel(3)
        self.cancel_job.assert_awaited_once_with(3)

    async def test_job_with_unknown_sender_stays_open_to_everyone(self):
        self.as_actor(None)
        await queue_api.cancel(4)
        self.cancel_job.assert_awaited_once_with(4)

    async def test_finished_job_cannot_be_cancelled(self):
        self.as_actor(ALICE)
        with patch.object(queue_api.db, "get_generation", return_value=row(2, "completed")):
            with self.assertRaises(HTTPException) as caught:
                await queue_api.cancel(2)
        self.assertEqual(caught.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
