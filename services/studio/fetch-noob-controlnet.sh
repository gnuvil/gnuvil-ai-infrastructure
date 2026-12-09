#!/bin/sh
# Downloads NoobAI-XL ControlNets for Image AI Studio's ControlNet mode (canny, openpose, depth), pinned to a
# repository revision and checked by SHA-256, into the read-only ComfyUI model folder.
#   sudo sh services/studio/fetch-noob-controlnet.sh
# Resumes partial downloads. ~7.5 GB in total. Check `df -h /srv/ai-data/models` (a separate disk) first.
# Studio picks its preprocessor from the chosen model name: "pose" -> openpose, "depth" -> depth, else canny.
set -eu
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo' >&2; exit 1; }
models=/srv/ai-data/models/comfyui
staging=/srv/ai-data/.model-download/noob-controlnet
[ -d "$models/controlnet" ] || { echo "Run services/studio/setup-data.sh first" >&2; exit 1; }
install -d -m 0750 -o root -g root "$staging"

# folder  file-name  url  sha256
# Eugeoter/noob-sdxl-controlnet-canny @ 3c1b6e45 (fair-ai-public-license-1.0-sd): canny, fp16.
# Laxhar/noob_openpose @ bacf43af (NoobAI team): openpose, installed under a name that says what it is.
# Eugeoter/noob-sdxl-controlnet-depth @ e17c9157 (fair-ai-public-license-1.0-sd): depth, fp16.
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

fetch controlnet noob_sdxl_controlnet_canny.fp16.safetensors \
    https://huggingface.co/Eugeoter/noob-sdxl-controlnet-canny/resolve/3c1b6e45cbd0df09368599c1d205be459a67c552/noob_sdxl_controlnet_canny.fp16.safetensors \
    e37bcdb2f4a6d1782daf6a943a326bee6e6d3027c34f6016460a2c937ba9fba0
fetch controlnet noob_openpose_pre.safetensors \
    https://huggingface.co/Laxhar/noob_openpose/resolve/bacf43af0132cd5ab9a74cbc95690b38a5c47b53/openpose_pre.safetensors \
    918cfc4d7def165ea7a06bee10841fe525332515f8a0486c5cb2a171ec40b873
fetch controlnet noob_sdxl_controlnet_depth.fp16.safetensors \
    https://huggingface.co/Eugeoter/noob-sdxl-controlnet-depth/resolve/e17c9157a48067ab1e52ba22d6143a0ef0f99b21/diffusion_pytorch_model.fp16.safetensors \
    806fcb75876fa08c684157f1fef9deb423b70c38534e8c629ff2069477e7dd8b
echo "Done. ComfyUI lists new files on its next model scan; restart it (portal or make switch) if they are missing."
