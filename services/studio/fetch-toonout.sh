#!/bin/sh
# Downloads ToonOut, the model behind Image AI Studio's "투명 배경" option, into the read-only ComfyUI
# folder models/background_removal (read by the gnuvil_toonout node). ToonOut is BiRefNet fine-tuned
# on anime characters (MIT), ~885 MB, pinned to a Hugging Face commit and checked by SHA-256.
#   sudo sh services/studio/fetch-toonout.sh
set -eu
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo' >&2; exit 1; }
dir=/srv/ai-data/models/comfyui/background_removal
target="$dir/birefnet_finetuned_toonout.pth"
url=https://huggingface.co/joelseytre/toonout/resolve/cbf720eca394edcde66b861a8a8c20fbabe9c748/birefnet_finetuned_toonout.pth
sum=8c7f8a0bc24400f4caade76622f75ff22ca1e93e169add9d2b70093e2487fbe5
install -d -m 0755 -o root -g root "$dir"
if [ -f "$target" ] && echo "$sum  $target" | sha256sum -c --status -; then
    echo "OK (already installed) $target"; exit 0
fi
part=$(mktemp "$dir/.toonout.XXXXXX")
trap 'rm -f "$part"' EXIT
echo "Downloading birefnet_finetuned_toonout.pth"
curl -fL --proto =https --retry 3 --retry-delay 5 -o "$part" "$url"
echo "$sum  $part" | sha256sum -c -
install -m 0644 -o root -g root "$part" "$target"
echo "Installed $target. Restart ComfyUI (portal) so the node lists it."
