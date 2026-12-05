"""Gnuvil AI Lab: server-rendered UI and a small Unix-socket client."""

import asyncio
from datetime import datetime, timedelta, timezone
import hmac
import json
import math
import os
from pathlib import Path
import secrets
import time
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.datastructures import MutableHeaders

from service_config import load_yaml, validate_portal
import platform_ui
from platform_ui import configure as configure_platform, nav_state
from identity import extract_identity, read_identity_token

BASE = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("PORTAL_CONFIG", BASE.parent.parent / "configs/portal.yaml"))
SETTINGS = validate_portal(load_yaml(CONFIG_PATH))
SOCKET_PATH = os.environ.get("PORTAL_SOCKET", "/run/gnuvil-ai/controller.sock")
PROXY_TOKEN = os.environ.get("PORTAL_PROXY_TOKEN", "")
IDENTITY_TOKEN = read_identity_token(os.environ.get("PORTAL_IDENTITY_TOKEN_FILE", "/run/gnuvil-identity/token"))
IDENTITY_ENCODING = os.environ.get("PORTAL_IDENTITY_ENCODING", "raw")
TRUST_FORWARDED_IDENTITY = os.environ.get("PORTAL_TRUST_FORWARDED_IDENTITY", "false").lower() == "true"
COOKIE = "gnuvil_csrf"
# Pages allowed to show the portal in an iframe (e.g. the club hub). Empty keeps framing disabled.
EMBED_ORIGINS = SETTINGS.get("embed_origins", [])
FRAME_ANCESTORS = "'self' " + " ".join(EMBED_ORIGINS) if EMBED_ORIGINS else "'none'"
STATES = {"stopped": "중지됨", "starting": "시작 중", "ready": "접속 가능", "busy": "작업 중",
          "stopping": "종료 중", "error": "오류", "unknown": "확인 불가"}

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=[*SETTINGS["allowed_hosts"], "127.0.0.1"])
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")
templates.env.globals["nav_state"] = nav_state


def trusted_identity(headers):
    return extract_identity(headers, IDENTITY_TOKEN, IDENTITY_ENCODING, TRUST_FORWARDED_IDENTITY)


async def controller_request(payload):
    writer = None
    try:
        async with asyncio.timeout(4):
            reader, writer = await asyncio.open_unix_connection(SOCKET_PATH, limit=262144)
            writer.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
            response = await reader.readline()
            if not response.endswith(b"\n"):
                raise ValueError("Incomplete controller response")
            return json.loads(response)
    finally:
        if writer:
            writer.close()
            await writer.wait_closed()


_cache = None
_cache_until = 0
_cache_lock = asyncio.Lock()


async def snapshot():
    global _cache, _cache_until
    async with _cache_lock:
        if _cache is not None and time.monotonic() < _cache_until:
            return _cache
        try:
            response = await controller_request({"action": "snapshot"})
            if response.get("ok") is not True:
                raise ValueError("Controller snapshot failed")
            data = response["data"]
            data["connected"] = True
        except (OSError, ValueError, KeyError, TimeoutError):
            previous = _cache or {}
            data = {"connected": False, "stale": True, "operation": None,
                    "metrics": previous.get("metrics", {}), "collected_at": previous.get("collected_at"), "services": {
                key: {"state": "unknown", "reason": "서버와 연결되지 않았습니다. 운영자에게 문의하세요.", "can_stop": False}
                for key in SETTINGS["services"]
            }}
        _cache, _cache_until = data, time.monotonic() + 2
        return data


class SecurityMiddleware:
    """Authenticate without buffering or cancelling streamed static responses."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        denied = None
        if request.url.path != "/healthz":
            provided = request.headers.get("x-portal-token", "")
            if len(PROXY_TOKEN) < 32 or not hmac.compare_digest(provided.encode(), PROXY_TOKEN.encode()):
                denied = "인증된 Reverse Proxy를 통해 접속해 주세요."
            elif request.method not in {"GET", "HEAD"}:
                cookie = request.cookies.get(COOKIE, "")
                csrf = request.headers.get("x-csrf-token", "")
                if (request.headers.get("origin") != SETTINGS["public_origin"] or len(cookie) < 32
                        or not hmac.compare_digest(cookie.encode(), csrf.encode())
                        or request.headers.get("sec-fetch-site") == "cross-site"):
                    denied = "요청을 확인할 수 없습니다. 페이지를 새로고침해 주세요."

        async def secure_send(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update({
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer" if request.url.path == "/platform/discord/callback" else "same-origin",
                    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: https://0.gravatar.com; connect-src 'self'; frame-ancestors " + FRAME_ANCESTORS + "; base-uri 'none'; form-action 'self'",
                })
            await send(message)

        if denied:
            return await HTMLResponse(denied, status_code=403)(scope, receive, secure_send)
        await self.app(scope, receive, secure_send)


app.add_middleware(SecurityMiddleware)


async def platform_controller_request(payload):
    return await controller_request(payload)


configure_platform(app, platform_controller_request, BASE, SETTINGS["public_origin"], EMBED_ORIGINS)


def usage_percent(used, total=100):
    if (type(used) in (int, float) and type(total) in (int, float)
            and math.isfinite(total) and total > 0 and 0 <= used <= total):
        return used / total * 100
    return None


def render(request, template, data, *, message=None, catalog=None):
    csrf = request.cookies.get(COOKIE) or secrets.token_urlsafe(32)
    collected_at = data.get("collected_at")
    collected_time = None
    if collected_at:
        try:
            collected_time = datetime.fromisoformat(collected_at).astimezone(
                timezone(timedelta(hours=9), "KST")
            ).strftime("%Y-%m-%d %H:%M:%S KST")
        except (TypeError, ValueError):
            pass
    services = []
    active_gpu = data.get("active_gpu")
    for key, definition in SETTINGS["services"].items():
        state = data["services"].get(key, {"state": "unknown", "reason": "상태를 확인할 수 없습니다.", "can_stop": False})
        uptime = None
        try:
            started = datetime.fromisoformat(state.get("started_at", "").replace("Z", "+00:00"))
            seconds = int((datetime.now(timezone.utc) - started).total_seconds())
            if seconds >= 0:
                uptime = f"{seconds // 3600}시간 {(seconds % 3600) // 60}분" if seconds >= 3600 else f"{seconds // 60}분 {seconds % 60}초"
        except (ValueError, TypeError, OverflowError):
            pass
        services.append({**definition, **state, "id": key, "uptime": uptime,
                         "needs_confirm": "gpu_service" in definition and (active_gpu is None or any(other != definition["gpu_service"] for other in active_gpu))})
    categories = {}
    for service in services:
        categories.setdefault(service["category"], []).append(service)
    category_order = {"이미지 생성": 0, "언어 모델": 1, "시스템 진단": 2}
    category_groups = sorted(categories.items(), key=lambda item: (category_order.get(item[0], 3), item[0]))
    metrics = data["metrics"]
    gpu = metrics.get("gpu") or {}
    usage = {
        "gpu": usage_percent(gpu.get("utilization")),
        "vram": usage_percent(gpu.get("memory_used"), gpu.get("memory_total")),
        "ram": usage_percent(metrics.get("ram_used_mib"), metrics.get("ram_total_mib")),
        "storage": usage_percent(metrics.get("storage_used_mib"), metrics.get("storage_total_mib")),
    }
    response = templates.TemplateResponse(request=request, name=template, context={
        "settings": SETTINGS, "services": services, "category_groups": category_groups, "data": data, "states": STATES, "csrf": csrf, "message": message,
        "collected_time": collected_time, "usage": usage, "identity": trusted_identity(request.headers),
        "view": request.query_params.get("view", "all") if request.query_params.get("view", "all") in {"summary", "services", "all"} else "all",
        "focus_service": (request.path_params.get("service") if template == "service_detail.html" else request.query_params.get("service_id")) if (request.path_params.get("service") if template == "service_detail.html" else request.query_params.get("service_id")) in SETTINGS["services"] else None,
        "catalog": catalog,
    })
    if EMBED_ORIGINS:
        response.set_cookie(COOKIE, csrf, httponly=True, secure=True, samesite="none", path="/")
        prefix = f"{COOKIE}=".encode()
        response.raw_headers = [(k, v + b"; Partitioned" if k == b"set-cookie" and v.startswith(prefix) else v)
                                for k, v in response.raw_headers]
    else:
        response.set_cookie(COOKIE, csrf, httponly=True, secure=SETTINGS["public_origin"].startswith("https:"),
                            samesite="strict", path="/")
    return response


@app.get("/healthz")
async def health():
    # Liveness remains healthy during GPU or controller failure; no host details exposed.
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return render(request, "index.html", await snapshot())


async def member_catalog(request, service_id=None):
    if not nav_state(request)["role"]:
        return None
    assertion = {"uid": request.headers["x-authentik-uid"], "groups": request.headers["x-authentik-groups"],
                 "token": request.headers["x-platform-identity-token"]}
    try:
        return await controller_request({"action": "platform-catalog", "identity": assertion,
                                         "data": {} if service_id is None else {"id": service_id}})
    except (OSError, TimeoutError, ValueError):
        return {"ok": False}


@app.get("/services", response_class=HTMLResponse)
async def service_list(request: Request):
    return render(request, "services.html", await snapshot(), catalog=await member_catalog(request))


@app.get("/services/{service}", response_class=HTMLResponse)
async def service_detail(request: Request, service: str):
    if service not in SETTINGS["services"]:
        return HTMLResponse("서비스를 찾을 수 없습니다.", status_code=404)
    return render(request, "service_detail.html", await snapshot())


@app.get("/services/member/{service_id}", response_class=HTMLResponse)
async def member_service_detail(request: Request, service_id: str):
    result = await member_catalog(request, service_id)
    if result is None:
        return HTMLResponse("회원 인증을 확인해 주세요.", status_code=403)
    if result.get("code") == "not_found":
        return HTMLResponse("서비스를 찾을 수 없습니다.", status_code=404)
    if not result.get("ok"):
        return HTMLResponse("서비스 정보를 불러올 수 없습니다.", status_code=503)
    item = result["service"]
    if item.get("access") == "ready" and platform_ui.MEMBER_DOMAIN:
        item = {**item, "url": f"https://member-{item['id']}.{platform_ui.MEMBER_DOMAIN}"}
    return render(request, "member_service_detail.html", await snapshot(), catalog=item)


@app.get("/status", response_class=HTMLResponse)
async def status(request: Request):
    return render(request, "dashboard.html", await snapshot())


@app.get("/gpu-history")
async def gpu_history(seconds: int = 3600):
    if seconds not in {600, 1800, 3600, 21600, 86400, 604800}:
        return JSONResponse({"detail": "지원하지 않는 기간입니다."}, status_code=400)
    try:
        result = await controller_request({"action": "history", "seconds": seconds})
        if result.get("ok") is not True:
            raise ValueError("History unavailable")
        return JSONResponse(result["data"])
    except (OSError, ValueError, KeyError, TimeoutError):
        return JSONResponse({"detail": "GPU 기록을 가져올 수 없습니다."}, status_code=503)


@app.get("/models/manage", response_class=HTMLResponse)
async def manage_models(request: Request):
    return render(request, "models.html", await snapshot())


@app.get("/models")
async def models():
    try:
        result = await controller_request({"action": "models"})
        if not result.get("ok"):
            return JSONResponse({"detail": result.get("message", "모델 목록을 확인할 수 없습니다.")}, status_code=503)
        return JSONResponse(result["data"])
    except (OSError, ValueError, KeyError, TimeoutError):
        return JSONResponse({"detail": "모델 목록을 확인할 수 없습니다."}, status_code=503)


@app.post("/models/{action}")
async def model_action(request: Request, action: str):
    fields = {"inspect": ("url", "model-inspect"), "download": ("name", "model-download"), "delete": ("name", "model-delete")}
    if action not in fields:
        return JSONResponse({"detail": "지원하지 않는 요청입니다."}, status_code=400)
    try:
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > 2048:
                raise ValueError("요청이 너무 큽니다.")
        body = json.loads(raw)
        key, command = fields[action]
        expected = {key, "confirm"} if action == "delete" else {key}
        if not isinstance(body, dict) or set(body) != expected or not isinstance(body[key], str) or (action == "delete" and body["confirm"] is not True):
            raise ValueError("올바르지 않은 요청입니다.")
        payload = {"action": command, key: body[key]}
        if action == "delete":
            payload["confirm"] = True
        result = await controller_request(payload)
        return JSONResponse(result, status_code=200 if result.get("ok") else 400)
    except (ValueError, json.JSONDecodeError):
        return JSONResponse({"detail": "올바르지 않은 요청입니다."}, status_code=400)
    except (OSError, TimeoutError):
        return JSONResponse({"detail": "Controller에 연결할 수 없습니다."}, status_code=503)


@app.post("/services/{service}/{action}", response_class=HTMLResponse)
async def control(request: Request, service: str, action: str):
    global _cache_until
    if service not in SETTINGS["services"] or action not in {"start", "stop", "switch"}:
        return JSONResponse({"detail": "허용되지 않은 서비스 또는 요청입니다."}, status_code=400)
    try:
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > 1024:
                return JSONResponse({"detail": "요청이 너무 큽니다."}, status_code=413)
        if request.headers.get("content-type", "").split(";")[0] == "application/x-www-form-urlencoded":
            form = parse_qs(raw.decode(), strict_parsing=True) if raw else {}
            if set(form) - {"confirm"} or form.get("confirm", ["false"]) not in [["true"], ["false"]]:
                raise ValueError("Invalid form")
            payload = {"confirm": form.get("confirm") == ["true"]}
        else:
            payload = json.loads(raw or b"{}")
        if not isinstance(payload, dict) or set(payload) - {"confirm"} or type(payload.get("confirm", False)) is not bool:
            raise ValueError("Invalid confirmation")
        if action in {"start", "switch"}:
            data = await snapshot()
            state = data["services"].get(service, {})
            if state.get("state") in {"stopped", "error", "unknown"} and not state.get("can_start", False):
                return render(request, "dashboard.html", data,
                              message=state.get("start_reason") or "현재 서비스를 시작할 수 없습니다.")
        command = {"action": action, "service": service, "confirm": payload.get("confirm", False)}
        actor = trusted_identity(request.headers)
        if actor:
            command["actor"] = actor
        result = await controller_request(command)
        message = result.get("message", "요청을 처리할 수 없습니다.")
    except ValueError:
        return JSONResponse({"detail": "올바르지 않은 요청입니다."}, status_code=400)
    except (OSError, TimeoutError):
        message = "Controller에 연결할 수 없습니다. 실제 서비스 상태를 확인한 뒤 다시 시도해 주세요."
    _cache_until = 0
    return render(request, "dashboard.html", await snapshot(), message=message)
