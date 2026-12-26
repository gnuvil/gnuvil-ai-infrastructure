"""Studio's operator-only Qwen-Image-Edit merge (Lightning and NSFW LoRAs baked in, e.g. Qwen-Rapid-AIO)."""
import asyncio
import io
import sys
import tempfile
from pathlib import Path
from unittest import mock
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from fastapi import HTTPException
    from PIL import Image
    from starlette.datastructures import UploadFile
    from app.api import qwen
    from app.models.schemas import LoRAConfig, QwenEditParams
    from app.services import lifecycle, uploads
    from app.services.workflow_service import build_qwen_edit_workflow
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    HTTPException = Image = UploadFile = qwen = None
    LoRAConfig = QwenEditParams = lifecycle = uploads = build_qwen_edit_workflow = None

T2I = "qwen-image-Q4_K_S.gguf"
EDIT = "qwen-image-edit-2511-Q4_K_S.gguf"
MERGE = "Qwen-Rapid-AIO-NSFW-v19_Q4_0.gguf"  # sorts before the others, has "qwen" and no "edit"
REGULAR = "qwen_2.5_vl_7b_fp8_scaled.safetensors"
ABLIT = "qwen_2.5_vl_7b_abliterated_bf16.safetensors"
LIGHTNING = "Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16.safetensors"
OPERATOR = "121214"


def png():
    out = io.BytesIO()
    Image.new("RGB", (64, 96), "red").save(out, "PNG")
    return out.getvalue()


@unittest.skipIf(qwen is None, "requires Studio's dependencies")
class MergeChoiceTests(unittest.TestCase):
    def test_merges_are_never_the_regular_models(self):
        unets = [MERGE, T2I, EDIT, "Wan2.2-I2V-A14B-HighNoise-Q4_K_S.gguf"]
        self.assertEqual(qwen.qwen_unets(unets, "t2i"), [T2I])
        self.assertEqual(qwen.qwen_unets(unets, "edit"), [EDIT])
        self.assertEqual(qwen.qwen_unets(unets, "merge"), [MERGE])

    def test_merge_drops_lightning_and_uses_four_steps(self):
        loras = [LoRAConfig(name=LIGHTNING, weight=1.0), LoRAConfig(name="qwen-style.safetensors", weight=0.7)]
        kept, steps, cfg = qwen.apply_merge(loras)
        self.assertEqual([l.name for l in kept], ["qwen-style.safetensors"])
        self.assertEqual((steps, cfg), (4, 1.0))

    def test_workflow_takes_the_merge_sampler_and_shift(self):
        params = QwenEditParams(prompt="p", seed=1, steps=4, cfg=1.0)
        plain, _ = build_qwen_edit_workflow(params, EDIT, REGULAR, "vae", "main.png", 848, 1232)
        self.assertEqual((plain["3"]["inputs"]["sampler_name"], plain["3"]["inputs"]["scheduler"]), ("euler", "simple"))
        self.assertEqual(plain["12"]["inputs"]["shift"], 3.1)
        merged, _ = build_qwen_edit_workflow(
            params, MERGE, ABLIT, "vae", "main.png", 848, 1232, sampler=("euler_ancestral", "beta"), shift=1.15
        )
        self.assertEqual((merged["3"]["inputs"]["sampler_name"], merged["3"]["inputs"]["scheduler"]), ("euler_ancestral", "beta"))
        self.assertEqual(merged["12"]["inputs"]["shift"], 1.15)


@unittest.skipIf(qwen is None, "requires Studio's dependencies")
class MergeEndpointTests(unittest.TestCase):
    def setUp(self):
        client = mock.Mock()
        client.is_available = mock.AsyncMock(return_value=True)
        client.get_gguf_unets = mock.AsyncMock(return_value=[MERGE, T2I, EDIT])
        client.get_text_encoders = mock.AsyncMock(return_value=[REGULAR, ABLIT])
        client.get_vaes = mock.AsyncMock(return_value=["qwen_image_vae.safetensors"])
        client.get_loras = mock.AsyncMock(return_value=[LIGHTNING])

        async def upload(name, content, overwrite=True):
            return {"name": name, "subfolder": "", "type": "input"}

        client.upload_image = upload
        self.enqueued = []

        async def enqueue(gid, workflow, **kwargs):
            self.enqueued.append(workflow)

        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            mock.patch.object(qwen, "comfyui_client", client),
            mock.patch.object(uploads, "UPLOADS_DIR", Path(self.tmp.name)),
            mock.patch.object(qwen.queue_service, "enqueue", enqueue),
            mock.patch.object(qwen.db, "create_generation", return_value=77),
            mock.patch.object(qwen, "log_generation_request"),
            mock.patch("app.api.admin.GPU_ADMINS", frozenset({OPERATOR})),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def as_actor(self, username, call):
        actor = {"uid": "u1", "username": username, "name": username} if username else None
        token = lifecycle.CURRENT_ACTOR.set(actor)
        try:
            return asyncio.run(call())
        finally:
            lifecycle.CURRENT_ACTOR.reset(token)

    def edit(self, username, merge):
        return self.as_actor(username, lambda: qwen.qwen_edit(
            prompt="change the outfit", seed=1, steps=20, cfg=4.0, loras="[]", parent_image_id=None,
            source_generation_id=None, fast=True, merge=merge, ref_generation_ids="",
            file=UploadFile(io.BytesIO(png()), filename="image.png"), refs=None,
        ))

    def test_only_operators_see_the_merge(self):
        self.assertEqual(self.as_actor(OPERATOR, qwen.qwen_models)["edit_merge"], MERGE)
        self.assertIsNone(self.as_actor("member1", qwen.qwen_models)["edit_merge"])
        self.assertIsNone(self.as_actor(None, qwen.qwen_models)["edit_merge"])

    def test_members_are_refused(self):
        for username in ("member1", None):
            with self.assertRaises(HTTPException) as refused:
                self.edit(username, merge=True)
            self.assertEqual(refused.exception.status_code, 403)
        self.assertEqual(self.enqueued, [])

    def test_operator_merge_edit(self):
        self.edit(OPERATOR, merge=True)
        workflow = self.enqueued[0]
        self.assertEqual(workflow["4"]["inputs"]["unet_name"], MERGE)
        self.assertEqual(workflow["11"]["inputs"]["clip_name"], ABLIT)
        sampler = workflow["3"]["inputs"]
        self.assertEqual((sampler["steps"], sampler["cfg"], sampler["sampler_name"], sampler["scheduler"]), (4, 1.0, "euler_ancestral", "beta"))
        self.assertEqual(workflow["12"]["inputs"]["model"], ["4", 0])  # no Lightning LoRA on top of the merge
        self.assertEqual(workflow["12"]["inputs"]["shift"], 1.15)

    def test_regular_edit_still_uses_the_official_model(self):
        self.edit("member1", merge=False)
        workflow = self.enqueued[0]
        self.assertEqual(workflow["4"]["inputs"]["unet_name"], EDIT)
        self.assertEqual(workflow["11"]["inputs"]["clip_name"], REGULAR)
        self.assertEqual(workflow["3"]["inputs"]["sampler_name"], "euler")


if __name__ == "__main__":
    unittest.main()
