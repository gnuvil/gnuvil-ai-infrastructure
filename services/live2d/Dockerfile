# Live2D Studio: a static WebGL2 Live2D viewer (no GPU, no server-side code).
# Source: l2l2l4/langcore-live2d-studio, a fork of Misakago/langcore-live2d-studio (AGPL-3.0) that adds the
# Haneul character pack. Pinned by commit; BuildKit verifies the git checkout.
ARG LIVE2D_COMMIT=0e39ff8dfb6cbd2b573742d3edd8df8ecb5da83f

FROM node:24-bookworm-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS build
ARG LIVE2D_COMMIT
ADD https://github.com/l2l2l4/langcore-live2d-studio.git#${LIVE2D_COMMIT} /src
WORKDIR /src
# Electron and koffi are optional and only used by the local desktop-pet mode, so no install scripts run.
ENV ELECTRON_SKIP_BINARY_DOWNLOAD=1 \
    npm_config_update_notifier=false
RUN npm ci --ignore-scripts --no-audit --no-fund \
    && npm run build

# Same nginx image as portal-proxy, already present on the VM.
FROM nginx:stable-alpine@sha256:8eb04fe3b385090e9aa02961f77398ad09b6bf33ab07f6669a5bb7acce22c0d3
COPY --from=build /src/dist /usr/share/nginx/live2d
COPY nginx.conf /etc/nginx/live2d.conf
USER 101:101
EXPOSE 8080
ENTRYPOINT ["nginx", "-c", "/etc/nginx/live2d.conf", "-g", "daemon off;"]
