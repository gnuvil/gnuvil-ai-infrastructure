FROM ghcr.io/astral-sh/uv:0.10.9@sha256:10902f58a1606787602f303954cea099626a4adb02acbac4c69920fe9d278f82 AS uv
FROM nvidia/cuda:12.9.1-devel-ubuntu24.04@sha256:e542739fcaa4f45da5add8c4cf5769783a61628b2518304a5bbe4ace468b8c8f
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git cmake ninja-build build-essential python3 libgomp1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/PolyStrata
ENV STRATA_NVCC=/usr/local/cuda/bin/nvcc STRATA_ISA_FLOOR=avx STRATA_EXPERIMENTAL_SM60=1
RUN git init && git remote add origin https://github.com/simplexai-labs/PolyStrata.git \
    && git fetch --depth 1 origin 610521a6d9208dcfdd57af7b0d42a04bffcd22b1 \
    && git checkout --detach FETCH_HEAD
ARG POLYSTRATA_JOBS=18
RUN --mount=type=cache,id=polystrata-610521a-sm70-avx,target=/build,sharing=locked \
    cmake -G Ninja -S engine -B /build -DCMAKE_BUILD_TYPE=Release \
      -DSTRATA_BUILD_POLY=ON -DSTRATA_ENABLE_CUDA=ON -DSTRATA_EXPERIMENTAL_SM60=ON \
      -DSTRATA_BUILD_TESTS=OFF -DSTRATA_PORTABLE=OFF -DSTRATA_ISA_FLOOR=avx \
      -DSTRATA_POLY_MMQ=OFF -DCMAKE_CUDA_ARCHITECTURES=70 -DCMAKE_CUDA_COMPILER="$STRATA_NVCC" \
    && cmake --build /build --target strata-poly -j "$POLYSTRATA_JOBS" \
    && mkdir -p terminal/engine-poly \
    && cp /build/strata-poly terminal/engine-poly/ \
    && cuobjdump --list-elf terminal/engine-poly/strata-poly | grep 'sm_70' > /opt/polystrata-sm70.txt \
    && readelf -d terminal/engine-poly/strata-poly | grep -E 'lib(cudart|cublas).*so\.12'
RUN --mount=type=cache,id=polystrata-vision-610521a-sm70-avx,target=/vision,sharing=locked \
    cmake -G Ninja -S terminal/tools/vision -B /vision -DCMAKE_BUILD_TYPE=Release \
      -DSTRATA_VISION_CUDA=ON -DSTRATA_PORTABLE=OFF -DSTRATA_ISA_FLOOR=avx \
      -DCMAKE_CUDA_ARCHITECTURES=70 -DCMAKE_CUDA_COMPILER="$STRATA_NVCC" \
    && cmake --build /vision --target strata-vision -j "$POLYSTRATA_JOBS" \
    && cp /vision/bin/strata-vision terminal/engine-poly/ \
    && cuobjdump --list-elf terminal/engine-poly/strata-vision | grep 'sm_70' > /opt/vision-sm70.txt \
    && readelf -d terminal/engine-poly/strata-vision | grep -E 'libcublas.*so\.12'
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /opt/PolyStrata/terminal
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --python /usr/bin/python3
ENV PATH="/opt/PolyStrata/terminal/.venv/bin:${PATH}"
COPY prepare.py gateway.py preset.json model.sha256 availability.json ./
USER 65534:65534
ENTRYPOINT ["python", "-u", "gateway.py"]
