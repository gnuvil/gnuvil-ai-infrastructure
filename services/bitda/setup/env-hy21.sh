#!/usr/bin/env bash
# Hunyuan3D 2.1: shape DiT + PBR paint (paint is the offload experiment).
source /bitda/setup/lib.sh
clone https://github.com/Tencent-Hunyuan/Hunyuan3D-2.1 Hunyuan3D-2.1
# bpy wheels exist only for cp311+, and hy3dpaint imports bpy at module load
[ -x /bitda/envs/hy21/bin/python ] && ! /bitda/envs/hy21/bin/python -c "import sys; assert sys.version_info[:2]==(3,11)" 2>/dev/null && rm -rf /bitda/envs/hy21
venv hy21 3.11
cd /bitda/repos/Hunyuan3D-2.1
stamp torch; uv pip install torch==2.5.1 torchvision==0.20.1 $TORCH_CU124
uv pip install setuptools wheel ninja   # needed by --no-build-isolation builds
stamp requirements
uv pip install --no-build-isolation basicsr==1.4.2   # setup.py imports torch
# drop the demo/training stack and mirror indexes; keep everything inference touches
grep -v -E "mirrors\.|deepspeed|^gradio|^fastapi|^uvicorn|tb_nightly|pythreejs" requirements.txt | sed -E "s/^bpy==4\.0$/bpy==4.2.0/" > /tmp/req-hy21.txt
uv pip install -r /tmp/req-hy21.txt
stamp custom_rasterizer; (cd hy3dpaint/custom_rasterizer && uv pip install --no-build-isolation -e .)
stamp mesh_painter; (cd hy3dpaint/DifferentiableRenderer && bash compile_mesh_painter.sh)
mkdir -p hy3dpaint/ckpt && ln -sf /bitda/models/realesrgan/RealESRGAN_x4plus.pth hy3dpaint/ckpt/RealESRGAN_x4plus.pth
stamp import-check
python - <<'PY'
import importlib, sys
for m in ["torch","open3d","pymeshlab","xatlas","cupy","bpy","custom_rasterizer","onnxruntime","rembg"]:
    try:
        importlib.import_module(m); print("OK", m)
    except Exception as e:
        print("FAIL", m, type(e).__name__, e)
import torch; print("torch", torch.__version__, torch.version.cuda, torch.cuda.get_arch_list())
PY
stamp done
