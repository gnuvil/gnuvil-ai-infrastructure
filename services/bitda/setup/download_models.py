"""Weights the bitda service uses (about 35 GB). Official repositories only, explicit allow-patterns, resumable.
Runs inside the setup image with /srv/ai-data/bitda mounted at /bitda:  python download_models.py"""
import os
import urllib.request
from huggingface_hub import snapshot_download

M = "/bitda/models"
ITEMS = [
    # shape (Tencent Hunyuan 3D 2.1 community license: the club uses it non-commercially, members only)
    ("tencent/Hunyuan3D-2.1", "hunyuan3d-2.1", ["hunyuan3d-dit-v2-1/*", "hunyuan3d-vae-v2-1/*", "*.json"]),
    # texture (Hunyuan3D-Paint 2.0; delight is downloaded but off: it shifts anime colors)
    ("tencent/Hunyuan3D-2", "hunyuan3d-2", ["hunyuan3d-paint-v2-0/*.json", "hunyuan3d-paint-v2-0/**/*.json",
                                           "hunyuan3d-paint-v2-0/**/*.txt", "hunyuan3d-paint-v2-0/**/*.py",
                                           "hunyuan3d-paint-v2-0/unet/*.safetensors", "hunyuan3d-paint-v2-0/vae/*.safetensors",
                                           "hunyuan3d-paint-v2-0/text_encoder/*", "hunyuan3d-paint-v2-0/tokenizer/*",
                                           "hunyuan3d-paint-v2-0/feature_extractor/*", "hunyuan3d-paint-v2-0/scheduler/*"]),
    # multi-view shape when members upload side/back drawings (same Tencent Hunyuan 3D community license)
    ("tencent/Hunyuan3D-2mv", "hunyuan3d-2mv", ["hunyuan3d-dit-v2-mv/config.yaml", "hunyuan3d-dit-v2-mv/model.fp16.safetensors"]),
    # rigging (MIT)
    ("VAST-AI/SkinTokens", "skintokens", ["experiments/**", "*.json", "*.md"]),
    # background removal (MIT)
    ("ZhengPeng7/BiRefNet", "birefnet", None),
]
FILES = [
    ("realesrgan/RealESRGAN_x4plus.pth",
     "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth"),
    ("realesrgan/RealESRGAN_x4plus_anime_6B.pth",
     "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.2.4/RealESRGAN_x4plus_anime_6B.pth"),
]
ok = True
for repo, folder, patterns in ITEMS:
    print(f"== {repo} -> {folder}", flush=True)
    try:
        snapshot_download(repo, local_dir=os.path.join(M, folder), allow_patterns=patterns, max_workers=4)
    except Exception as error:
        ok = False
        print(f"!! FAILED {repo}: {type(error).__name__}: {error}", flush=True)
for rel, url in FILES:
    path = os.path.join(M, rel)
    if os.path.exists(path) and os.path.getsize(path) > 10_000_000:
        continue
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        urllib.request.urlretrieve(url, path)
    except Exception as error:
        ok = False
        print(f"!! FAILED {url}: {error}", flush=True)
# Hunyuan's loaders look the 2.x repos up by their hub names under HY3DGEN_MODELS
os.makedirs(os.path.join(M, "tencent"), exist_ok=True)
for name, folder in (("Hunyuan3D-2.1", "hunyuan3d-2.1"), ("Hunyuan3D-2", "hunyuan3d-2"), ("Hunyuan3D-2mv", "hunyuan3d-2mv")):
    link = os.path.join(M, "tencent", name)
    if not os.path.lexists(link):
        os.symlink(os.path.join("..", folder), link)
print("DONE" if ok else "INCOMPLETE", flush=True)
