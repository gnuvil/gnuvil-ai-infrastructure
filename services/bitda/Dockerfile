# bitda (빚다): image -> 3D character service for the club V100.
#
# Stage `base` is the CUDA 12.6 toolkit + uv image the Python envs on /srv/ai-data/bitda were built and validated
# in (CUDA 12.6 is the last line that still builds for Volta sm_70). setup-data.sh builds it with plain
# `docker build --target base` (no Compose labels) to (re)build those envs. The final stage adds only the small
# web app; the heavy envs, repos and weights stay on the data volume and are mounted read-only.
FROM nvidia/cuda:12.6.3-devel-ubuntu22.04@sha256:d49bb8a4ff97fb5fe477947a3f02aa8c0a53eae77e11f00ec28618a0bcaa2ad1 AS base
ENV DEBIAN_FRONTEND=noninteractive TZ=Asia/Seoul
RUN apt-get update && apt-get install -y --no-install-recommends \
      git git-lfs curl ca-certificates build-essential ninja-build cmake pkg-config \
      libgl1 libegl1 libgles2 libglib2.0-0 libsm6 libxext6 libxrender1 libxi6 libxkbcommon0 \
      libxfixes3 libxxf86vm1 libx11-6 libxcursor1 libxinerama1 libxrandr2 libeigen3-dev libgomp1 \
 && rm -rf /var/lib/apt/lists/*
# open3d >= 0.19 needs libusb; pymeshlab plugins need libOpenGL/GLU
RUN apt-get update && apt-get install -y --no-install-recommends libusb-1.0-0 libopengl0 libglu1-mesa \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.8@sha256:1d31be550ff927957472b2a491dc3de1ea9b5c2d319a9cea5b6a48021e2990a6 /uv /uvx /usr/local/bin/
ENV HOME=/bitda/home \
    UV_CACHE_DIR=/bitda/cache/uv \
    UV_PYTHON_INSTALL_DIR=/bitda/cache/python \
    HF_HOME=/bitda/cache/hf \
    HF_HUB_DISABLE_TELEMETRY=1 \
    CUDA_HOME=/usr/local/cuda \
    TORCH_CUDA_ARCH_LIST=7.0 \
    PYTHONUNBUFFERED=1
WORKDIR /bitda

FROM base AS service
# The web app gets its own Python (not one of the stage envs on the data volume).
RUN UV_PYTHON_INSTALL_DIR=/opt/python UV_CACHE_DIR=/tmp/uv-cache uv venv --python 3.12 /opt/bitda/venv \
 && UV_CACHE_DIR=/tmp/uv-cache uv pip install --python /opt/bitda/venv/bin/python \
      aiohttp==3.14.5 aiohappyeyeballs==2.7.1 aiosignal==1.4.0 attrs==26.1.0 frozenlist==1.8.0 \
      multidict==7.2.1 propcache==0.5.4 yarl==1.25.1 idna==3.20 typing-extensions==4.16.0 pillow==13.0.0 \
 && rm -rf /tmp/uv-cache && chmod -R a+rX /opt/python /opt/bitda
# 3D viewer (Apache-2.0, self-contained bundle), pinned by hash
RUN mkdir -p /opt/bitda/app/static/vendor \
 && curl -fsSL -o /opt/bitda/app/static/vendor/model-viewer.min.js \
      https://cdn.jsdelivr.net/npm/@google/model-viewer@4.4.0/dist/model-viewer.min.js \
 && echo "18b2e711035aa4705ee281530a55dc2338ff05eed3d70ae16d54105282a75ed5  /opt/bitda/app/static/vendor/model-viewer.min.js" | sha256sum -c -
COPY pipeline /opt/bitda/pipeline
COPY app /opt/bitda/app
RUN chmod -R a+rX /opt/bitda/app /opt/bitda/pipeline
ENV BITDA_PIPELINE=/opt/bitda/pipeline PYTHONPATH=/opt/gnuvil-shared:/opt/bitda/app PYTHONDONTWRITEBYTECODE=1
USER 1000:1000
WORKDIR /opt/bitda/app
EXPOSE 8000
CMD ["/opt/bitda/venv/bin/python", "/opt/bitda/app/server.py"]
