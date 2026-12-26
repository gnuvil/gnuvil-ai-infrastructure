"""Studio's Qwen-Image-Edit with up to two extra pictures (Picture 2 and 3), e.g. an outfit to put on a character."""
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
    from app.models.schemas import QwenEditParams
    from app.services import uploads
    from app.services.workflow_service import build_qwen_edit_workflow
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    HTTPException = Image = UploadFile = qwen = None
    QwenEditParams = uploads = build_qwen_edit_workflow = None


def png(color="red", size=(64, 96)):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


@unittest.skipIf(qwen is None, "requires Studio's dependencies")
class EditGraphTests(unittest.TestCase):
    def build(self, refs):
        params = QwenEditParams(prompt="put the outfit from Picture 2 on the character in Picture 1", seed=1, steps=4, cfg=1.0)
        workflow, _ = build_qwen_edit_workflow(params, "edit.gguf", "enc.safetensors", "vae.safetensors", "main.png", 848, 1232, ref_names=refs)
        return workflow

    def test_one_picture_graph_is_unchanged(self):
        workflow = self.build([])
        for encode in ("6", "7"):
            self.assertEqual(workflow[encode]["inputs"]["image1"], ["13", 0])
            self.assertNotIn("image2", workflow[encode]["inputs"])

    def test_refs_become_picture_2_and_3_of_both_encoders(self):
        workflow = self.build(["outfit.png", "hat.png"])
        for encode in ("6", "7"):
            inputs = workflow[encode]["inputs"]
            loaded = [workflow[inputs[f"image{i}"][0]]["inputs"]["image"] for i in (1, 2, 3)]
            self.assertEqual(loaded, ["main.png", "outfit.png", "hat.png"])

    def test_more_than_three_pictures_is_refused(self):
        with self.assertRaises(ValueError):
            self.build(["a.png", "b.png", "c.png"])


@unittest.skipIf(qwen is None, "requires Studio's dependencies")
class EditEndpointRefsTests(unittest.TestCase):
    def setUp(self):
        self.uploaded = []
        client = mock.Mock()
        client.is_available = mock.AsyncMock(return_value=True)
        client.get_gguf_unets = mock.AsyncMock(return_value=["qwen-image-edit-2511-Q4_K_S.gguf"])
        client.get_text_encoders = mock.AsyncMock(return_value=["qwen_2.5_vl_7b_fp8_scaled.safetensors"])
        client.get_vaes = mock.AsyncMock(return_value=["qwen_image_vae.safetensors"])
        client.get_loras = mock.AsyncMock(return_value=[])

        async def upload(name, content, overwrite=True):
            self.uploaded.append(name)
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
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def edit(self, refs, ref_generation_ids=""):
        return asyncio.run(qwen.qwen_edit(
            prompt="put the outfit from Picture 2 on the character in Picture 1", seed=1, steps=20, cfg=4.0, loras="[]",
            parent_image_id=None, source_generation_id=None, fast=True, merge=False, ref_generation_ids=ref_generation_ids,
            file=UploadFile(io.BytesIO(png()), filename="image.png"),
            refs=[UploadFile(io.BytesIO(content), filename=name) for name, content in refs],
        ))

    def test_refs_are_uploaded_under_their_own_names_and_wired_in(self):
        self.edit([("image.png", png("blue")), ("image.png", png("green"))])
        self.assertEqual(self.uploaded[0], "image.png")
        self.assertEqual(len(set(self.uploaded)), 3)  # pasted pictures named alike must not overwrite each other
        self.assertTrue(all(n.startswith(("qwen_ref2_", "qwen_ref3_")) for n in self.uploaded[1:]))
        workflow = self.enqueued[0]
        loaded = [workflow[workflow["6"]["inputs"][f"image{i}"][0]]["inputs"]["image"] for i in (1, 2, 3)]
        self.assertEqual(loaded, self.uploaded)

    def test_three_extra_pictures_or_a_broken_one_are_refused(self):
        with self.assertRaises(HTTPException) as too_many:
            self.edit([("a.png", png()), ("b.png", png()), ("c.png", png())])
        self.assertEqual(too_many.exception.status_code, 400)
        with self.assertRaises(HTTPException) as broken:
            self.edit([("a.png", b"not an image")])
        self.assertIn("2번", broken.exception.detail)
        with self.assertRaises(HTTPException):
            self.edit([], ref_generation_ids="12,abc")
        self.assertEqual(self.enqueued, [])


if __name__ == "__main__":
    unittest.main()
