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

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.datastructures import MutableHeaders

from service_config import START_BLOCKS, load_portal, validate_portal
from llm_api import llm_api_endpoints
import platform_ui
from platform_ui import configure as configure_platform, humanize_mib, humanize_minutes, nav_state
from identity import extract_identity, read_identity_token

BASE = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("PORTAL_CONFIG", BASE.parent.parent / "configs/portal.yaml"))
SETTINGS = validate_portal(load_portal(CONFIG_PATH))
SOCKET_PATH = os.environ.get("PORTAL_SOCKET", "/run/gnuvil-ai/controller.sock")
PROXY_TOKEN = os.environ.get("PORTAL_PROXY_TOKEN", "")
IDENTITY_TOKEN = read_identity_token(os.environ.get("PORTAL_IDENTITY_TOKEN_FILE", "/run/gnuvil-identity/token"))
IDENTITY_ENCODING = os.environ.get("PORTAL_IDENTITY_ENCODING", "raw")
TRUST_FORWARDED_IDENTITY = os.environ.get("PORTAL_TRUST_FORWARDED_IDENTITY", "false").lower() == "true"
COOKIE = "gnuvil_csrf"
# Pages allowed to show the portal in an iframe (e.g. the club hub). Empty keeps framing disabled.
EMBED_ORIGINS = SETTINGS.get("embed_origins", [])
FRAME_ANCESTORS = "'self' " + " ".join(EMBED_ORIGINS) if EMBED_ORIGINS else "'none'"
STATES = {"paused": "준비 중", "stopped": "중지됨", "starting": "시작 중", "ready": "접속 가능", "busy": "작업 중",
          "stopping": "종료 중", "error": "오류", "unknown": "확인 불가"}

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=[*SETTINGS["allowed_hosts"], "127.0.0.1"])
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")
templates.env.globals["nav_state"] = nav_state
templates.env.globals["viewer_name"] = lambda request: (trusted_identity(request.headers) or {}).get("name")
templates.env.globals["llm_apis"] = llm_api_endpoints(SETTINGS["public_origin"])
templates.env.filters["minutes"] = humanize_minutes
templates.env.filters["mib"] = humanize_mib


def trusted_identity(headers):
    return extract_identity(headers, IDENTITY_TOKEN, IDENTITY_ENCODING, TRUST_FORWARDED_IDENTITY)


async def controller_request(payload):
    writer = None
    budget = 6 if isinstance(payload, dict) and payload.get("action") == "platform-api-key-access" else 4
    try:
        async with asyncio.timeout(budget):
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
                key: {"state": "unknown", "reason": "서버와 연결되지 않았습니다. 운영자에게 문의하세요."}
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
        is_api = request.url.path == "/api" or request.url.path.startswith("/api/")
        denied = None
        if request.url.path != "/healthz":
            provided = request.headers.get("x-portal-token", "")
            if len(PROXY_TOKEN) < 32 or not hmac.compare_digest(provided.encode(), PROXY_TOKEN.encode()):
                denied = "인증된 Reverse Proxy를 통해 접속해 주세요."
            elif not is_api and request.method not in {"GET", "HEAD"}:
                cookie = request.cookies.get(COOKIE, "")
                csrf = request.headers.get("x-csrf-token", "")
                if (request.headers.get("origin") != SETTINGS["public_origin"] or len(cookie) < 32
                        or not hmac.compare_digest(cookie.encode(), csrf.encode())
                        or request.headers.get("sec-fetch-site") == "cross-site"):
                    denied = "요청을 확인할 수 없습니다. 페이지를 새로고침해 주세요."

        async def secure_send(message):
            if message["type"] == "http.response.start":
                # Versioned font files hold no member data; everything else stays uncached.
                font = (not denied and message["status"] == 200
                        and request.url.path.startswith("/static/fonts/"))
                MutableHeaders(scope=message).update({
                    "Cache-Control": "private, max-age=31536000, immutable" if font else "no-store",
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer" if request.url.path == "/platform/discord/callback" else "same-origin",
                    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: https://0.gravatar.com; connect-src 'self'; frame-ancestors " + FRAME_ANCESTORS + "; base-uri 'none'; form-action 'self'",
                })
                if request.url.path in {"/strata/", "/polystrata/"} and not denied:
                    MutableHeaders(scope=message)["Content-Security-Policy"] = (
                        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                        "img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'; "
                        "base-uri 'none'; object-src 'none'; frame-src 'none'; form-action 'self'")
            await send(message)

        if denied:
            if is_api:
                return await JSONResponse(
                    {"type": "error", "error": {"message": denied, "type": "permission_error"}},
                    status_code=403,
                )(scope, receive, secure_send)
            return await HTMLResponse(denied, status_code=403)(scope, receive, secure_send)
        await self.app(scope, receive, secure_send)


app.add_middleware(SecurityMiddleware)


async def platform_controller_request(payload):
    return await controller_request(payload)


configure_platform(app, platform_controller_request, BASE, SETTINGS["public_origin"], EMBED_ORIGINS,
                   display_name=lambda request: (trusted_identity(request.headers) or {}).get("name"))


def usage_percent(used, total=100):
    if (type(used) in (int, float) and type(total) in (int, float)
            and math.isfinite(total) and total > 0 and 0 <= used <= total):
        return used / total * 100
    return None


def render(request, template, data, *, message=None, catalog=None, queue=None):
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
    for key, definition in SETTINGS["services"].items():
        state = data["services"].get(key, {"state": "unknown", "reason": "상태를 확인할 수 없습니다."})
        if reason := START_BLOCKS.get(definition.get("gpu_service")):
            state = {"state": "paused", "reason": reason}
        uptime = None
        try:
            started = datetime.fromisoformat(state.get("started_at", "").replace("Z", "+00:00"))
            seconds = int((datetime.now(timezone.utc) - started).total_seconds())
            if seconds >= 0:
                uptime = f"{seconds // 3600}시간 {(seconds % 3600) // 60}분" if seconds >= 3600 else f"{seconds // 60}분 {seconds % 60}초"
        except (ValueError, TypeError, OverflowError):
            pass
        services.append({**definition, **state, "id": key, "uptime": uptime})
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
        "catalog": catalog, "queue": queue,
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


async def viewer_queue(request):
    """The viewer's view of the lease queue, so cards can offer links to permitted viewers.

    Display only: the gateway and Controller enforce access. Unknown means no access link.
    """
    if not nav_state(request)["role"]:
        return None
    assertion = {"uid": request.headers["x-authentik-uid"], "groups": request.headers["x-authentik-groups"],
                 "token": request.headers["x-platform-identity-token"]}
    try:
        result = await controller_request({"action": "platform-gpu-queue", "identity": assertion, "data": {}})
    except (OSError, TimeoutError, ValueError):
        return None
    return result if result.get("ok") else None


@app.get("/services", response_class=HTMLResponse)
async def service_list(request: Request):
    return render(request, "services.html", await snapshot(), catalog=await member_catalog(request),
                  queue=await viewer_queue(request))


@app.get("/services/{service}", response_class=HTMLResponse)
async def service_detail(request: Request, service: str):
    if service not in SETTINGS["services"]:
        return HTMLResponse("서비스를 찾을 수 없습니다.", status_code=404)
    return render(request, "service_detail.html", await snapshot(), queue=await viewer_queue(request))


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
    queue = None if request.query_params.get("view") == "summary" else await viewer_queue(request)
    return render(request, "dashboard.html", await snapshot(), queue=queue)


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


def require_model_member(request: Request):
    if not nav_state(request)["role"]:
        raise HTTPException(status_code=403, detail="동아리 회원 권한이 필요합니다.")


@app.get("/models/manage", response_class=HTMLResponse, dependencies=[Depends(require_model_member)])
async def manage_models(request: Request):
    return render(request, "models.html", await snapshot())


@app.get("/models", dependencies=[Depends(require_model_member)])
async def models():
    try:
        result = await controller_request({"action": "models"})
        if not result.get("ok"):
            return JSONResponse({"detail": result.get("message", "모델 목록을 확인할 수 없습니다.")}, status_code=503)
        return JSONResponse(result["data"])
    except (OSError, ValueError, KeyError, TimeoutError):
        return JSONResponse({"detail": "모델 목록을 확인할 수 없습니다."}, status_code=503)


@app.post("/models/{action}", dependencies=[Depends(require_model_member)])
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
