#!/bin/sh
# Optional high-quality video mode of Image AI Studio: Wan 2.2 I2V A14B (image->video only) as two GGUF
# experts plus the 4-step Lightning LoRAs and the Wan 2.1 VAE, pinned to a repository revision and checked
# by SHA-256. Run services/studio/fetch-wan-video.sh first (text encoder).
#   sudo sh services/studio/fetch-wan-video-hq.sh
# Resumes partial downloads. ~20.2 GB in total. Q4_K_S (not Q4_K_M) because the second expert is loaded
# while the first may still sit in the AI VM's 15 GB of RAM.
# The LoRAs are installed as wan22_i2v_lightning_{high,low}_noise.safetensors: Studio finds them by the
# words "lightning" and "high"/"low".
set -eu
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo' >&2; exit 1; }
models=/srv/ai-data/models/comfyui
staging=/srv/ai-data/.model-download/wan-video-hq
[ -d "$models/diffusion_models" ] || { echo "Run services/studio/setup-data.sh first" >&2; exit 1; }
[ -d "$models/loras" ] || { echo "Run services/studio/setup-data.sh first" >&2; exit 1; }
install -d -m 0750 -o root -g root "$staging"

# folder  file-name  url  sha256
# QuantStack/Wan2.2-I2V-A14B-GGUF @ 6c671745 (Apache-2.0): high-noise and low-noise experts, Q4_K_S.
# Comfy-Org/Wan-2.2 @ 5df3a4a3 (Apache-2.0): lightx2v 4-step I2V LoRAs v1 and the Wan 2.1 VAE.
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

gguf=https://huggingface.co/QuantStack/Wan2.2-I2V-A14B-GGUF/resolve/6c6717459277b9cd1f72579d78a0fd62a79e57dc
comfy=https://huggingface.co/Comfy-Org/Wan-2.2/resolve/5df3a4a3ed0628002308022198249dbbbd045d09/split_files
fetch diffusion_models Wan2.2-I2V-A14B-HighNoise-Q4_K_S.gguf \
    "$gguf/HighNoise/Wan2.2-I2V-A14B-HighNoise-Q4_K_S.gguf" \
    8fc5f726ccf1214e43c6a599bdef1e63daf7fab06e71fb74081416c4b9ce200b
fetch diffusion_models Wan2.2-I2V-A14B-LowNoise-Q4_K_S.gguf \
    "$gguf/LowNoise/Wan2.2-I2V-A14B-LowNoise-Q4_K_S.gguf" \
    54e2313ef7fbb169e72ab1d7cecdc90a04db01097c86f9f39097b8caacea50fb
fetch loras wan22_i2v_lightning_high_noise.safetensors \
    "$comfy/loras/wan2.2_i2v_lightx2v_4steps_lora_v1_high_noise.safetensors" \
    d176c808d6fc461999b68e321efcb7501b20b8c3797523ed0df14f7d1deff11e
fetch loras wan22_i2v_lightning_low_noise.safetensors \
    "$comfy/loras/wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors" \
    024f21de095bc8fad9809ded3e9e49a2e170dcf27075da8145ba7d60d8aab7f9
fetch vae wan_2.1_vae.safetensors \
    "$comfy/vae/wan_2.1_vae.safetensors" \
    2fc39d31359a4b0a64f55876d8ff7fa8d780956ae2cb13463b0223e15148976b
echo "Done. ComfyUI lists new files on its next model scan; restart it (portal or make switch) if they are missing."
