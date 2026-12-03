"""Studio's transparent-background option, with a fake segmentation model."""
import asyncio
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/studio/app/backend"))
sys.path.insert(0, str(ROOT / "scripts"))
try:
    import numpy as np
    from PIL import Image
    from fastapi import HTTPException
    from app.api import generate as generate_api
    from app.models.schemas import GenerateRequest
    from app.services import background_removal as bg
except ModuleNotFoundError as error:
    if error.name not in {"aiohttp", "PIL", "fastapi", "pydantic", "numpy"}:
        raise
    bg = None

CHECKPOINT = "NoobAI-XL-Vpred-v1.0.safetensors"


def centre_box_model(batch):
    """Fake model: the subject is the middle third of the 1024 square."""
    size = batch.shape[-1]
    mask = np.zeros((1, 1, size, size), dtype=np.float32)
    mask[..., size // 3:2 * size // 3, size // 3:2 * size // 3] = 1.0
    return mask


@unittest.skipIf(bg is None, "requires Studio's FastAPI, Pillow and numpy dependencies")
class BackgroundHelpersTests(unittest.TestCase):
    def test_portrait_is_centred_in_the_square(self):
        batch, box = bg.letterbox(Image.new("RGB", (832, 1216), "white"))
        self.assertEqual(batch.shape, (1, 3, 1024, 1024))
        self.assertEqual(box, (161, 0, 701, 1024))
        self.assertEqual(float(batch[0, 0, 0, 0]), 0.0)  # padding stays black
        self.assertAlmostEqual(float(batch[0, 0, 512, 512]), 1.0, places=5)

    def test_cut_out_keeps_size_and_makes_the_outside_transparent(self):
        out = bg.cut_out(Image.new("RGB", (832, 1216), (10, 200, 30)), centre_box_model)
        self.assertEqual((out.mode, out.size), ("RGBA", (832, 1216)))
        self.assertEqual(out.getpixel((416, 608)), (10, 200, 30, 255))
        self.assertEqual(out.getpixel((5, 5))[3], 0)

    def test_file_is_rewritten_as_png_with_alpha_and_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "x.png"
            from PIL.PngImagePlugin import PngInfo
            info = PngInfo()
            info.add_text("prompt", '{"3": {}}')
            Image.new("RGB", (64, 96), "white").save(path, pnginfo=info)

            class FakeSession:
                def get_inputs(self):
                    return [type("I", (), {"name": "img"})()]

                def run(self, _outputs, feed):
                    return [centre_box_model(feed["img"])]

            with patch.object(bg, "_get_session", return_value=FakeSession()), \
                    patch.object(bg, "_schedule_release"):
                result = asyncio.run(bg.remove_background(path))
            self.assertEqual(result, path)
            with Image.open(path) as image:
                self.assertEqual(image.mode, "RGBA")
                self.assertEqual(image.text.get("prompt"), '{"3": {}}')
                self.assertEqual(image.getpixel((0, 0))[3], 0)


@unittest.skipIf(bg is None, "requires Studio's FastAPI, Pillow and numpy dependencies")
class GenerateTransparentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enqueue = AsyncMock()
        for target, attrs in (
            (generate_api.comfyui_client, {"is_available": AsyncMock(return_value=True),
                                           "get_checkpoints": AsyncMock(return_value=[CHECKPOINT])}),
            (generate_api.queue_service, {"enqueue": self.enqueue, "publish_stage": AsyncMock()}),
        ):
            for name, value in attrs.items():
                p = patch.object(target, name, value)
                p.start()
                self.addCleanup(p.stop)
        p = patch.object(generate_api.db, "create_generation", return_value=7)
        p.start()
        self.addCleanup(p.stop)

    async def test_missing_model_is_refused_before_anything_is_queued(self):
        with patch.object(bg, "available", return_value=False):
            with self.assertRaises(HTTPException) as caught:
                await generate_api.generate(GenerateRequest(prompt="1girl", checkpoint=CHECKPOINT,
                                                            transparent_background=True))
        self.assertEqual(caught.exception.status_code, 503)
        self.enqueue.assert_not_awaited()

    async def test_transparent_request_queues_a_cut_after_generation(self):
        with patch.object(bg, "available", return_value=True), \
                patch.object(bg, "remove_background", AsyncMock(side_effect=lambda p: p.with_name("cut.png"))):
            await generate_api.generate(GenerateRequest(prompt="1girl", checkpoint=CHECKPOINT,
                                                        transparent_background=True))
            post_process = self.enqueue.await_args.args[2]
            self.assertIsNotNone(post_process)
            self.assertEqual(await post_process(Path("/tmp/a.png")), Path("/tmp/cut.png"))
        generate_api.queue_service.publish_stage.assert_awaited_once_with(7, "배경 지우는 중")

    async def test_plain_request_has_no_post_process(self):
        await generate_api.generate(GenerateRequest(prompt="1girl", checkpoint=CHECKPOINT))
        self.assertIsNone(self.enqueue.await_args.args[2])


if __name__ == "__main__":
    unittest.main()
