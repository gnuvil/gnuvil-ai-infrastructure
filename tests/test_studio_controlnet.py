"""Studio's ControlNet preprocessors: canny, openpose (DWPose) and depth (Depth Anything V2)."""
import sys
from pathlib import Path
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from pydantic import ValidationError
    from app.models.schemas import ControlNetGenerateParams
    from app.services.workflow_service import build_controlnet_workflow, build_depth_preprocess_node
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    ValidationError = ControlNetGenerateParams = build_controlnet_workflow = build_depth_preprocess_node = None


def params(preprocessor, model="noob_sdxl_controlnet_depth.fp16.safetensors"):
    return ControlNetGenerateParams(
        prompt="1girl, sitting", checkpoint="NoobAI-XL-Vpred-v1.0.safetensors", controlnet_model=model,
        preprocessor=preprocessor, sampling="v_prediction", width=832, height=1216, seed=1,
    )


@unittest.skipIf(ControlNetGenerateParams is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class PreprocessorTests(unittest.TestCase):
    def test_depth_uses_depth_anything_v2_on_the_reference(self):
        workflow, _ = build_controlnet_workflow(params("depth"), "ref.png")
        self.assertEqual(workflow["15"]["class_type"], "DepthAnythingV2Preprocessor")
        self.assertEqual(workflow["15"]["inputs"]["image"], ["14", 0])
        self.assertEqual(workflow["16"]["inputs"]["control_net_name"], "noob_sdxl_controlnet_depth.fp16.safetensors")

    def test_depth_node_settings(self):
        node = build_depth_preprocess_node(["1", 0])
        self.assertEqual(node["inputs"]["ckpt_name"], "depth_anything_v2_vitl.pth")
        self.assertEqual(node["inputs"]["resolution"], 1024)

    def test_other_preprocessors_are_unchanged(self):
        pose, _ = build_controlnet_workflow(params("openpose", "noob_openpose_pre.safetensors"), "ref.png")
        self.assertEqual(pose["15"]["class_type"], "DWPreprocessor")
        raw, _ = build_controlnet_workflow(params("none"), "ref.png")
        self.assertNotIn("15", raw)

    def test_unknown_preprocessors_are_refused(self):
        with self.assertRaises(ValidationError):
            params("normal")


if __name__ == "__main__":
    unittest.main()
