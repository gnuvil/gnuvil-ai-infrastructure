#!/bin/sh
# Downloads Illustrious-XL v2.0 (OnomaAI, eps-prediction SDXL anime base) as a second image checkpoint next to
# NoobAI-XL v-pred, pinned to a repository revision and checked by SHA-256.
#   sudo sh services/studio/fetch-illustrious.sh
# ~6.9 GB. Check `df -h /srv/ai-data/models` (a separate disk) first.
set -eu
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo' >&2; exit 1; }
models=/srv/ai-data/models/comfyui
staging=/srv/ai-data/.model-download/illustrious
[ -d "$models/checkpoints" ] || { echo "Run services/studio/setup-data.sh first" >&2; exit 1; }
install -d -m 0750 -o root -g root "$staging"

# OnomaAIResearch/Illustrious-XL-v2.0 @ 69459c1f (CreativeML OpenRAIL-M)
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

fetch checkpoints Illustrious-XL-v2.0.safetensors \
    https://huggingface.co/OnomaAIResearch/Illustrious-XL-v2.0/resolve/69459c1fe6f46db41ab31e6114f05acc0e06bcaa/Illustrious-XL-v2.0.safetensors \
    c2a1a3eaa13d4c107dc7e00c3fe830cab427aa026362740ea094745b3422a331
echo "Done. ComfyUI lists new files on its next model scan."
