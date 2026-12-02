#!/bin/sh
# Downloads the image upscale models used by Image AI Studio's "업스케일" into the read-only ComfyUI
# folder models/upscale_models. Official Real-ESRGAN releases (BSD-3-Clause), HTTPS from GitHub.
#   sudo sh services/studio/fetch-upscale-models.sh            # anime model only (~18 MB)
#   sudo sh services/studio/fetch-upscale-models.sh --general  # also the general photo model (~67 MB)
# GitHub publishes no hash for these old assets, so each file must match the exact byte size GitHub
# reports, and a SHA-256 is checked when pinned below (print with: sha256sum <file>).
set -eu
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo' >&2; exit 1; }
models=/srv/ai-data/models/comfyui/upscale_models
staging=/srv/ai-data/.model-download/upscale
[ -d "$models" ] || { echo "Run services/studio/setup-data.sh first" >&2; exit 1; }
install -d -m 0750 -o root -g root "$staging"

# name  url  size-in-bytes  sha256 (empty = not pinned yet)
fetch() {
    name=$1 url=$2 size=$3 sum=$4
    target="$models/$name"
    if [ -f "$target" ] && [ "$(stat -c %s "$target")" = "$size" ]; then
        echo "OK (already installed) $name"; return
    fi
    part="$staging/$name.part"
    echo "Downloading $name"
    curl -fL --proto =https --retry 3 --retry-delay 5 -o "$part" "$url"
    got=$(stat -c %s "$part")
    [ "$got" = "$size" ] || { echo "Size mismatch for $name: $got != $size" >&2; rm -f "$part"; exit 1; }
    if [ -n "$sum" ]; then
        printf '%s  %s
' "$sum" "$part" | sha256sum -c -
    else
        echo "sha256 (pin this in the script): $(sha256sum "$part" | cut -d' ' -f1)"
    fi
    install -m 0644 -o root -g root "$part" "$target"
    rm -f "$part"
    echo "Installed upscale_models/$name"
}

fetch RealESRGAN_x4plus_anime_6B.pth     https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.2.4/RealESRGAN_x4plus_anime_6B.pth     17938799 f872d837d3c90ed2e05227bed711af5671a6fd1c9f7d7e91c911a61f155e99da
if [ "${1:-}" = "--general" ]; then
    fetch RealESRGAN_x4plus.pth         https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth         67040989 ""
fi
rmdir "$staging" 2>/dev/null || true
echo "Done. Restart ComfyUI (portal) so it lists the new files."
