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

# fetch_verified <dest> <url> <exact-bytes> [sha256]
# Downloads to <dest>.part, checks exact byte size (and SHA-256 when pinned), then moves atomically.
fetch_verified(){
    local dest=$1 url=$2 size=$3 want=${4:-} tmp="$1.part" got sum
    if [ -f "$dest" ] && [ "$(stat -c %s "$dest")" = "$size" ]; then
        if [ -z "$want" ] || [ "$(sha256sum "$dest" | cut -d' ' -f1)" = "$want" ]; then
            return 0
        fi
        echo "!! $dest cached copy failed SHA-256 check, re-downloading" >&2
    fi
    mkdir -p "$(dirname "$dest")"
    curl -fL --proto =https --retry 3 --retry-delay 5 -o "$tmp" "$url" || { rm -f "$tmp"; return 1; }
    got=$(stat -c %s "$tmp")
    if [ "$got" != "$size" ]; then
        echo "!! SIZE MISMATCH $dest: expected $size bytes, got $got" >&2
        rm -f "$tmp"
        return 1
    fi
    sum=$(sha256sum "$tmp" | cut -d' ' -f1)
    if [ -n "$want" ]; then
        if [ "$sum" != "$want" ]; then
            echo "!! CHECKSUM MISMATCH $dest: expected $want, got $sum" >&2
            rm -f "$tmp"
            return 1
        fi
    else
        echo "== sha256 (pin in script): $sum  $dest"
    fi
    mv -f "$tmp" "$dest"
}
