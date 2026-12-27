ARG STRATA_POLICY_BASE=compiled
ARG STRATA_VISION_BASE=vision-compiled
ARG STRATA_GATEWAY_BASE=runtime
FROM ghcr.io/astral-sh/uv:0.10.9@sha256:10902f58a1606787602f303954cea099626a4adb02acbac4c69920fe9d278f82 AS uv
FROM nvidia/cuda:12.9.1-devel-ubuntu24.04@sha256:e542739fcaa4f45da5add8c4cf5769783a61628b2518304a5bbe4ace468b8c8f AS compiled
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates git cmake ninja-build build-essential python3 libgomp1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/Strata
ENV STRATA_NVCC=/usr/local/cuda/bin/nvcc STRATA_ISA_FLOOR=avx STRATA_EXPERIMENTAL_SM60=1
RUN git init && git remote add origin https://github.com/Niko1221/Strata.git \
    && git fetch --depth 1 origin 5b5df5c206da229f3b68069034b8f85d7eff482b \
    && git checkout --detach FETCH_HEAD
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./terminal/
RUN cd terminal && uv sync --locked --no-dev --no-install-project --python /usr/bin/python3
ENV PATH="/opt/Strata/terminal/.venv/bin:${PATH}" PYTHONPATH=/opt/q4lp \
    STRATA_Q4LP_DIR=/data/q4lp STRATA_LANG_POLICY_STATE=/data/q4lp-state
COPY port-q4lp.py /tmp/port-q4lp.py
RUN git init /opt/q4lp \
    && git -C /opt/q4lp fetch --depth 1 https://github.com/Burntgogi/qwen4-35B-lang-output.git 58feebe8108710ec7d0682a352e43dfaf5752b4d \
    && git -C /opt/q4lp checkout --detach FETCH_HEAD \
    && python /tmp/port-q4lp.py /opt/Strata /opt/q4lp \
    && c++ -std=c++20 -O2 -fPIC -shared -march=x86-64 \
      /opt/q4lp/native/qwen4_policy_capi.cpp -o /opt/q4lp/native/qwen4_policy.so
# Compile only. Full setup needs a visible GPU and can acquire model files.
# Limit memory-heavy nvcc tasks independently of the overall Ninja parallelism.
ARG STRATA_JOBS=18
RUN --mount=type=cache,id=strata-0232-sm70-q4lite-q4lp,target=/build,sharing=locked \
    cmake -G Ninja -S engine -B /build -DCMAKE_BUILD_TYPE=Release \
      -DSTRATA_GEOMETRY=q4_lite \
      -DSTRATA_BUILD_TESTS=OFF -DSTRATA_ENABLE_CUDA=ON -DSTRATA_NATIVE_EXPERTS=ON \
      -DSTRATA_Q6K_EXPERTS=ON -DSTRATA_EXPERIMENTAL_SM60=ON \
      -DCMAKE_CUDA_ARCHITECTURES=70 -DCMAKE_CUDA_COMPILER="$STRATA_NVCC" \
      -DSTRATA_ISA_FLOOR="$STRATA_ISA_FLOOR" -DSTRATA_PORTABLE=OFF \
    && sed -i '/^build .*: CUDA_COMPILER__/a\  pool = cuda_compile' /build/build.ninja \
    && printf '\npool cuda_compile\n  depth = 6\n' >> /build/CMakeFiles/rules.ninja \
    && cmake --build /build --target strata -j "$STRATA_JOBS" \
    && mkdir -p terminal/engine-cuda12 \
    && cp /build/strata /build/CMakeCache.txt terminal/engine-cuda12/ \
    && if test -f /build/libstrata_kq.so; then cp /build/libstrata_kq.so terminal/engine-cuda12/; fi \
    && cuobjdump --list-elf terminal/engine-cuda12/strata | grep 'sm_70' > /opt/sm70.txt \
    && readelf -d terminal/engine-cuda12/strata | grep -E 'lib(cudart|cublas).*so\.12'
WORKDIR /opt/Strata/terminal
COPY prepare.py gateway.py preset.json availability.json ./
USER 65534:65534
ENTRYPOINT ["python", "-u", "gateway.py"]

FROM compiled AS vision-compiled
USER root
WORKDIR /opt/Strata
RUN --mount=type=cache,id=strata-0232-vision-sm70-avx,target=/vision,sharing=locked \
    cmake -G Ninja -S terminal/tools/vision -B /vision -DCMAKE_BUILD_TYPE=Release \
      -DSTRATA_VISION_CUDA=ON -DSTRATA_PORTABLE=OFF -DSTRATA_ISA_FLOOR="$STRATA_ISA_FLOOR" \
      -DCMAKE_CUDA_ARCHITECTURES=70 -DCMAKE_CUDA_COMPILER="$STRATA_NVCC" \
    && cmake --build /vision --target strata-vision -j "$STRATA_JOBS" \
    && cp /vision/bin/strata-vision terminal/engine-cuda12/ \
    && cuobjdump --list-elf terminal/engine-cuda12/strata-vision | grep 'sm_70' > /opt/vision-sm70.txt \
    && readelf -d terminal/engine-cuda12/strata-vision | grep -E 'libcublas.*so\.12'

FROM ${STRATA_VISION_BASE} AS vision-source

# Apply the request default independently of the CUDA compilation.
FROM ${STRATA_POLICY_BASE} AS runtime
USER root
COPY --from=vision-source /opt/Strata/terminal/engine-cuda12/strata-vision /opt/Strata/terminal/engine-cuda12/strata-vision
COPY --from=vision-source /opt/vision-sm70.txt /opt/vision-sm70.txt
COPY configure-q4lp-default.py /tmp/configure-q4lp-default.py
RUN python /tmp/configure-q4lp-default.py /opt/q4lp/qwen4_lang_policy/serving.py
USER 65534:65534

FROM ${STRATA_GATEWAY_BASE} AS model-router
COPY prepare.py gateway.py preset.json availability.json ./
