"""Studio's Qwen-Image text encoder: the abliterated one is for operators only."""
import asyncio
import sys
from pathlib import Path
from unittest import mock
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from app.api import qwen
    from app.services import lifecycle
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    qwen = lifecycle = None

REGULAR = "qwen_2.5_vl_7b_fp8_scaled.safetensors"
ABLIT = "qwen_2.5_vl_7b_abliterated_bf16.safetensors"


@unittest.skipIf(qwen is None, "requires Studio's dependencies")
class PickTextEncoderTests(unittest.TestCase):
    def test_operators_get_the_abliterated_encoder(self):
        self.assertEqual(qwen.pick_text_encoder([REGULAR, ABLIT], uncensored=True), ABLIT)
        self.assertEqual(qwen.pick_text_encoder([REGULAR], uncensored=True), REGULAR)

    def test_members_never_get_it(self):
        self.assertEqual(qwen.pick_text_encoder([ABLIT, REGULAR], uncensored=False), REGULAR)
        self.assertIsNone(qwen.pick_text_encoder([ABLIT], uncensored=False))
        self.assertIsNone(qwen.pick_text_encoder([], uncensored=True))


@unittest.skipIf(qwen is None, "requires Studio's dependencies")
class PickModelsByActorTests(unittest.TestCase):
    def pick(self, username):
        client = mock.Mock()
        client.get_gguf_unets = mock.AsyncMock(return_value=["qwen-image-Q4_K_S.gguf", "qwen-image-edit-2511-Q4_K_S.gguf"])
        client.get_text_encoders = mock.AsyncMock(return_value=[REGULAR, ABLIT, "umt5-xxl-encoder-Q5_K_M.gguf"])
        client.get_vaes = mock.AsyncMock(return_value=["qwen_image_vae.safetensors"])
        actor = {"uid": "u1", "username": username, "name": username} if username else None
        token = lifecycle.CURRENT_ACTOR.set(actor)
        try:
            with mock.patch.object(qwen, "comfyui_client", client), mock.patch("app.api.admin.GPU_ADMINS", frozenset({"121214"})):
                return asyncio.run(qwen._pick_models("edit"))
        finally:
            lifecycle.CURRENT_ACTOR.reset(token)

    def test_operator_request_uses_it_for_edit(self):
        self.assertEqual(self.pick("121214"), ("qwen-image-edit-2511-Q4_K_S.gguf", ABLIT, "qwen_image_vae.safetensors"))

    def test_member_or_unknown_request_does_not(self):
        self.assertEqual(self.pick("member1")[1], REGULAR)
        self.assertEqual(self.pick(None)[1], REGULAR)


if __name__ == "__main__":
    unittest.main()
