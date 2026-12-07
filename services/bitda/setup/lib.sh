# Shared helpers for env builds. Runs inside the setup image (Dockerfile target base) as uid 1000, no GPU, 11 GB memory cap.
set -euo pipefail
export MAX_JOBS=16                 # club rule: builds use 12-16 threads (checked: ~12.7 GB available, container cap 11 GB)
export CMAKE_BUILD_PARALLEL_LEVEL=$MAX_JOBS
export TORCH_CUDA_ARCH_LIST=7.0         # V100 only
export FORCE_CUDA=1
mkdir -p /bitda/repos /bitda/envs /bitda/home
clone(){ [ -d /bitda/repos/$2 ] || git clone --depth 1 ${3:+--branch $3} "$1" /bitda/repos/$2; }
venv(){ [ -x /bitda/envs/$1/bin/python ] || uv venv --python "$2" /bitda/envs/$1; source /bitda/envs/$1/bin/activate; }
TORCH_CU124="--index-url https://download.pytorch.org/whl/cu124"
stamp(){ echo "== $(date +%T) $*"; }
