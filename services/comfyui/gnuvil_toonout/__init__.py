"""ToonOut background removal for Image AI Studio's "투명 배경" option.

ToonOut (MIT) is BiRefNet fine-tuned on anime characters. Its architecture code (birefnet.py) is
vendored from ZhengPeng7/BiRefNet (MIT). The weights live in models/background_removal
(services/studio/fetch-toonout.sh). Between cuts the model waits in system RAM in fp16 (~0.45 GB);
for a cut it asks ComfyUI to free enough VRAM, runs on the GPU, then goes back to RAM, so it never
holds VRAM that the image or video models need.
"""
import os
import threading

import torch

import comfy.model_management as mm
import comfy.utils
import folder_paths

from .cutout import build_model, predict_masks, with_alpha

FOLDER = "background_removal"
folder_paths.folder_names_and_paths[FOLDER] = ([os.path.join(folder_paths.models_dir, FOLDER)], {".pth", ".safetensors"})

_lock = threading.Lock()
_cached = {"name": None, "model": None}


def _model(name: str) -> torch.nn.Module:
    if _cached["name"] != name:
        path = folder_paths.get_full_path_or_raise(FOLDER, name)
        if path.endswith(".safetensors"):
            state_dict = comfy.utils.load_torch_file(path, safe_load=True)
        else:
            state_dict = torch.load(path, map_location="cpu", weights_only=True)
        _cached.update(name=None, model=None)
        _cached.update(name=name, model=build_model(state_dict).half())
    return _cached["model"]


class GnuvilToonOutCutout:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"image": ("IMAGE",), "model_name": (folder_paths.get_filename_list(FOLDER),)}}

    RETURN_TYPES = ("IMAGE", "MASK")
    RETURN_NAMES = ("image", "mask")
    FUNCTION = "cut"
    CATEGORY = "image/background"
    DESCRIPTION = "Cuts the character out with ToonOut (BiRefNet fine-tuned on anime) and returns an RGBA image."

    def cut(self, image, model_name):
        with _lock:
            model = _model(model_name)
            device = mm.get_torch_device()
            dtype = torch.float16 if device.type == "cuda" else torch.float32
            weights = sum(p.numel() * p.element_size() for p in model.parameters())
            mm.free_memory(weights + 3 * 1024 ** 3, device)  # weights plus 1024 px activations
            model.to(device=device, dtype=dtype)
            try:
                masks = predict_masks(model, image, device, dtype)
            finally:
                model.to(device="cpu", dtype=torch.float16)
                mm.soft_empty_cache()
        return (with_alpha(image, masks), masks)


NODE_CLASS_MAPPINGS = {"GnuvilToonOutCutout": GnuvilToonOutCutout}
NODE_DISPLAY_NAME_MAPPINGS = {"GnuvilToonOutCutout": "Gnuvil ToonOut cutout (transparent background)"}
