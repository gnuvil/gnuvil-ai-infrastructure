FROM ghcr.io/astral-sh/uv:0.10.9@sha256:10902f58a1606787602f303954cea099626a4adb02acbac4c69920fe9d278f82 AS uv
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never
COPY services/portal/pyproject.toml services/portal/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
ADD https://github.com/Niko1221/Strata.git#5b5df5c206da229f3b68069034b8f85d7eff482b:terminal/serve/web /app/strata-web/
COPY services/portal/prepare_strata_ui.py ./
RUN python prepare_strata_ui.py /app/strata-web
COPY scripts/strata_ui.py scripts/llm_api.py scripts/service_config.py scripts/platform_state.py scripts/platform_auth.py scripts/platform_ui.py scripts/identity.py ./
COPY configs/platform-policy.yaml ./platform-policy.yaml
COPY services/strata/availability.json /services/strata/availability.json
COPY services/polystrata/availability.json /services/polystrata/availability.json
COPY services/portal/app.py ./
COPY services/portal/templates ./templates
COPY services/portal/static ./static
# Uploaded assets may arrive with mode 0600; the runtime user must be able to read them.
RUN chmod -R a+rX /app/static
USER 10001:10001
EXPOSE 8080
CMD ["/app/.venv/bin/uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-proxy-headers", "--no-access-log", "--limit-concurrency", "64"]
