"""The gnuvil_toonout ComfyUI node's inference helpers, with a fake model (needs PyTorch)."""
import sys
import types
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
try:
    import torch
    # load the package without its ComfyUI glue (__init__.py imports comfy)
    package = types.ModuleType("gnuvil_toonout")
    package.__path__ = [str(ROOT / "services/comfyui/gnuvil_toonout")]
    sys.modules.setdefault("gnuvil_toonout", package)
    from gnuvil_toonout import cutout
    from gnuvil_toonout import _compat
except ModuleNotFoundError as error:
    if error.name not in {"torch", "einops", "kornia", "torchvision"}:
        raise
    cutout = None


class CentreModel(torch.nn.Module if cutout else object):
    """Fake BiRefNet: returns a list of logits, the last one positive in the middle third."""

    def forward(self, x):
        size = x.shape[-1]
        logits = torch.full((x.shape[0], 1, size, size), -20.0, dtype=x.dtype)
        logits[..., size // 3:2 * size // 3, size // 3:2 * size // 3] = 20.0
        return [logits * 0, logits]


@unittest.skipIf(cutout is None, "requires PyTorch (ComfyUI's environment)")
class ToonOutCutoutTests(unittest.TestCase):
    def test_checkpoint_prefixes_are_dropped(self):
        cleaned = cutout.clean_state_dict({"module._orig_mod.bb.a": 1, "module.bb.b": 2, "bb.c": 3})
        self.assertEqual(sorted(cleaned), ["bb.a", "bb.b", "bb.c"])

    def test_masks_come_back_at_image_size_and_become_alpha(self):
        images = torch.rand(2, 96, 64, 3)
        masks = cutout.predict_masks(CentreModel(), images, torch.device("cpu"), torch.float32, size=48)
        self.assertEqual(tuple(masks.shape), (2, 96, 64))
        self.assertGreater(float(masks[0, 48, 32]), 0.99)
        self.assertLess(float(masks[0, 2, 2]), 0.01)
        rgba = cutout.with_alpha(images, masks)
        self.assertEqual(tuple(rgba.shape), (2, 96, 64, 4))
        self.assertTrue(torch.equal(rgba[..., :3], images))

    def test_compat_stand_ins_behave_like_the_originals_at_inference(self):
        self.assertEqual(_compat.to_2tuple(7), (7, 7))
        drop = _compat.DropPath(0.5).eval()
        x = torch.ones(3, 4)
        self.assertTrue(torch.equal(drop(x), x))
        cfg = _compat.PretrainedConfig(bb_pretrained=False)
        self.assertFalse(cfg.bb_pretrained)


if __name__ == "__main__":
    unittest.main()
