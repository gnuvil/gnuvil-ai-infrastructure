FROM ghcr.io/astral-sh/uv:0.10.9@sha256:10902f58a1606787602f303954cea099626a4adb02acbac4c69920fe9d278f82 AS uv
FROM nvidia/cuda:12.9.1-devel-ubuntu24.04@sha256:e542739fcaa4f45da5add8c4cf5769783a61628b2518304a5bbe4ace468b8c8f
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates git cmake ninja-build build-essential python3 libgomp1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/Strata
ENV STRATA_NVCC=/usr/local/cuda/bin/nvcc STRATA_ISA_FLOOR=avx STRATA_EXPERIMENTAL_SM60=1
RUN git init && git remote add origin https://github.com/Niko1221/Strata.git \
    && git fetch --depth 1 origin 5b5df5c206da229f3b68069034b8f85d7eff482b \
    && git checkout --detach FETCH_HEAD
# Compile only. Full setup needs a visible GPU and can acquire model files.
# Qwen4 GGUF uses the main strata executable compiled for the q4_lite geometry.
ARG STRATA_JOBS=18
RUN --mount=type=cache,id=strata-0232-sm70-q4lite,target=/build,sharing=locked \
    cmake -G Ninja -S engine -B /build -DCMAKE_BUILD_TYPE=Release \
      -DSTRATA_GEOMETRY=q4_lite -DSTRATA_BUILD_TESTS=OFF -DSTRATA_ENABLE_CUDA=ON -DSTRATA_NATIVE_EXPERTS=ON \
      -DSTRATA_Q6K_EXPERTS=ON -DSTRATA_EXPERIMENTAL_SM60=ON \
      -DCMAKE_CUDA_ARCHITECTURES=70 -DCMAKE_CUDA_COMPILER="$STRATA_NVCC" \
      -DSTRATA_ISA_FLOOR="$STRATA_ISA_FLOOR" -DSTRATA_PORTABLE=OFF \
    && grep -Fx 'STRATA_GEOMETRY:STRING=q4_lite' /build/CMakeCache.txt \
    && grep -F 'q4_lite.hpp' /build/strata_geometry/strata/core/geometry_selected.hpp \
    && cmake --build /build --target strata -j "$STRATA_JOBS" \
    && mkdir -p terminal/engine-cuda12 \
    && cp /build/strata /build/CMakeCache.txt terminal/engine-cuda12/ \
    && if test -f /build/libstrata_kq.so; then cp /build/libstrata_kq.so terminal/engine-cuda12/; fi \
    && cuobjdump --list-elf terminal/engine-cuda12/strata | grep 'sm_70' > /opt/sm70.txt \
    && readelf -d terminal/engine-cuda12/strata | grep -E 'lib(cudart|cublas).*so\.12'
RUN --mount=type=cache,id=strata-0232-vision-sm70-avx,target=/vision,sharing=locked \
    cmake -G Ninja -S terminal/tools/vision -B /vision -DCMAKE_BUILD_TYPE=Release \
      -DSTRATA_VISION_CUDA=ON -DSTRATA_PORTABLE=OFF -DSTRATA_ISA_FLOOR="$STRATA_ISA_FLOOR" \
      -DCMAKE_CUDA_ARCHITECTURES=70 -DCMAKE_CUDA_COMPILER="$STRATA_NVCC" \
    && cmake --build /vision --target strata-vision -j "$STRATA_JOBS" \
    && cp /vision/bin/strata-vision terminal/engine-cuda12/ \
    && cuobjdump --list-elf terminal/engine-cuda12/strata-vision | grep 'sm_70' > /opt/vision-sm70.txt \
    && readelf -d terminal/engine-cuda12/strata-vision | grep -E 'libcublas.*so\.12'
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /opt/Strata/terminal
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --python /usr/bin/python3
ENV PATH="/opt/Strata/terminal/.venv/bin:${PATH}"
COPY prepare.py gateway.py preset.json availability.json ./
USER 65534:65534
ENTRYPOINT ["python", "-u", "gateway.py"]
