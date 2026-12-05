FROM nvidia/cuda:12.9.1-devel-ubuntu24.04@sha256:e542739fcaa4f45da5add8c4cf5769783a61628b2518304a5bbe4ace468b8c8f AS llama-source

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates cmake curl git build-essential python3 \
    && rm -rf /var/lib/apt/lists/*
RUN git init /opt/llama.cpp && git -C /opt/llama.cpp remote add origin https://github.com/ggml-org/llama.cpp.git \
    && git -C /opt/llama.cpp fetch --depth 1 origin 0a069810e605f3d5486bfea489164dba46647614 \
    && git -C /opt/llama.cpp checkout --detach FETCH_HEAD
# Build UI from the same pinned source and npm lockfile.
FROM node:24.23.0-bookworm-slim@sha256:8e12e31d005d7c14673383bdc64449a483168ec397230792c493fce5c28013e8 AS ui-build
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates git python3 build-essential \
    && rm -rf /var/lib/apt/lists/*
COPY --from=llama-source /opt/llama.cpp /opt/llama.cpp
WORKDIR /opt/llama.cpp/ui/apps/chat
RUN npm ci --no-audit --no-fund \
    && LLAMA_UI_VERSION=0a06981 VITE_PUBLIC_HUGGING_FACE=false npm run build \
    && test -s dist/index.html \
    && (cd dist && find . -type f -print0 | sort -z | xargs -0 sha256sum > /tmp/ui.sha256)

FROM llama-source
COPY router-safety.py /tmp/router-safety.py
RUN python3 /tmp/router-safety.py && rm /tmp/router-safety.py
COPY --from=ui-build /opt/llama.cpp/ui/apps/chat/dist/ /opt/llama.cpp/ui/apps/chat/dist/
COPY --from=ui-build /tmp/ui.sha256 /tmp/ui.sha256
RUN cd /opt/llama.cpp/ui/apps/chat/dist \
    && sha256sum --check /tmp/ui.sha256 \
    && rm /tmp/ui.sha256
ARG LLAMACPP_BUILD_JOBS=4
RUN mkdir -p /tmp/cuda-link \
    && test -f /usr/local/cuda/lib64/stubs/libcuda.so \
    && ln -s /usr/local/cuda/lib64/stubs/libcuda.so /tmp/cuda-link/libcuda.so.1 \
    && cmake -S /opt/llama.cpp -B /opt/llama.cpp/build \
    -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=70 \
    -DCMAKE_EXE_LINKER_FLAGS=-Wl,-rpath-link,/tmp/cuda-link \
    -DGGML_NATIVE=OFF -DGGML_AVX=ON -DGGML_AVX2=OFF -DGGML_AVX512=OFF \
    -DGGML_FMA=OFF -DGGML_F16C=ON -DGGML_BMI2=OFF \
    -DGGML_CPU_ALL_VARIANTS=OFF -DLLAMA_CURL=OFF -DLLAMA_BUILD_UI=ON -DLLAMA_USE_PREBUILT_UI=OFF \
    && cmake --build /opt/llama.cpp/build --config Release --target llama-server -j "$LLAMACPP_BUILD_JOBS" \
    && test -x /opt/llama.cpp/build/bin/llama-server \
    && test -s /opt/llama.cpp/build/ui/apps/chat/ui.cpp \
    && rm -rf /tmp/cuda-link
RUN apt-get update && apt-get install -y --no-install-recommends python3-aiohttp \
    && rm -rf /var/lib/apt/lists/*
ENV LD_LIBRARY_PATH=/opt/llama.cpp/build/bin
COPY lifecycle.py /opt/gnuvil-llamacpp/lifecycle.py
USER 65534:65534
EXPOSE 8080
ENTRYPOINT ["/usr/bin/python3", "/opt/gnuvil-llamacpp/lifecycle.py"]
