#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
source_dir="${1:?path to Lapilli checkout}"
test "$(git -C "$source_dir" rev-parse HEAD)" = 5f754e37a12122bdf0db37418db910295886147b
test -z "$(git -C "$source_dir" status --porcelain)"
docker build --resource memory=28g --resource cpu-quota=1600000 \
    --build-arg BUILD_JOBS=16 --build-arg BASALT_MODELS=museglimmer \
    --build-arg CUDA_TAG=12.9.1 --build-context gateway=. \
    -t gnuvil-ai/muse:5f754e37-cu129-cache1 -f Dockerfile "$source_dir"
