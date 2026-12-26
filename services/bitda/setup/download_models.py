"""Weights the bitda service uses (about 35 GB). Official repositories only, explicit allow-patterns.
HF items resume via snapshot_download; GitHub release files are downloaded to .part, verified, then moved.
Runs inside the setup image with /srv/ai-data/bitda mounted at /bitda:  python download_models.py"""
import hashlib
import os
import urllib.request
from huggingface_hub import snapshot_download

M = "/bitda/models"
CHUNK = 1 << 20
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
# (rel_path, url, exact_bytes, sha256_or_none).
# GitHub publishes no digest for these legacy releases; exact byte sizes come from the GitHub Releases API,
# and SHA-256 is verified whenever pinned (RealESRGAN_x4plus_anime_6B matches services/studio/fetch-upscale-models.sh).
FILES = [
    ("realesrgan/RealESRGAN_x4plus.pth",
     "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth",
     67040989,
     None),
    ("realesrgan/RealESRGAN_x4plus_anime_6B.pth",
     "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.2.4/RealESRGAN_x4plus_anime_6B.pth",
     17938799,
     "f872d837d3c90ed2e05227bed711af5671a6fd1c9f7d7e91c911a61f155e99da"),
]


def sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_file(path: str, size: int, expected_sha256: str | None) -> tuple[bool, str | None]:
    if not os.path.isfile(path) or os.path.getsize(path) != size:
        return False, None
    if expected_sha256 is None:
        return True, None  # no pinned hash: the exact size is the check, skip hashing a large cached file
    got_sha = sha256_of(path)
    if got_sha != expected_sha256:
        return False, got_sha
    return True, got_sha


def fetch_file(rel: str, url: str, size: int, expected_sha256: str | None) -> bool:
    path = os.path.join(M, rel)
    if os.path.exists(path):
        good, _ = verify_file(path, size, expected_sha256)
        if good:
            return True
        print(f"== {rel}: cached copy failed verification, re-downloading", flush=True)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    try:
        urllib.request.urlretrieve(url, tmp)
        got_size = os.path.getsize(tmp)
        if got_size != size:
            print(f"!! SIZE MISMATCH {rel}: expected {size} bytes, got {got_size}", flush=True)
            return False
        got_sha = sha256_of(tmp)
        if expected_sha256 is not None:
            if got_sha != expected_sha256:
                print(f"!! CHECKSUM MISMATCH {rel}: expected {expected_sha256}, got {got_sha}", flush=True)
                return False
        else:
            print(f"== sha256 (pin in download_models.py): {got_sha}  {rel}", flush=True)
        os.replace(tmp, path)
        return True
    except Exception as error:
        print(f"!! FAILED {url}: {type(error).__name__}: {error}", flush=True)
        return False
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


ok = True
for repo, folder, patterns in ITEMS:
    print(f"== {repo} -> {folder}", flush=True)
    try:
        snapshot_download(repo, local_dir=os.path.join(M, folder), allow_patterns=patterns, max_workers=4)
    except Exception as error:
        ok = False
        print(f"!! FAILED {repo}: {type(error).__name__}: {error}", flush=True)
for rel, url, size, expected_sha256 in FILES:
    if not fetch_file(rel, url, size, expected_sha256):
        ok = False
# Hunyuan's loaders look the 2.x repos up by their hub names under HY3DGEN_MODELS
os.makedirs(os.path.join(M, "tencent"), exist_ok=True)
for name, folder in (("Hunyuan3D-2.1", "hunyuan3d-2.1"), ("Hunyuan3D-2", "hunyuan3d-2"), ("Hunyuan3D-2mv", "hunyuan3d-2mv")):
    link = os.path.join(M, "tencent", name)
    if not os.path.lexists(link):
        os.symlink(os.path.join("..", folder), link)
print("DONE" if ok else "INCOMPLETE", flush=True)
raise SystemExit(0 if ok else 1)
