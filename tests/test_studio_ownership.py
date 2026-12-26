"""Studio ownership: who may delete, watch and reuse another member's generation."""
import asyncio
import os
import sys
import tempfile
from pathlib import Path
import unittest
from unittest import mock
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from fastapi import HTTPException
    from pydantic import ValidationError
    from starlette.datastructures import Headers
    from app.api import admin, characters, gallery, models, monitor, queue as queue_api
    from app.models.schemas import GenerateRequest
    from app.services import lifecycle
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    HTTPException = ValidationError = Headers = None
    admin = characters = gallery = models = monitor = queue_api = None
    GenerateRequest = lifecycle = None

ALICE = {"uid": "u-alice", "name": "Alice", "username": "alice"}
BOB = {"uid": "u-bob", "name": "Bob", "username": "bob"}
OPERATOR = {"uid": "u-op", "name": "Admin", "username": "121214"}
OPERATOR_USERNAME = "121214"


def generation(owner_uid="u-alice", generation_id=5, status="completed"):
    return {"id": generation_id, "status": status, "owner_uid": owner_uid, "owner_name": "Alice",
            "image_path": "out.png", "media_type": "image", "prompt": "p", "negative_prompt": "",
            "loras": "[]", "model": "m", "seed": 1, "steps": 20, "cfg": 4.0, "sampler": "euler",
            "width": 1024, "height": 1024, "frames": 0, "created_at": "2026-12-25T00:00:00+00:00"}


class FakeSocket:
    """The parts of a WebSocket that ws_progress uses."""

    def __init__(self):
        self.headers = Headers({})
        self.sent = []
        self.accepted = False
        self.closed = False

    async def accept(self):
        self.accepted = True

    async def send_json(self, message):
        self.sent.append(message)

    async def close(self):
        self.closed = True


@unittest.skipIf(admin is None, "requires Studio's FastAPI and multipart dependencies")
class ActorGateTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(admin, "GPU_ADMINS", frozenset({OPERATOR_USERNAME}))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_sender_may_manage_their_own_row(self):
        self.assertTrue(admin.may_manage("u-alice", ALICE))

    def test_someone_elses_row_is_not_their_own(self):
        self.assertFalse(admin.may_manage("u-alice", BOB))

    def test_operators_may_manage_any_row(self):
        self.assertTrue(admin.may_manage("u-alice", OPERATOR))
        self.assertTrue(admin.may_manage("", OPERATOR))

    def test_a_row_with_no_owner_is_operator_only(self):
        self.assertFalse(admin.may_manage("", ALICE))
        self.assertFalse(admin.may_manage("", None))

    def test_without_an_identity_nothing_is_managed(self):
        self.assertFalse(admin.may_manage("u-alice", None))


@unittest.skipIf(admin is None, "requires Studio's FastAPI and multipart dependencies")
class ActorFromHeaderTests(unittest.TestCase):
    """The admission middleware skips WebSocket scopes, so the handshake reads identity here."""

    def test_the_handshake_identity_is_read(self):
        with mock.patch.dict(os.environ, {"STUDIO_TRUST_FORWARDED_IDENTITY": "true"}):
            headers = Headers({"x-authentik-uid": "u1", "x-authentik-name": "Alice", "x-authentik-username": "alice"})
            self.assertEqual(
                lifecycle.actor_from_headers(headers),
                {"uid": "u1", "name": "Alice", "username": "alice"},
            )

    def test_a_handshake_without_identity_has_no_actor(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(lifecycle.actor_from_headers(Headers({})))


@unittest.skipIf(admin is None, "requires Studio dependencies")
class PublicGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_history_and_detail_keep_identity_private(self):
        token = lifecycle.CURRENT_ACTOR.set(ALICE)
        self.addCleanup(lifecycle.CURRENT_ACTOR.reset, token)
        with tempfile.TemporaryDirectory() as tmp, patch.object(models.db, "DATABASE_PATH", Path(tmp) / "test.db"):
            models.db.init_db()
            gid = models.db.create_generation(prompt="shared", model="m", seed=1, steps=10,
                                              cfg=4, width=512, height=512, sampler="euler")
            stored = dict(models.db.get_generation(gid))
            self.assertEqual(stored.pop("owner_uid"), ALICE["uid"])
            self.assertEqual(stored.pop("owner_name"), ALICE["name"])
            lifecycle.CURRENT_ACTOR.set(BOB)
            with self.subTest(endpoint="history"):
                self.assertEqual((await models.get_history())["generations"], [stored])
            with self.subTest(endpoint="detail"):
                self.assertEqual(await models.get_generation(gid), stored)


@unittest.skipIf(admin is None, "requires Studio dependencies")
class PromptBoundTests(unittest.TestCase):
    def test_an_oversized_prompt_is_rejected(self):
        with self.assertRaises(ValidationError):
            GenerateRequest(prompt="x" * 8001, checkpoint="m.safetensors")

    def test_a_prompt_at_the_bound_is_accepted(self):
        self.assertEqual(len(GenerateRequest(prompt="x" * 8000, checkpoint="m.safetensors").prompt), 8000)


@unittest.skipIf(admin is None, "requires Studio's FastAPI and multipart dependencies")
class GalleryDeleteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for patcher in (
            patch.object(admin, "GPU_ADMINS", frozenset({OPERATOR_USERNAME})),
            patch.object(gallery.db, "get_generation", side_effect=lambda i: generation(generation_id=i)),
            patch.object(gallery.queue_service, "get_queue_snapshot", return_value={"current": None, "queued": []}),
            patch.object(gallery.output_files, "delete_generation_files", return_value=[]),
            patch.object(gallery.db, "delete_generation"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def as_actor(self, actor):
        token = lifecycle.CURRENT_ACTOR.set(actor)
        self.addCleanup(lifecycle.CURRENT_ACTOR.reset, token)

    async def test_the_sender_deletes_their_own_result(self):
        self.as_actor(ALICE)
        self.assertTrue((await gallery.delete_generation(5))["deleted"])
        gallery.db.delete_generation.assert_called_once_with(5)

    async def test_another_member_cannot_delete_it(self):
        self.as_actor(BOB)
        with self.assertRaises(HTTPException) as caught:
            await gallery.delete_generation(5)
        self.assertEqual(caught.exception.status_code, 403)
        gallery.db.delete_generation.assert_not_called()

    async def test_an_operator_can_delete_anything(self):
        self.as_actor(OPERATOR)
        self.assertTrue((await gallery.delete_generation(5))["deleted"])

    async def test_a_row_with_no_owner_is_operator_only(self):
        with patch.object(gallery.db, "get_generation", return_value=generation(owner_uid="")):
            self.as_actor(ALICE)
            with self.assertRaises(HTTPException) as caught:
                await gallery.delete_generation(5)
            self.assertEqual(caught.exception.status_code, 403)

    async def test_the_gallery_marks_what_this_viewer_may_delete(self):
        page = patch.object(gallery.db, "list_generations_page", return_value=([generation()], 1))
        page.start()
        self.addCleanup(page.stop)
        self.as_actor(BOB)
        self.assertFalse((await gallery.gallery())["items"][0]["can_delete"])
        self.as_actor(ALICE)
        self.assertTrue((await gallery.gallery())["items"][0]["can_delete"])


@unittest.skipIf(admin is None, "requires Studio's FastAPI and multipart dependencies")
class RequestLogGateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch.object(admin, "GPU_ADMINS", frozenset({OPERATOR_USERNAME}))
        patcher.start()
        self.addCleanup(patcher.stop)

    def as_actor(self, actor):
        token = lifecycle.CURRENT_ACTOR.set(actor)
        self.addCleanup(lifecycle.CURRENT_ACTOR.reset, token)

    async def test_members_cannot_read_or_clear_the_feed(self):
        for actor in (ALICE, BOB, None):
            self.as_actor(actor)
            with self.assertRaises(HTTPException) as caught:
                await monitor.get_request_logs()
            self.assertEqual(caught.exception.status_code, 403)
            with self.assertRaises(HTTPException) as caught:
                await monitor.delete_request_logs()
            self.assertEqual(caught.exception.status_code, 403)

    async def test_an_operator_reads_the_feed(self):
        self.as_actor(OPERATOR)
        with patch.object(monitor, "list_generation_requests", return_value=[]), \
                patch.object(monitor.db, "get_generations", return_value={}):
            self.assertEqual(await monitor.get_request_logs(), {"requests": []})


@unittest.skipIf(admin is None, "requires Studio's FastAPI and multipart dependencies")
class ProgressWatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch.object(admin, "GPU_ADMINS", frozenset({OPERATOR_USERNAME}))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def watch(self, actor, row):
        socket = FakeSocket()
        with patch.object(queue_api.db, "get_generation", return_value=row), \
                patch.object(lifecycle, "actor_from_headers", return_value=actor):
            await queue_api.ws_progress(socket, 5)
        return socket

    async def test_the_sender_streams_their_own_job(self):
        feed = asyncio.Queue()
        feed.put_nowait({"type": "completed", "image_path": "out.png"})
        with patch.object(queue_api.queue_service, "subscribe", return_value=feed), \
                patch.object(queue_api.queue_service, "unsubscribe"), \
                patch.object(queue_api.queue_service, "queue_position", return_value=None):
            socket = await self.watch(ALICE, generation(status="queued"))
        self.assertEqual([message["type"] for message in socket.sent], ["status", "completed"])

    async def test_another_member_cannot_watch_it(self):
        socket = await self.watch(BOB, generation())
        self.assertEqual(socket.sent[0]["type"], "error")
        self.assertTrue(socket.closed)

    async def test_without_an_identity_it_is_refused(self):
        socket = await self.watch(None, generation())
        self.assertEqual(socket.sent[0]["type"], "error")


@unittest.skipIf(admin is None, "requires Studio's FastAPI and multipart dependencies")
class CharacterFromGenerationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch.object(admin, "GPU_ADMINS", frozenset({OPERATOR_USERNAME}))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(characters.db, "get_generation", return_value=generation())
        patcher.start()
        self.addCleanup(patcher.stop)

    def as_actor(self, actor):
        token = lifecycle.CURRENT_ACTOR.set(actor)
        self.addCleanup(lifecycle.CURRENT_ACTOR.reset, token)

    async def test_another_members_result_cannot_become_a_character(self):
        self.as_actor(BOB)
        with self.assertRaises(HTTPException) as caught:
            await characters.character_from_generation(
                characters.FromGeneration(generation_id=5, name="Char"))
        self.assertEqual(caught.exception.status_code, 403)

    async def test_the_sender_can_save_their_own_result(self):
        self.as_actor(ALICE)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(characters, "OUTPUTS_DIR", Path(tmp)), \
                patch.object(characters, "REF_DIR", Path(tmp)), \
                patch.object(characters.chars, "create_character", return_value=1), \
                patch.object(characters.chars, "get_character", return_value={"id": 1}):
            result = await characters.character_from_generation(
                characters.FromGeneration(generation_id=5, name="Char"))
        self.assertEqual(result, {"id": 1})


if __name__ == "__main__":
    unittest.main()
