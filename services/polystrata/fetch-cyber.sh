#!/bin/bash
# Operator only. Reuse the installed PLE instead of fetching the second shard.
set -euo pipefail
umask 027
dir=/srv/ai-data/models/llamacpp/private/qwen4-cyber
name=Qwen4-35B-A3B-Cyber-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf
revision=eeb1d06e86b4bbbbd9bef6eae76f38b1829cadd2
manifest="$(dirname "$0")/model.sha256"
expected=$(awk '$2=="cyber.gguf"{print $1}' "$manifest")
adapter=$(awk '$2=="multilingual.gguf"{print $1}' "$manifest")
merged=$(awk '$2=="cyber.merged.gguf"{print $1}' "$manifest")
for hash in "$expected" "$adapter" "$merged"; do [[ $hash =~ ^[0-9a-f]{64}$ ]]; done
body="/srv/ai-data/state/polystrata/packs/$expected-$adapter/multilingual-v3.1-IQ3_XXS.gguf"
if [[ ! -d $dir ]]; then install -d -m 0750 -g 65534 "$dir"; fi
cd "$dir"
exec 9>.download.lock
flock -n 9
verify() { printf '%s  %s\n' "$expected" "$1" | sha256sum -c -; }
if [[ -e $body ]]; then
  printf '%s  %s\n' "$merged" "$body" | sha256sum -c -
  exit 0
fi
if [[ -e $name ]]; then verify "$name"; exit 0; fi
[[ ! -L $name.part ]]
if [[ ! -e $name.part || $(stat -c %s "$name.part") -lt 15537914144 ]]; then
  curl --fail --location --retry 3 -C - -o "$name.part" \
    "https://huggingface.co/sergiogmn/Qwen4-35B-A3B-Cyber-GGUF/resolve/$revision/$name"
fi
verify "$name.part"
chgrp 65534 "$name.part"
chmod 0640 "$name.part"
ln "$name.part" "$name"
unlink "$name.part"
