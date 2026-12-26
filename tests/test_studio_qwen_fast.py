"""Studio's Qwen-Image-Edit runs on the Lightning LoRA by default ("빠른 편집")."""
import sys
from pathlib import Path
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from app.api import qwen
    from app.models.schemas import LoRAConfig
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    qwen = LoRAConfig = None

LIGHTNING_4 = "Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16.safetensors"
LIGHTNING_8 = "Qwen-Image-Edit-2511-Lightning-8steps-V1.0-bf16.safetensors"
STYLE = "qwen-anime-style.safetensors"


@unittest.skipIf(qwen is None, "requires Studio's dependencies")
class FastEditLoraTests(unittest.TestCase):
    def test_none_without_a_lightning_edit_lora(self):
        self.assertIsNone(qwen.fast_edit_lora([]))
        self.assertIsNone(qwen.fast_edit_lora([STYLE, "qwen-image-lightning-8steps.safetensors"]))

    def test_step_count_comes_from_the_name(self):
        self.assertEqual(qwen.fast_edit_lora([STYLE, LIGHTNING_8]), (LIGHTNING_8, 8))
        self.assertEqual(qwen.fast_edit_lora(["Qwen-Image-Edit-Lightning.safetensors"]), ("Qwen-Image-Edit-Lightning.safetensors", 4))

    def test_four_steps_preferred(self):
        self.assertEqual(qwen.fast_edit_lora([LIGHTNING_8, LIGHTNING_4]), (LIGHTNING_4, 4))


@unittest.skipIf(qwen is None, "requires Studio's dependencies")
class ApplyFastEditTests(unittest.TestCase):
    def test_fast_replaces_steps_and_cfg_and_adds_the_lora(self):
        loras, steps, cfg = qwen.apply_fast_edit([LoRAConfig(name=STYLE, weight=0.6)], 20, 4.0, [STYLE, LIGHTNING_4], True)
        self.assertEqual((steps, cfg), (4, 1.0))
        self.assertEqual([(l.name, l.weight) for l in loras], [(STYLE, 0.6), (LIGHTNING_4, 1.0)])

    def test_lora_already_chosen_is_not_added_twice(self):
        loras, _, _ = qwen.apply_fast_edit([LoRAConfig(name=LIGHTNING_4, weight=0.9)], 20, 4.0, [LIGHTNING_4], True)
        self.assertEqual([(l.name, l.weight) for l in loras], [(LIGHTNING_4, 0.9)])

    def test_off_or_not_installed_keeps_the_request(self):
        mine = [LoRAConfig(name=STYLE, weight=0.6)]
        for available, fast in (([STYLE, LIGHTNING_4], False), ([STYLE], True)):
            loras, steps, cfg = qwen.apply_fast_edit(mine, 20, 4.0, available, fast)
            self.assertEqual((loras, steps, cfg), (mine, 20, 4.0))


if __name__ == "__main__":
    unittest.main()
