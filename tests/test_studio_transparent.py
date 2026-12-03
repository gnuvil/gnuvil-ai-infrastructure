"""Studio's transparent-background option: the ToonOut node is added to the txt2img workflow."""
import sys
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/studio/app/backend"))
sys.path.insert(0, str(ROOT / "scripts"))
try:
    from fastapi import HTTPException
    from app.api import generate as generate_api
    from app.models.schemas import GenerateRequest
    from app.services import workflow_service
except ModuleNotFoundError as error:
    if error.name not in {"aiohttp", "PIL", "fastapi", "pydantic"}:
        raise
    generate_api = None

CHECKPOINT = "NoobAI-XL-Vpred-v1.0.safetensors"
TOONOUT = "birefnet_finetuned_toonout.pth"


def object_info(models):
    info = {"CheckpointLoaderSimple": {}}
    if models is not None:
        info["GnuvilToonOutCutout"] = {"input": {"required": {"image": ["IMAGE"], "model_name": [models]}}}
    return info


@unittest.skipIf(generate_api is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class TransparentWorkflowTests(unittest.TestCase):
    def test_cutout_sits_between_the_last_image_and_save(self):
        req = GenerateRequest(prompt="1girl", checkpoint=CHECKPOINT, transparent_background=True)
        workflow, _ = workflow_service.build_txt2img_workflow(req, TOONOUT)
        cut = [k for k, v in workflow.items() if v["class_type"] == "GnuvilToonOutCutout"]
        self.assertEqual(len(cut), 1)
        self.assertEqual(workflow[cut[0]]["inputs"], {"image": ["8", 0], "model_name": TOONOUT})
        self.assertEqual(workflow["9"]["inputs"]["images"], [cut[0], 0])

    def test_plain_request_has_no_cutout(self):
        workflow, _ = workflow_service.build_txt2img_workflow(GenerateRequest(prompt="1girl", checkpoint=CHECKPOINT), TOONOUT)
        self.assertNotIn("GnuvilToonOutCutout", [v["class_type"] for v in workflow.values()])
        self.assertEqual(workflow["9"]["inputs"]["images"], ["8", 0])


@unittest.skipIf(generate_api is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class GenerateTransparentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enqueue = AsyncMock()
        self.info = AsyncMock(return_value=object_info([TOONOUT]))
        for name, value in (("is_available", AsyncMock(return_value=True)),
                            ("get_checkpoints", AsyncMock(return_value=[CHECKPOINT])),
                            ("get_object_info", self.info)):
            p = patch.object(generate_api.comfyui_client, name, value)
            p.start()
            self.addCleanup(p.stop)
        for target, name, value in ((generate_api.queue_service, "enqueue", self.enqueue),
                                    (generate_api.db, "create_generation", lambda **_: 7)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def queued_cutouts(self):
        workflow = self.enqueue.await_args.args[1]
        return [v["inputs"]["model_name"] for v in workflow.values() if v["class_type"] == "GnuvilToonOutCutout"]

    async def test_transparent_request_queues_the_toonout_node(self):
        await generate_api.generate(GenerateRequest(prompt="1girl", checkpoint=CHECKPOINT, transparent_background=True))
        self.assertEqual(self.queued_cutouts(), [TOONOUT])

    async def test_missing_node_or_model_is_refused_before_queueing(self):
        for models in (None, []):
            self.info.return_value = object_info(models)
            with self.assertRaises(HTTPException) as caught:
                await generate_api.generate(GenerateRequest(prompt="1girl", checkpoint=CHECKPOINT, transparent_background=True))
            self.assertEqual(caught.exception.status_code, 503)
        self.enqueue.assert_not_awaited()

    async def test_another_file_in_the_folder_is_used_if_the_default_is_absent(self):
        self.info.return_value = object_info(["other.safetensors"])
        await generate_api.generate(GenerateRequest(prompt="1girl", checkpoint=CHECKPOINT, transparent_background=True))
        self.assertEqual(self.queued_cutouts(), ["other.safetensors"])

    async def test_plain_request_does_not_ask_comfyui_for_the_node(self):
        await generate_api.generate(GenerateRequest(prompt="1girl", checkpoint=CHECKPOINT))
        self.info.assert_not_awaited()
        self.assertEqual(self.queued_cutouts(), [])


if __name__ == "__main__":
    unittest.main()
