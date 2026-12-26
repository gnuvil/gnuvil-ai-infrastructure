#!/usr/bin/env bash
# Hunyuan3D 2.0 paint + delight: the main texture path (fits 16 GB, unlike 2.1 PBR).
source /bitda/setup/lib.sh
clone https://github.com/Tencent-Hunyuan/Hunyuan3D-2 Hunyuan3D-2
venv hy20 3.10
cd /bitda/repos/Hunyuan3D-2
stamp torch; uv pip install torch==2.6.0 torchvision==0.21.0 $TORCH_CU124   # latest diffusers needs torch>=2.6 (torch.accelerator)
uv pip install setuptools wheel ninja   # needed by --no-build-isolation builds
stamp requirements
grep -v -E "^gradio|^fastapi|^uvicorn" requirements.txt > /tmp/req-hy20.txt
uv pip install -r /tmp/req-hy20.txt
uv pip install --no-build-isolation -e .
stamp custom_rasterizer; (cd hy3dgen/texgen/custom_rasterizer && uv pip install --no-build-isolation --no-deps --reinstall .)
stamp differentiable_renderer; (cd hy3dgen/texgen/differentiable_renderer && uv pip install --no-build-isolation --no-deps --reinstall .)
stamp spandrel
printf 'torch==2.6.0+cu124\ntorchvision==0.21.0+cu124\n' > /tmp/constraints-hy20.txt
uv pip install -c /tmp/constraints-hy20.txt --extra-index-url https://download.pytorch.org/whl/cu124 spandrel==0.4.2
stamp import-check
python - <<'PY'
import importlib.metadata
import torch, custom_rasterizer, hy3dgen.texgen, spandrel
from spandrel import ModelLoader  # noqa: F401
assert torch.version.cuda, "CPU-only torch installed"
print("OK", torch.__version__, torch.version.cuda, importlib.metadata.version("spandrel"))
PY
stamp done
