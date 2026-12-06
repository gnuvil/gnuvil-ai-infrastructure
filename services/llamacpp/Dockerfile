FROM nvidia/cuda:12.9.1-devel-ubuntu24.04@sha256:e542739fcaa4f45da5add8c4cf5769783a61628b2518304a5bbe4ace468b8c8f

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates cmake curl git build-essential python3 \
    && rm -rf /var/lib/apt/lists/*
RUN git init /opt/llama.cpp && git -C /opt/llama.cpp remote add origin https://github.com/ggml-org/llama.cpp.git \
    && git -C /opt/llama.cpp fetch --depth 1 origin 0a069810e605f3d5486bfea489164dba46647614 \
    && git -C /opt/llama.cpp checkout --detach FETCH_HEAD
COPY router-safety.py /tmp/router-safety.py
RUN python3 /tmp/router-safety.py && rm /tmp/router-safety.py
# b13004 (a105b19) differs from 0a06981 only in src/models/qwen4exp.cpp.
# Its official UI avoids executing Vite/Rolldown native binaries on Ivy Bridge.
COPY ui-b13004.sha256 /tmp/ui-b13004.sha256
RUN curl --fail --silent --show-error --location --retry 3 \
      https://github.com/ggml-org/llama.cpp/releases/download/b13004/llama-b13004-ui.tar.gz \
      --output /tmp/llama-b13004-ui.tar.gz \
    && cd /tmp && sha256sum --check ui-b13004.sha256 \
    && mkdir -p /opt/llama.cpp/ui/apps/chat/dist \
    && tar -xzf llama-b13004-ui.tar.gz --strip-components=1 \
       -C /opt/llama.cpp/ui/apps/chat/dist \
    && test -s /opt/llama.cpp/ui/apps/chat/dist/index.html \
    && rm /tmp/llama-b13004-ui.tar.gz /tmp/ui-b13004.sha256
ARG LLAMACPP_BUILD_JOBS=4
RUN mkdir -p /tmp/cuda-link \
    && test -f /usr/local/cuda/lib64/stubs/libcuda.so \
    && ln -s /usr/local/cuda/lib64/stubs/libcuda.so /tmp/cuda-link/libcuda.so.1 \
    && cmake -S /opt/llama.cpp -B /opt/llama.cpp/build \
    -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=70 \
    -DCMAKE_EXE_LINKER_FLAGS=-Wl,-rpath-link,/tmp/cuda-link \
    -DGGML_NATIVE=OFF -DGGML_AVX=ON -DGGML_AVX2=OFF -DGGML_AVX512=OFF \
    -DGGML_FMA=OFF -DGGML_F16C=ON -DGGML_BMI2=OFF \
    -DGGML_CPU_ALL_VARIANTS=OFF -DLLAMA_CURL=OFF -DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF \
    && cmake --build /opt/llama.cpp/build --config Release --target llama-server -j "$LLAMACPP_BUILD_JOBS" \
    && test -x /opt/llama.cpp/build/bin/llama-server \
    && test -s /opt/llama.cpp/build/ui/apps/chat/ui.cpp \
    && rm -rf /tmp/cuda-link
RUN apt-get update && apt-get install -y --no-install-recommends python3-aiohttp \
    && rm -rf /var/lib/apt/lists/*
ENV LD_LIBRARY_PATH=/opt/llama.cpp/build/bin
COPY lifecycle.py /opt/gnuvil-llamacpp/lifecycle.py
COPY chatlog.py /opt/gnuvil-llamacpp/chatlog.py
USER 65534:65534
EXPOSE 8080
ENTRYPOINT ["/usr/bin/python3", "/opt/gnuvil-llamacpp/lifecycle.py"]
