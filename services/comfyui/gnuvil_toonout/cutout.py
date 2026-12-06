"""ToonOut inference without ComfyUI imports, so it can be tested on its own."""
import torch
import torch.nn.functional as F

SIZE = 1024  # BiRefNet's training resolution
MEAN = (0.485, 0.456, 0.406)
STD = (0.229, 0.224, 0.225)


def clean_state_dict(state_dict: dict) -> dict:
    """ToonOut's checkpoint was saved from a compiled, data-parallel model; drop those prefixes."""
    cleaned = {}
    for key, value in state_dict.items():
        for prefix in ("module._orig_mod.", "module.", "_orig_mod."):
            if key.startswith(prefix):
                key = key[len(prefix):]
                break
        cleaned[key] = value
    return cleaned


def build_model(state_dict: dict) -> torch.nn.Module:
    from .birefnet import BiRefNet

    model = BiRefNet(bb_pretrained=False)
    result = model.load_state_dict(clean_state_dict(state_dict), strict=False)
    if result.missing_keys:
        raise RuntimeError(f"ToonOut checkpoint is missing {len(result.missing_keys)} weights, "
                           f"e.g. {result.missing_keys[:3]}")
    return model.eval()


@torch.inference_mode()
def predict_masks(model, images: torch.Tensor, device, dtype, size: int = SIZE) -> torch.Tensor:
    """images: ComfyUI IMAGE batch (B, H, W, C) in 0..1. Returns (B, H, W) foreground masks on the CPU."""
    mean = torch.tensor(MEAN, device=device, dtype=dtype).view(1, 3, 1, 1)
    std = torch.tensor(STD, device=device, dtype=dtype).view(1, 3, 1, 1)
    masks = []
    for i in range(images.shape[0]):
        x = images[i:i + 1, ..., :3].permute(0, 3, 1, 2).to(device=device, dtype=dtype)
        x = F.interpolate(x, size=(size, size), mode="bilinear", align_corners=False)
        pred = model((x - mean) / std)[-1].sigmoid()
        pred = F.interpolate(pred.float(), size=tuple(images.shape[1:3]), mode="bilinear", align_corners=False)
        masks.append(pred[0, 0].clamp(0, 1).cpu())
    return torch.stack(masks)


def with_alpha(images: torch.Tensor, masks: torch.Tensor) -> torch.Tensor:
    """RGB batch + masks -> RGBA batch, which ComfyUI's SaveImage writes as a transparent PNG."""
    return torch.cat([images[..., :3], masks.unsqueeze(-1).to(images.dtype)], dim=-1)
