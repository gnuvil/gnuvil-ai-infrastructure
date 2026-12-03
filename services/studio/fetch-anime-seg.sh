#!/bin/sh
# Downloads the model behind Image AI Studio's "투명 배경" option into /srv/ai-data/models/studio,
# which Studio mounts read-only. skytnt/anime-seg ISNet (Apache-2.0) as ONNX, ~176 MB, pinned to a
# Hugging Face commit and checked by SHA-256. Studio runs it on the CPU; ComfyUI is not involved.
#   sudo sh services/studio/fetch-anime-seg.sh
set -eu
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo' >&2; exit 1; }
dir=/srv/ai-data/models/studio
target="$dir/isnetis.onnx"
url=https://huggingface.co/skytnt/anime-seg/resolve/493cb60893f47441b26ec4fb9a306bce9e342982/isnetis.onnx
sum=f15622d853e8260172812b657053460e20806f04b9e05147d49af7bed31a6e99
install -d -m 0755 -o root -g root "$dir"
if [ -f "$target" ] && echo "$sum  $target" | sha256sum -c --status -; then
    echo "OK (already installed) $target"; exit 0
fi
part=$(mktemp "$dir/.isnetis.XXXXXX")
trap 'rm -f "$part"' EXIT
echo "Downloading isnetis.onnx"
curl -fL --proto =https --retry 3 --retry-delay 5 -o "$part" "$url"
echo "$sum  $part" | sha256sum -c -
install -m 0644 -o root -g root "$part" "$target"
echo "Installed $target (Studio reads it on the next transparent request; no restart needed)."
