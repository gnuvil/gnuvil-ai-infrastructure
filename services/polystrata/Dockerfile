FROM ghcr.io/astral-sh/uv:0.10.9@sha256:10902f58a1606787602f303954cea099626a4adb02acbac4c69920fe9d278f82 AS uv
FROM nvidia/cuda:12.9.1-devel-ubuntu24.04@sha256:e542739fcaa4f45da5add8c4cf5769783a61628b2518304a5bbe4ace468b8c8f
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git cmake ninja-build build-essential python3 libgomp1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/PolyStrata
ENV STRATA_NVCC=/usr/local/cuda/bin/nvcc STRATA_ISA_FLOOR=avx STRATA_EXPERIMENTAL_SM60=1
RUN git init && git remote add origin https://github.com/simplexai-labs/PolyStrata.git \
    && git fetch --depth 1 origin 013e7298ae9de41b4fa4c7204567c0bd74a28b42 \
    && git checkout --detach FETCH_HEAD
ARG POLYSTRATA_JOBS=12
RUN --mount=type=cache,id=polystrata-013e729-sm70-avx,target=/build,sharing=locked \
    cmake -G Ninja -S engine -B /build -DCMAKE_BUILD_TYPE=Release \
      -DSTRATA_BUILD_POLY=ON -DSTRATA_ENABLE_CUDA=ON -DSTRATA_EXPERIMENTAL_SM60=ON \
      -DSTRATA_BUILD_TESTS=OFF -DSTRATA_PORTABLE=OFF -DSTRATA_ISA_FLOOR=avx \
      -DSTRATA_POLY_MMQ=OFF -DCMAKE_CUDA_ARCHITECTURES=70 -DCMAKE_CUDA_COMPILER="$STRATA_NVCC" \
    && cmake --build /build --target strata-poly -j "$POLYSTRATA_JOBS" \
    && mkdir -p terminal/engine-poly \
    && cp /build/strata-poly terminal/engine-poly/ \
    && cuobjdump --list-elf terminal/engine-poly/strata-poly | grep 'sm_70' > /opt/polystrata-sm70.txt \
    && readelf -d terminal/engine-poly/strata-poly | grep -E 'lib(cudart|cublas).*so\.12'
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /opt/PolyStrata/terminal
RUN uv venv --python /usr/bin/python3 .venv && uv pip install --python .venv/bin/python -r requirements.txt aiohttp==3.14.5
ENV PATH="/opt/PolyStrata/terminal/.venv/bin:${PATH}"
COPY prepare.py gateway.py preset.json model.sha256 availability.json ./
USER 65534:65534
ENTRYPOINT ["python", "-u", "gateway.py"]
