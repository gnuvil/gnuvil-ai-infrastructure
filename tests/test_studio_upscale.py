"""Studio's image upscaling: model choice, workflow and the size limits of /api/upscale."""
import sys
import tempfile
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
    from PIL import Image
    from app.api import upscale
    from app.services.workflow_service import build_upscale_workflow
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    HTTPException = Image = upscale = build_upscale_workflow = None

MODELS = ["RealESRGAN_x4plus.pth", "RealESRGAN_x4plus_anime_6B.pth"]


@unittest.skipIf(upscale is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class UpscaleHelpersTests(unittest.TestCase):
    def test_native_scale_is_read_from_the_name(self):
        for name, scale in (("RealESRGAN_x4plus_anime_6B.pth", 4), ("RealESRGAN_x2plus.pth", 2),
                            ("4x-UltraSharp.pth", 4), ("2xNomosUni.safetensors", 2),
                            ("realesr-general-x4v3.pth", 4), ("mystery.pth", 4)):
            self.assertEqual(upscale.native_scale(name), scale, name)

    def test_anime_model_is_preferred_and_unknown_names_are_refused(self):
        self.assertEqual(upscale.pick_model(MODELS, None), "RealESRGAN_x4plus_anime_6B.pth")
        self.assertEqual(upscale.pick_model(MODELS, "RealESRGAN_x4plus.pth"), "RealESRGAN_x4plus.pth")
        for models, wanted in ((MODELS, "other.pth"), ([], None)):
            with self.assertRaises(HTTPException) as caught:
                upscale.pick_model(models, wanted)
            self.assertEqual(caught.exception.status_code, 400)

    def test_workflow_resizes_a_4x_model_down_to_2x(self):
        wf = build_upscale_workflow("in.png", "m_x4.pth", 0.5)
        self.assertEqual(wf["3"]["class_type"], "ImageUpscaleWithModel")
        self.assertEqual(wf["4"]["inputs"]["scale_by"], 0.5)
        self.assertEqual(wf["9"]["inputs"]["images"], ["4", 0])
        wf = build_upscale_workflow("in.png", "m_x4.pth", 1.0)
        self.assertNotIn("4", wf)
        self.assertEqual(wf["9"]["inputs"]["images"], ["3", 0])


@unittest.skipIf(upscale is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class UpscaleEndpointTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        client = patch.object(upscale, "comfyui_client").start()
        client.is_available = AsyncMock(return_value=True)
        client.get_upscale_models = AsyncMock(return_value=MODELS)
        client.get_checkpoints = AsyncMock(return_value=[])
        patch.object(upscale.db, "recent_image_models", return_value=[]).start()
        client.upload_image = AsyncMock(return_value={"name": "upscale_src.png"})
        self.create = patch.object(upscale.db, "create_generation", return_value=77).start()
        self.enqueue = patch.object(upscale.queue_service, "enqueue", AsyncMock()).start()
        patch.object(upscale, "log_generation_request").start()
        self.addCleanup(patch.stopall)

    def source(self, width, height):
        path = self.dir / f"src_{width}x{height}.png"
        Image.new("RGB", (width, height)).save(path)
        patch.object(upscale.db, "get_generation", return_value={
            "id": 5, "image_path": f"/outputs/{path.name}", "media_type": "image", "model": None, "prompt": "1girl"}).start()
        patch.object(upscale.output_files, "find_result", return_value=path).start()

    async def test_generation_is_queued_at_the_requested_size(self):
        self.source(100, 150)
        result = await upscale.upscale(scale=2, model=None, source_generation_id=5, file=None)
        self.assertEqual(result.generation_id, 77)
        kwargs = self.create.call_args.kwargs
        self.assertEqual((kwargs["width"], kwargs["height"], kwargs["parent_image_id"]), (200, 300, 5))
        self.assertTrue(kwargs["prompt"].startswith("[업스케일 x2]"))
        workflow = self.enqueue.call_args.args[1]
        self.assertEqual(workflow["2"]["inputs"]["model_name"], "RealESRGAN_x4plus_anime_6B.pth")
        self.assertEqual(workflow["4"]["inputs"]["scale_by"], 0.5)

    async def test_result_larger_than_the_limit_is_refused_with_a_hint(self):
        self.source(1216, 832)
        with self.assertRaises(HTTPException) as caught:
            await upscale.upscale(scale=4, model=None, source_generation_id=5, file=None)
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("2배", caught.exception.detail)
        self.enqueue.assert_not_awaited()

    async def test_bad_factor_or_source_is_refused(self):
        self.source(100, 100)
        for kwargs in ({"scale": 3, "source_generation_id": 5}, {"scale": 2, "source_generation_id": None}):
            with self.assertRaises(HTTPException) as caught:
                await upscale.upscale(model=None, file=None, **kwargs)
            self.assertEqual(caught.exception.status_code, 400)
        self.enqueue.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
