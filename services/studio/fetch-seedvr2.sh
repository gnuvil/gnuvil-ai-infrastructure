#!/bin/sh
# Downloads SeedVR2 3B (video/image upscaler and restorer) for ComfyUI's built-in SeedVR2 nodes, pinned to a
# repository revision and checked by SHA-256, into the read-only ComfyUI model folders.
#   sudo sh services/studio/fetch-seedvr2.sh
# Resumes partial downloads. ~3.9 GB in total. Check `df -h /srv/ai-data/models` (a separate disk) first.
# fp8 weights are stored as fp8 and computed in fp16 on the V100 (no native fp8/bf16 on sm_70); the official
# blueprint's int8_convrot file relies on newer-GPU kernels, so it is not used here.
set -eu
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo' >&2; exit 1; }
models=/srv/ai-data/models/comfyui
staging=/srv/ai-data/.model-download/seedvr2
[ -d "$models/diffusion_models" ] || { echo "Run services/studio/setup-data.sh first" >&2; exit 1; }
install -d -m 0750 -o root -g root "$staging"

# folder  file-name  url  sha256
# Comfy-Org/SeedVR2 @ a31b4bb0 (Apache-2.0): 3B model (fp8_e4m3fn) and its EMA VAE (fp16).
fetch() {
    folder=$1 name=$2 url=$3 sum=$4
    target="$models/$folder/$name"
    if [ -f "$target" ] && printf '%s  %s\n' "$sum" "$target" | sha256sum -c --status -; then
        echo "OK (already installed) $folder/$name"; return
    fi
    part="$staging/$name.part"
    echo "Downloading $folder/$name"
    if command -v aria2c >/dev/null 2>&1; then
        # 16 parallel connections; resumes a .part left by either downloader
        aria2c -x 16 -s 16 -k 64M -c --file-allocation=none --console-log-level=warn --summary-interval=30 \
            -d "$staging" -o "$name.part" "$url"
    else
        curl -fL --retry 5 --retry-delay 10 -C - -o "$part" "$url"
    fi
    printf '%s  %s\n' "$sum" "$part" | sha256sum -c -
    install -m 0644 -o root -g root "$part" "$target"
    rm -f "$part"
    echo "Installed $folder/$name"
}

fetch diffusion_models seedvr2_3b_fp8_e4m3fn.safetensors \
    https://huggingface.co/Comfy-Org/SeedVR2/resolve/a31b4bb015e3c4c5e0f518cfbe071c808e3929ce/diffusion_models/seedvr2_3b_fp8_e4m3fn.safetensors \
    a0226eaa2c3e6f47ae5ce83225120f16479da890ced1a3bc32b1a14619787914
fetch vae seedvr2_ema_vae_fp16.safetensors \
    https://huggingface.co/Comfy-Org/SeedVR2/resolve/a31b4bb015e3c4c5e0f518cfbe071c808e3929ce/vae/seedvr2_ema_vae_fp16.safetensors \
    20678548f420d98d26f11442d3528f8b8c94e57ee046ef93dbb7633da8612ca1
echo "Done. ComfyUI lists new files on its next model scan; restart it (portal or make switch) if they are missing."
