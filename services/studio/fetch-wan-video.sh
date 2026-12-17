#!/bin/sh
# Downloads the Wan 2.2 TI2V 5B video models used by Image AI Studio's fast video mode (text->video and
# image->video) plus the RIFE frame-interpolation model, pinned to a repository revision and checked by
# SHA-256, into the read-only ComfyUI model folders.
#   sudo sh services/studio/fetch-wan-video.sh [--control] [--animate] [--scail]
# Resumes partial downloads. ~11 GB in total (+5.4 GB with --control, +12.6 GB with --animate, +13.8 GB with --scail). Requires services/studio/setup-data.sh first.
# --control adds Wan 2.2 Fun 5B Control (motion from a reference video: pose, depth or edges). Its name has
# "wan" and "5b" too, so only install it with a Studio that keeps Fun/VACE variants out of the fast-mode pick.
# --animate adds Wan 2.2 Animate 14B (a character image performs a reference clip, facial expression included),
# the lightx2v I2V distill LoRA that makes it a 6-step model, and CLIP vision H. It uses the Wan 2.1 VAE that
# fetch-wan-video-hq.sh installs.
# --scail adds SCAIL-2 (follows the reference clip's frames directly, no skeleton), its DPO LoRA and SAM 3.1,
# which finds the performer. It shares the lightx2v LoRA and CLIP vision H with --animate (fetched here too).
# GGUF weights: the fp16 5B model (10 GB) plus the fp8 encoder (6.7 GB) pushed the AI VM (15 GB RAM) into
# swap while loading; Q8_0 (5.4 GB) and Q5_K_M (4.1 GB) fit on the V100 together. Studio prefers them.
# The 14B high-quality path (GGUF experts + Lightning LoRAs) is not fetched.
set -eu
control=0
animate=0
scail=0
for arg in "$@"; do
    case $arg in
        --control) control=1 ;;
        --animate) animate=1 ;;
        --scail) scail=1 ;;
        *) echo "Unknown option: $arg" >&2; exit 1 ;;
    esac
done
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo' >&2; exit 1; }
models=/srv/ai-data/models/comfyui
staging=/srv/ai-data/.model-download/wan-video
[ -d "$models/diffusion_models" ] || { echo "Run services/studio/setup-data.sh first" >&2; exit 1; }
[ -d "$models/frame_interpolation" ] || { echo "Run services/studio/setup-data.sh first" >&2; exit 1; }
install -d -m 0750 -o root -g root "$staging"

# folder  file-name  url  sha256
# QuantStack/Wan2.2-TI2V-5B-GGUF @ 57437632 (Apache-2.0): Q8_0 5B model for ComfyUI-GGUF's UnetLoaderGGUF.
# city96/umt5-xxl-encoder-gguf @ b535255b (Apache-2.0): Q5_K_M text encoder for CLIPLoaderGGUF.
# Comfy-Org/Wan-2.2 @ 5df3a4a3 (Apache-2.0): the Wan 2.2 VAE.
# Comfy-Org/Frame-Interpolation @ aa7009be (MIT, Practical-RIFE): RIFE 4.26 for 2-4x frame interpolation.
# QuantStack/Wan2.2-Fun-5B-Control-GGUF @ f994aab7 (Apache-2.0, from alibaba-pai/Wan2.2-Fun-5B-Control): Q8_0;
#   uses the same umt5 encoder and Wan 2.2 VAE (its repo's VAE has the same SHA-256 as the one above).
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

fetch diffusion_models Wan2.2-TI2V-5B-Q8_0.gguf \
    https://huggingface.co/QuantStack/Wan2.2-TI2V-5B-GGUF/resolve/57437632ddd08bdcbd1508c866aa22e126ed51d2/Wan2.2-TI2V-5B-Q8_0.gguf \
    57bece983817ab2f957546683bb670f13be7d99022d45674840cd999a050ea8f
fetch text_encoders umt5-xxl-encoder-Q5_K_M.gguf \
    https://huggingface.co/city96/umt5-xxl-encoder-gguf/resolve/b535255bee98c2b0a59ea7c0ae2dcd0c6657b3b7/umt5-xxl-encoder-Q5_K_M.gguf \
    eaea358bb438c5d211721a4feecc162000e3636e9cb96f51e216f1f44ebd12ce
fetch vae wan2.2_vae.safetensors \
    https://huggingface.co/Comfy-Org/Wan-2.2/resolve/5df3a4a3ed0628002308022198249dbbbd045d09/split_files/vae/wan2.2_vae.safetensors \
    e40321bd36b9709991dae2530eb4ac303dd168276980d3e9bc4b6e2b75fed156
fetch frame_interpolation rife_v4.26.safetensors \
    https://huggingface.co/Comfy-Org/Frame-Interpolation/resolve/aa7009be4d1471ea0bac91d6fe4d7e4b637cbbfc/frame_interpolation/rife_v4.26.safetensors \
    151874592c877740e5db11522f4514df569eeafb0a0fcb2696f16e9e8d317c94
if [ "$control" -eq 1 ]; then
    fetch diffusion_models Wan2.2-Fun-5B-Control-Q8_0.gguf \
        https://huggingface.co/QuantStack/Wan2.2-Fun-5B-Control-GGUF/resolve/f994aab7895ba843a404688bdd7f422b33d9fd9b/Wan2.2-Fun-5B-Control-Q8_0.gguf \
        4f1e79318fef3e5405c6a5c0de1cfc5582d56aafcd4e32cd94832e59dd1f7918
fi
if [ "$animate" -eq 1 ]; then
    # QuantStack/Wan2.2-Animate-14B-GGUF @ 33c51bb8 (Apache-2.0, from Wan-AI/Wan2.2-Animate-14B): Q4_K_S, 10.6 GB.
    # Comfy-Org/Wan-Animate-2 @ e7181fe1 (Apache-2.0): CLIP vision H (1.26 GB) and the lightx2v LoRA (0.74 GB).
    install -d -m 0755 -o root -g root "$models/clip_vision"
    fetch diffusion_models Wan2.2-Animate-14B-Q4_K_S.gguf \
        https://huggingface.co/QuantStack/Wan2.2-Animate-14B-GGUF/resolve/33c51bb84d4e70ffc0d088aeb6068d40d9446fa3/Wan2.2-Animate-14B-Q4_K_S.gguf \
        b931a55ef1068d1e714370031e29f8768e87a19eac4cc1728d3d3255216ac5c6
    fetch clip_vision clip_vision_h.safetensors \
        https://huggingface.co/Comfy-Org/Wan-Animate-2/resolve/e7181fe1896b7f2ce34120d1a3663413548240d7/clip_vision/clip_vision_h.safetensors \
        64a7ef761bfccbadbaa3da77366aac4185a6c58fa5de5f589b42a65bcc21f161
    fetch loras lightx2v_I2V_14B_480p_cfg_step_distill_rank64_bf16.safetensors \
        https://huggingface.co/Comfy-Org/Wan-Animate-2/resolve/e7181fe1896b7f2ce34120d1a3663413548240d7/loras/lightx2v_I2V_14B_480p_cfg_step_distill_rank64_bf16.safetensors \
        85c4a61c30e0497aa44b91d93a893b624708461a56fe5485183b28fa07e2dfb3
fi
if [ "$scail" -eq 1 ]; then
    # realrebelai/SCAIL-2_GGUF @ 16e57215 (MIT, from zai-org/SCAIL-2): Q4_K_M, 10.9 GB, loads with ComfyUI-GGUF.
    # Comfy-Org/SCAIL-2 @ fe3c728b (MIT): DPO LoRA (1.23 GB). Comfy-Org/sam3.1 @ 7bb83747 (Meta SAM license): 1.75 GB.
    install -d -m 0755 -o root -g root "$models/clip_vision"
    fetch diffusion_models SCAIL-2-Q4_K_M.gguf \
        https://huggingface.co/realrebelai/SCAIL-2_GGUF/resolve/16e572157fbc2ffa76782dd5134a9262dc1a40cf/SCAIL-2-Q4_K_M.gguf \
        ced59d192230b56990c7cb2ce905ae72cac08f564639f6198edff57e035f2646
    fetch loras wan2.1_SCAIL_2_DPO_lora_bf16.safetensors \
        https://huggingface.co/Comfy-Org/SCAIL-2/resolve/fe3c728bc793ba21ca674688f822afb709ad44fb/loras/wan2.1_SCAIL_2_DPO_lora_bf16.safetensors \
        b106522036f64e50f5f8ae3b808973515ff442cc2fac27b65d875eafb95b89e2
    fetch checkpoints sam3.1_multiplex_fp16.safetensors \
        https://huggingface.co/Comfy-Org/sam3.1/resolve/7bb8374780a725b4353ed31f3a9395c9742b5621/checkpoints/sam3.1_multiplex_fp16.safetensors \
        9ba99c92703c2e8b4f47de2d34a539bb8e18923049e238b780d70dbe6368eb03
    fetch clip_vision clip_vision_h.safetensors \
        https://huggingface.co/Comfy-Org/Wan-Animate-2/resolve/e7181fe1896b7f2ce34120d1a3663413548240d7/clip_vision/clip_vision_h.safetensors \
        64a7ef761bfccbadbaa3da77366aac4185a6c58fa5de5f589b42a65bcc21f161
    fetch loras lightx2v_I2V_14B_480p_cfg_step_distill_rank64_bf16.safetensors \
        https://huggingface.co/Comfy-Org/Wan-Animate-2/resolve/e7181fe1896b7f2ce34120d1a3663413548240d7/loras/lightx2v_I2V_14B_480p_cfg_step_distill_rank64_bf16.safetensors \
        85c4a61c30e0497aa44b91d93a893b624708461a56fe5485183b28fa07e2dfb3
fi
echo "Done. ComfyUI lists new files on its next model scan; restart it (portal or make switch) if they are missing."
