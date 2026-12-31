"""Authenticate personal API keys against active GPU leases and relay LLM requests."""

import hmac
import json
from pathlib import Path
import re

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from platform_state import API_KEY_PATTERN

MAX_API_BODY_BYTES = 32 * 1024**2
MAX_ERROR_BODY_BYTES = 65536
SAFE_HEADER_VALUE = re.compile(r"[\x20-\x7e]{1,256}\Z")
SAFE_IP = re.compile(r"[A-Fa-f0-9:.]{2,64}\Z")

DEFAULT_UPSTREAMS = {
    "muse": "http://muse:8094",
    "strata": "http://strata:8092",
    "polystrata": "http://polystrata:8093",
    "llamacpp": "http://llamacpp:8080",
}

DEFAULT_SECRETS = {
    "muse": Path("/run/secrets/muse"),
    "strata": Path("/run/secrets/strata"),
    "polystrata": Path("/run/secrets/polystrata"),
}

SERVICE_ENDPOINTS = {
    "muse": {("GET", "models"), ("POST", "chat/completions")},
    "strata": {
        ("GET", "models"),
        ("POST", "chat/completions"),
        ("POST", "responses"),
        ("POST", "messages"),
        ("POST", "messages/count_tokens"),
    },
    "polystrata": {
        ("GET", "models"),
        ("POST", "chat/completions"),
        ("POST", "responses"),
        ("POST", "messages"),
        ("POST", "messages/count_tokens"),
    },
    "llamacpp": {
        ("GET", "models"),
        ("POST", "chat/completions"),
        ("POST", "completions"),
        ("POST", "responses"),
        ("POST", "messages"),
        ("POST", "embeddings"),
    },
}

PASSTHROUGH_ERROR_CODES = {400, 404, 409, 413, 415, 422, 429, 503}


def llm_api_endpoints(public_origin):
    base = public_origin.rstrip("/")
    return {
        "muse": {
            "id": "muse",
            "name": "Lapilli",
            "openai_base_url": f"{base}/api/muse/v1",
            "endpoints": ["/v1/models", "/v1/chat/completions"],
            "note": "모델 ID는 muse-glimmer입니다. 256K 문맥과 도구 호출을 지원합니다.",
        },
        "polystrata": {
            "id": "polystrata",
            "name": "PolyStrata",
            "openai_base_url": f"{base}/api/polystrata/v1",
            "anthropic_base_url": f"{base}/api/polystrata",
            "endpoints": ["/v1/models", "/v1/chat/completions", "/v1/responses", "/v1/messages", "/v1/messages/count_tokens"],
            "note": "요청의 model 필드로 Qwen4(qwen4-35b-a3b, qwen4-standard, qwen4-cyber)와 Gemma 4(gemma4-26b-a4b)를 선택할 수 있습니다.",
        },
        "strata": {
            "id": "strata",
            "name": "Strata",
            "openai_base_url": f"{base}/api/strata/v1",
            "anthropic_base_url": f"{base}/api/strata",
            "endpoints": ["/v1/models", "/v1/chat/completions", "/v1/responses", "/v1/messages", "/v1/messages/count_tokens"],
            "note": "OpenAI Chat·Responses 및 Anthropic Messages 호환 클라이언트를 모두 지원합니다.",
        },
        "llamacpp": {
            "id": "llamacpp",
            "name": "llama.cpp",
            "openai_base_url": f"{base}/api/llamacpp/v1",
            "anthropic_base_url": f"{base}/api/llamacpp",
            "endpoints": ["/v1/models", "/v1/chat/completions", "/v1/completions", "/v1/responses", "/v1/messages", "/v1/embeddings"],
            "note": "/v1/models에서 조회한 GGUF 모델 ID를 model 필드에 지정해 호출합니다.",
        },
    }


def api_error(status_code, message, error_type):
    headers = {"Cache-Control": "no-store"}
    if status_code == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(
        {"type": "error", "error": {"message": message, "type": error_type}},
        status_code=status_code,
        headers=headers,
    )


def extract_api_key(headers):
    auth_values = headers.getlist("authorization")
    x_key_values = headers.getlist("x-api-key")
    if len(auth_values) > 1 or len(x_key_values) > 1:
        return None
    bearer = ""
    if auth_values and auth_values[0].strip():
        raw_auth = auth_values[0].strip()
        if raw_auth[:7].lower() != "bearer ":
            return None
        bearer = raw_auth[7:].strip()
        if not bearer:
            return None
    x_key = x_key_values[0].strip() if x_key_values else ""
    if bearer and x_key and not hmac.compare_digest(bearer.encode("utf-8"), x_key.encode("utf-8")):
        return None
    candidate = bearer or x_key
    if not candidate or not API_KEY_PATTERN.fullmatch(candidate):
        return None
    return candidate


def configure_llm_api(app, controller_request, secret_getter, *, upstreams=None, secret_paths=None, portal_call=None):
    def read_backend_key(service):
        path = (secret_paths or DEFAULT_SECRETS).get(service)
        if path is None:
            return None
        try:
            key = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        return key

    @app.api_route("/api/{service}/v1/{endpoint:path}",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
                   include_in_schema=False)
    async def relay_llm_api(request: Request, service: str, endpoint: str):
        allowed = SERVICE_ENDPOINTS.get(service)
        if allowed is None:
            return api_error(404, "지원하지 않는 언어 모델 서비스 경로입니다.", "not_found_error")
        if (request.method, endpoint) not in allowed:
            if any(ep == endpoint for _, ep in allowed):
                return api_error(405, "허용되지 않은 HTTP 메서드입니다.", "invalid_request_error")
            return api_error(404, "지원하지 않는 API 엔드포인트입니다.", "not_found_error")

        raw_key = extract_api_key(request.headers)
        if raw_key is None:
            return api_error(401, "유효한 개인 API 키가 필요합니다. 포털의 사용자 설정에서 API 키를 발급받아 주세요.",
                             "authentication_error")

        secret = secret_getter()
        if not isinstance(secret, str) or len(secret) < 32 or not secret.isascii():
            return api_error(503, "플랫폼 인증 설정을 확인할 수 없습니다.", "api_error")
        try:
            auth_result = await controller_request({
                "action": "platform-api-key-access",
                "identity": {"token": secret},
                "data": {"service": service, "api_key": raw_key},
            })
        except (OSError, TimeoutError, ValueError):
            return api_error(503, "인증 컨트롤러에 연결할 수 없습니다.", "api_error")

        if not auth_result.get("ok"):
            code = auth_result.get("code")
            if code == "unauthorized":
                return api_error(401, auth_result.get("message", "유효하지 않거나 만료된 API 키입니다."),
                                 "authentication_error")
            if code == "forbidden":
                return api_error(403, auth_result.get("message", "현재 해당 언어 모델 서비스의 GPU 사용권이 없거나 공개 범위에 포함되지 않습니다."),
                                 "permission_error")
            return api_error(503, "사용권 상태를 확인할 수 없습니다.", "api_error")

        body = None
        if request.method == "POST":
            media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if media_type != "application/json":
                return api_error(415, "Content-Type은 application/json이어야 합니다.", "invalid_request_error")
            buf = bytearray()
            async for chunk in request.stream():
                if len(buf) + len(chunk) > MAX_API_BODY_BYTES:
                    return api_error(413, "요청 본문이 최대 허용 크기(32 MiB)를 초과했습니다.", "invalid_request_error")
                buf.extend(chunk)
            body = bytes(buf)

        return await relay(request, service, f"/v1/{endpoint}", body, auth_result)

    async def relay(request, service, path, body, auth_result):
        upstream_headers = {}
        if service in DEFAULT_SECRETS:
            backend_key = read_backend_key(service)
            if not backend_key:
                return api_error(503, "언어 모델 백엔드 연결 설정을 확인해 주세요.", "api_error")
            upstream_headers["Authorization"] = "Bearer " + backend_key
        if service == "polystrata":
            upstream_headers["X-Gnuvil-Via"] = "api"
            if isinstance(auth_result.get("uid"), str) and SAFE_HEADER_VALUE.fullmatch(auth_result["uid"]):
                upstream_headers["X-Gnuvil-Uid"] = auth_result["uid"]
            forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            if forwarded and SAFE_IP.fullmatch(forwarded):
                upstream_headers["X-Real-IP"] = forwarded

        if request.method == "POST":
            upstream_headers["Content-Type"] = "application/json"
        for header in ("Accept", "Anthropic-Version", "Anthropic-Beta"):
            value = request.headers.get(header, "").strip()
            if value and SAFE_HEADER_VALUE.fullmatch(value):
                upstream_headers[header] = value

        client = httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(1800, connect=5))
        upstream_base = (upstreams or DEFAULT_UPSTREAMS)[service].rstrip("/")
        target_url = upstream_base + path
        upstream_req = client.build_request(request.method, target_url, content=body, headers=upstream_headers)
        try:
            result = await client.send(upstream_req, stream=True)
        except httpx.HTTPError:
            await client.aclose()
            return api_error(503, "언어 모델 백엔드에 연결할 수 없습니다.", "api_error")

        kind = result.headers.get("content-type", "").split(";")[0].strip().lower()
        reply_headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        if result.headers.get("x-gnuvil-chat-logging") == "on":
            reply_headers["X-Gnuvil-Chat-Logging"] = "on"

        accepted = result.status_code == 200 or (path == "/api/models/load" and result.status_code == 202)
        if accepted and kind in {"text/event-stream", "application/json"}:
            async def chunks():
                try:
                    async for data in result.aiter_bytes():
                        yield data
                finally:
                    await result.aclose()
                    await client.aclose()

            return StreamingResponse(chunks(), status_code=result.status_code, media_type=kind, headers=reply_headers)

        try:
            if result.status_code in PASSTHROUGH_ERROR_CODES and kind == "application/json":
                err = bytearray()
                async for piece in result.aiter_bytes():
                    if len(err) + len(piece) > MAX_ERROR_BODY_BYTES:
                        err.clear()
                        break
                    err.extend(piece)
                if err:
                    try:
                        parsed = json.loads(err)
                        if isinstance(parsed, dict):
                            return Response(content=bytes(err), status_code=result.status_code,
                                            media_type="application/json", headers=reply_headers)
                    except ValueError:
                        pass
            status = result.status_code if result.status_code in PASSTHROUGH_ERROR_CODES else 502
            return api_error(status, "언어 모델 요청을 처리할 수 없습니다.", "api_error")
        finally:
            await result.aclose()
            await client.aclose()

    @app.api_route("/api", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"], include_in_schema=False)
    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"], include_in_schema=False)
    async def unknown_api_route():
        return api_error(404, "지원하지 않는 API 경로입니다.", "not_found_error")

    if portal_call is None:
        return

    # Browser tests use the portal session and CSRF middleware, never a stored personal key.
    async def require_lease(request, service):
        if service not in SERVICE_ENDPOINTS:
            raise HTTPException(404)
        try:
            access = await portal_call(request, "platform-builtin-gpu-access", {"id": service}, gateway=True)
            if access.get("ok") is True:
                queue = await portal_call(request, "platform-gpu-queue", {})
                lease = queue.get("active") or {}
                if (queue.get("ok") is True and lease.get("builtin_key") == service
                        and lease.get("status") == "ready"):
                    return {"uid": request.headers.get("x-authentik-uid")}
        except (PermissionError, OSError, TimeoutError, ValueError):
            pass
        raise HTTPException(403, "해당 서비스의 GPU 사용권과 준비 상태를 확인해 주세요.")

    async def read_input(request, limit):
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise HTTPException(415)
        buf = bytearray()
        async for chunk in request.stream():
            if len(buf) + len(chunk) > limit:
                raise HTTPException(413)
            buf.extend(chunk)
        try:
            data = json.loads(buf)
            if isinstance(data, dict) and isinstance(data.get("model"), str) and data["model"].strip():
                return data
        except (ValueError, RecursionError):
            pass
        raise HTTPException(400, "모델을 선택해 주세요.")

    @app.get("/llm-test/{service}/models")
    async def test_models(request: Request, service: str):
        user = await require_lease(request, service)
        path = "/api/models" if service == "polystrata" else "/v1/models"
        return await relay(request, service, path, None, user)

    @app.post("/llm-test/polystrata/load")
    async def load_model(request: Request):
        user = await require_lease(request, "polystrata")
        data = await read_input(request, 1024)
        body = json.dumps({"model": data["model"]}).encode()
        return await relay(request, "polystrata", "/api/models/load", body, user)

    @app.post("/llm-test/{service}/run")
    async def test_completion(request: Request, service: str):
        user = await require_lease(request, service)
        data = await read_input(request, 32768)
        prompt = data.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4000:
            raise HTTPException(400, "프롬프트를 1~4,000자로 입력해 주세요.")
        payload = {"model": data["model"], "messages": [{"role": "user", "content": prompt}],
                   "stream": True, "max_tokens": 512, "stream_options": {"include_usage": True}}
        return await relay(request, service, "/v1/chat/completions", json.dumps(payload).encode(), user)
