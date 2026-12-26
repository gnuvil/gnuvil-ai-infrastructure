"""Verify Studio's optional RescaleCFG step in the txt2img workflow."""
import sys
from pathlib import Path
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from app.models.schemas import GenerateRequest
    from app.services.workflow_service import build_txt2img_workflow
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    GenerateRequest = build_txt2img_workflow = None


def request(**overrides):
    fields = {"prompt": "1girl", "checkpoint": "noobaiXLVpred.safetensors", "seed": 1}
    fields.update(overrides)
    return GenerateRequest(**fields)


def rescale_nodes(workflow):
    return {k: v for k, v in workflow.items() if v["class_type"] == "RescaleCFG"}


@unittest.skipIf(GenerateRequest is None, "requires Studio's pydantic dependency")
class StudioCfgRescaleTests(unittest.TestCase):
    def test_default_leaves_workflow_unchanged(self):
        workflow, _ = build_txt2img_workflow(request())
        self.assertEqual(rescale_nodes(workflow), {})
        self.assertEqual(workflow["3"]["inputs"]["model"], ["10", 0])

    def test_rescale_sits_between_model_sampling_and_sampler(self):
        workflow, _ = build_txt2img_workflow(request(cfg_rescale=0.7))
        nodes = rescale_nodes(workflow)
        self.assertEqual(len(nodes), 1)
        node_id, node = next(iter(nodes.items()))
        self.assertEqual(node["inputs"], {"model": ["10", 0], "multiplier": 0.7})
        self.assertEqual(workflow["3"]["inputs"]["model"], [node_id, 0])

    def test_hires_and_detailer_use_the_rescaled_model(self):
        workflow, _ = build_txt2img_workflow(
            request(
                cfg_rescale=0.7,
                hires_fix=True,
                face_detailer=True,
                face_detailer_model="bbox/face_yolov8m.pt",
            )
        )
        node_id = next(iter(rescale_nodes(workflow)))
        samplers = [v for v in workflow.values() if v["class_type"] in {"KSampler", "FaceDetailer"}]
        self.assertGreaterEqual(len(samplers), 3)
        for sampler in samplers:
            self.assertEqual(sampler["inputs"]["model"], [node_id, 0])

    def test_lora_chain_stays_in_front_of_rescale(self):
        workflow, _ = build_txt2img_workflow(
            request(cfg_rescale=0.5, loras=[{"name": "style.safetensors", "weight": 0.6}])
        )
        node = next(iter(rescale_nodes(workflow).values()))
        self.assertEqual(node["inputs"]["model"], ["10", 0])
        lora_id = next(k for k, v in workflow.items() if v["class_type"] == "LoraLoader")
        self.assertEqual(workflow["10"]["inputs"]["model"], [lora_id, 0])

    def test_out_of_range_values_are_rejected(self):
        with self.assertRaises(ValueError):
            request(cfg_rescale=1.5)
        with self.assertRaises(ValueError):
            request(cfg_rescale=-0.1)


if __name__ == "__main__":
    unittest.main()
