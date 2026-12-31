# syntax=docker/dockerfile:1
# Build with build.sh against the pinned Lapilli source.
ARG CUDA_TAG=12.9.1
# ------------------------------------------------------------------ build stage
FROM nvcr.io/nvidia/cuda:${CUDA_TAG}-devel-ubuntu24.04@sha256:020bc241a628776338f4d4053fed4c38f6f7f3d7eb5919fecb8de313bb8ba47c AS builder

# Models built into the image (cmake -DBASALT_MODELS): by default the eight model families of the eleven models
# Lapilli serves, the release's list (DaisyRose-27B and Tinfield-1 are fine-tunes of the 27B and the Flash-Next),
# which is also what "all" builds for a V100. A semicolon list of architecture ids from BASALT_BUILTIN_MODELS
# (see cmake/models.cmake) builds only those.
ARG BASALT_MODELS=museglimmer
ARG BUILD_JOBS=16

RUN apt-get update \
    && apt-get install -o Dpkg::Options::=--force-unsafe-io -y --no-install-recommends \
        ca-certificates cmake git python3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/basalt
COPY . /opt/basalt/

# The build makes .venv with uv (cmake/python_env.cmake) on the image's /usr/bin/python3, which the final stage has at the
# same path: never on a Python uv would download into the builder's home, which the final stage does not copy.
# COPY preserves checkout modes. Keep the shipped sources readable by the runtime user even with umask 077.
# The web-only docs are removed after the build, which stamps a checkout with missing tracked files as modified.
RUN chmod -R a+rX,go-w serve tools data docs pyproject.toml uv.lock LICENSE THIRD_PARTY_LICENSES \
    && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DBASALT_MODELS="${BASALT_MODELS}" \
       -DCMAKE_CUDA_ARCHITECTURES=70 \
    && UV_PYTHON=/usr/bin/python3 UV_PYTHON_PREFERENCE=only-system UV_PYTHON_DOWNLOADS=never \
       cmake --build build --parallel ${BUILD_JOBS} \
    && rm -rf docs/img docs/community docs/assets

# Muse has 2048-row prefill chunks. Expose the existing engine's periodic
# checkpoints so a new chat can reuse the stable part inside a long system turn.
RUN file=src/models/museglimmer/session_internal.hpp \
    && grep -q 'int64_t checkpoint_lag_rows() const override' "$file" \
    && sed -i '/int64_t checkpoint_lag_rows() const override/a\    int64_t prompt_checkpoint_rows() const override { return 2 * kChunk; }' "$file" \
    && cmake --build build --target basalt --parallel ${BUILD_JOBS}

FROM ghcr.io/astral-sh/uv:0.10.9@sha256:10902f58a1606787602f303954cea099626a4adb02acbac4c69920fe9d278f82 AS uv
# ----------------------------------------------------------------- final stage
FROM nvcr.io/nvidia/cuda:${CUDA_TAG}-runtime-ubuntu24.04@sha256:1287141d283b8f06f45681b56a48a85791398c615888b1f96bfb9fc981392d98

# The base already carries cuBLAS, the one CUDA library the engine loads (the
# CUDA runtime is linked into it). python3 is what the venv's python points at;
# the FFmpeg libraries are loaded at run time for video input.
RUN apt-get update \
    && apt-get install -o Dpkg::Options::=--force-unsafe-io -y --no-install-recommends \
        ca-certificates libgomp1 python3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/basalt

# The runtime tree: the binaries, the server and the tools it imports, the data/
# the engine reads, the docs, the venv, and the licences.
COPY --from=builder /opt/basalt/.venv            /opt/basalt/.venv
COPY --from=builder /opt/basalt/bin              /opt/basalt/bin

COPY --from=builder /opt/basalt/serve            /opt/basalt/serve
COPY --from=builder /opt/basalt/tools            /opt/basalt/tools
COPY --from=builder /opt/basalt/data             /opt/basalt/data
COPY --from=builder /opt/basalt/docs             /opt/basalt/docs
COPY --from=builder /opt/basalt/pyproject.toml \
                  /opt/basalt/uv.lock \
                  /opt/basalt/
COPY --from=builder /opt/basalt/LICENSE \
                  /opt/basalt/THIRD_PARTY_LICENSES \
                  /opt/basalt/

# The bytecode is compiled here, as the read-only tree cannot take it at run
# time; unchecked-hash keeps it valid whatever the files' times.
RUN python3 -m compileall -q -j 4 --invalidation-mode unchecked-hash \
        /opt/basalt/serve /opt/basalt/tools /opt/basalt/.venv/lib

# The ubuntu base's own uid 1000 user gives way to basalt, which owns /data and
# nothing else: the tree under /opt/basalt stays root's.
RUN if getent passwd ubuntu >/dev/null; then userdel ubuntu && rm -rf /home/ubuntu; fi \
    && if getent group ubuntu >/dev/null; then groupdel ubuntu; fi \
    && groupadd --gid 1000 basalt \
    && useradd --uid 1000 --gid basalt --home-dir /data --no-create-home --shell /usr/sbin/nologin basalt \
    && mkdir -p /data /models \
    && chown basalt:basalt /data

ENV HOME=/data \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/basalt/bin:$PATH

USER 1000:1000

# Check the same import the server needs before it starts.
RUN .venv/bin/python -c "import serve.doctor"

USER root
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=gateway /pyproject.toml /uv.lock /opt/gateway/
RUN cd /opt/gateway && uv sync --locked --no-dev --no-install-project --python /usr/bin/python3
USER 65534:65534
EXPOSE 8094
ENTRYPOINT ["/opt/gateway/.venv/bin/python", "-u", "/opt/gateway/gateway.py"]
