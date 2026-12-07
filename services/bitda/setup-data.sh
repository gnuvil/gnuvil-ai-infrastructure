#!/bin/sh
# Prepares host folders for bitda (빚다). With --build it also builds the four stage envs and downloads the
# weights into /srv/ai-data/bitda (about 70 GB including the uv cache; 1-2 hours, 16 build threads, 11 GB RAM).
# Creates missing folders only; never changes ownership of existing data recursively.
set -eu
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo' >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)
base=/srv/ai-data
[ -d "$base" ] || { echo "Mount the data volume at $base first" >&2; exit 1; }

# Stage envs, repos, weights (read-only for the service; the HF cache stays writable for trust_remote_code modules)
install -d -m 0755 -o 1000 -g 1000 "$base/bitda" "$base/bitda/cache" "$base/bitda/cache/hf" "$base/bitda/runs"
# Jobs (uploads, meshes, textures, rigs, previews, logs) and the stage processes' HOME
install -d -m 0750 -o 1000 -g 1000 "$base/outputs/bitda" "$base/state/bitda"

if [ "${1:-}" = "--build" ]; then
    if [ -n "$(docker ps -q --filter label=org.gnuvil.gpu.lease)" ] || \
       [ -n "$(docker ps -q --filter label=com.docker.compose.project=gnuvil-ai --filter label=com.docker.compose.service=comfyui)" ] || \
       [ -n "$(docker ps -q --filter label=com.docker.compose.project=gnuvil-ai --filter label=com.docker.compose.service=llamacpp)" ] || \
       [ -n "$(docker ps -q --filter label=com.docker.compose.project=gnuvil-ai --filter label=com.docker.compose.service=bitda)" ]; then
        echo "A GPU lease or GPU service is running; build when the AI VM is idle (it needs 11 GB RAM)." >&2
        exit 1
    fi
    # Plain docker build/run, never Compose: Compose labels on a throwaway container would look like a second
    # official service to the lease checks.
    docker build --target base -t gnuvil-bitda/setup:cu126 "$here"
    docker run --rm -u 1000:1000 --memory 11g --memory-swap 11g --label org.gnuvil.bitda=setup \
        -v "$base/bitda:/bitda" -v "$here/setup:/bitda/setup:ro" gnuvil-bitda/setup:cu126 \
        bash -lc 'bash /bitda/setup/build-all.sh \
                  && /bitda/envs/hy21/bin/python /bitda/setup/download_models.py \
                  && /bitda/envs/hy20/bin/python /bitda/setup/patch_hy20.py'
fi
echo "OK. Envs: $(ls "$base/bitda/envs" 2>/dev/null | tr '\n' ' ')"
for env in hy21 hy20 mva skt; do
    [ -f "$base/bitda/envs/$env/.bitda-ok" ] || echo "!! env $env is not built: run sudo $0 --build"
done
