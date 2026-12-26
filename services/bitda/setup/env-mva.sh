#!/usr/bin/env bash
# MV-Adapter (Apache-2.0): 6-view generation on an SDXL base (NoobAI-XL) and image+geometry texturing.
source /bitda/setup/lib.sh
clone https://github.com/huanngzh/MV-Adapter MV-Adapter
venv mva 3.10
cd /bitda/repos/MV-Adapter
stamp torch; uv pip install torch==2.6.0 torchvision==0.21.0 $TORCH_CU124   # latest diffusers needs torch>=2.6 (torch.accelerator)
uv pip install setuptools wheel ninja   # needed by --no-build-isolation builds
stamp requirements
grep -v -E "^gradio|nvdiffrast|cvcuda" requirements.txt > /tmp/req-mva.txt
uv pip install -r /tmp/req-mva.txt
stamp nvdiffrast; uv pip install --no-build-isolation --no-deps --reinstall "git+https://github.com/NVlabs/nvdiffrast.git"
stamp cvcuda; uv pip install cvcuda_cu12 || echo "!! cvcuda install failed (texture projection step only)"
mkdir -p checkpoints
# GitHub publishes no digest for these legacy releases; verify exact byte size (and SHA-256 once pinned).
fetch_verified "$PWD/checkpoints/RealESRGAN_x2plus.pth" \
    https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.1/RealESRGAN_x2plus.pth \
    67061725 ""
fetch_verified "$PWD/checkpoints/big-lama.pt" \
    https://github.com/Sanster/models/releases/download/add_big_lama/big-lama.pt \
    205669692 ""
stamp import-check
python - <<'PY'
import importlib
for m in ["torch","diffusers","nvdiffrast.torch","cvcuda","open3d","pymeshlab","spandrel","mvadapter"]:
    try: importlib.import_module(m); print("OK", m)
    except Exception as e: print("FAIL", m, type(e).__name__, e)
PY
stamp done
