#!/bin/bash
# Reuse the llama.cpp Qwen projector and add only the matching HauhauCS Gemma projector.
set -euo pipefail
umask 027
base=/srv/ai-data/models/llamacpp
name=mmproj-Gemma4-26B-A4B-QAT-Uncensored-HauhauCS-Balanced-BF16.gguf
revision=f9093662a2e7ae0503f637088bc96f77a1a70c83
manifest=$(dirname "$0")/model.sha256
qwen=$(awk '$2=="qwen-vision.gguf"{print $1}' "$manifest")
gemma=$(awk '$2=="gemma-vision.gguf"{print $1}' "$manifest")
[[ $qwen =~ ^[0-9a-f]{64}$ && $gemma =~ ^[0-9a-f]{64}$ ]]
printf '%s  %s\n' "$qwen" "$base/mmproj-Qwen4-35B-A3B-BF16.gguf" | sha256sum -c -
if [[ ! -d $base/mmproj ]]; then install -d -m 0750 -g 65534 "$base/mmproj"; fi
cd "$base/mmproj"
exec 9>.gemma-vision.lock
flock -n 9
verify() { printf '%s  %s\n' "$gemma" "$1" | sha256sum -c -; }
if [[ -e $name ]]; then verify "$name"; exit 0; fi
[[ ! -L $name.part ]]
if [[ ! -e $name.part || $(stat -c %s "$name.part") -lt 1194827776 ]]; then
  curl -fsSL --retry 3 -C - -o "$name.part" \
    "https://huggingface.co/HauhauCS/Gemma4-26B-A4B-QAT-Uncensored-HauhauCS-Balanced-MTP/resolve/$revision/$name"
fi
verify "$name.part"
chgrp 65534 "$name.part"
chmod 0640 "$name.part"
ln "$name.part" "$name"
unlink "$name.part"
