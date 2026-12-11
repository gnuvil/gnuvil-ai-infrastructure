#!/usr/bin/env bash
# SkinTokens / TokenRig (MIT): generic skeleton + skin weights. Patched for V100: no flash-attn, no bf16.
source /bitda/setup/lib.sh
clone https://github.com/VAST-AI-Research/SkinTokens SkinTokens
venv skt 3.11
cd /bitda/repos/SkinTokens
stamp torch; uv pip install torch==2.7.0 torchvision==0.22.0 --index-url https://download.pytorch.org/whl/cu126
uv pip install setuptools wheel ninja   # needed by --no-build-isolation builds
stamp requirements; uv pip install -r requirements.txt
uv pip install scipy "diffusers==0.35.2"   # scipy missing from requirements; diffusers>=0.36 dropped models.normalization.LayerNorm
ln -sfn /bitda/models/skintokens/experiments experiments
stamp qwen-config; python download.py --model      # checkpoints already present; fetches the Qwen3-0.6B config only
stamp v100-patch; python /bitda/setup/patch_skt.py
stamp import-check
python -c "import torch, bpy, flash_attn_interface" 2>/dev/null && echo "!! real flash_attn_interface present?" || true
python -c "import torch, bpy; from src.model.tokenrig import TokenRig; print('OK', torch.__version__, torch.cuda.get_arch_list(), bpy.app.version_string)"
stamp done
