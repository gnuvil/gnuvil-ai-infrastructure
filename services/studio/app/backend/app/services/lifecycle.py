"""Host-only cooperative drain for Studio's HTTP requests and job queue."""

import time
import contextvars
import os
from pathlib import Path

from aiohttp import web
from identity import extract_identity, read_identity_token
from starlette.datastructures import Headers

SOCKET = Path("/run/gnuvil-studio/lifecycle.sock")
IDENTITY_TOKEN = read_identity_token("/run/gnuvil-identity/studio-token")
CURRENT_ACTOR = contextvars.ContextVar("gnuvil_studio_actor", default=None)
drained = False
inflight = 0
idle_since = None
work_count = 0
work_inflight = 0
last_work_end = None
was_work_busy = False
WORK_PREFIXES = (
    "/api/generate", "/api/img2img", "/api/inpaint", "/api/controlnet_generate",
    "/api/preprocess/", "/api/ipadapter_generate", "/api/upscale",
    "/api/qwen_generate", "/api/qwen_edit", "/api/video_generate",
    "/api/video_interpolate", "/api/video_upscale",
)


def record_work(*, started=False, finished=False):
    global work_count, last_work_end, was_work_busy
    now = time.monotonic()
    if started:
        work_count += 1
        was_work_busy = True
        last_work_end = now
    if finished:
        last_work_end = now


def state(action="state", minimum_idle=0, *, hold=False):
    global drained, idle_since, work_count, last_work_end, was_work_busy
    # Imported lazily: queue_service also consults the admission gate.
    from app.services import queue_service
    queue = queue_service.get_queue_snapshot()
    queue_busy = bool(queue["queued"]) or queue["current"] is not None
    work_busy = queue_busy or work_inflight > 0
    busy = inflight > 0 or work_busy
    now = time.monotonic()
    if queue_busy:
        work_count = max(work_count, 1)
        was_work_busy = True
        last_work_end = now
    elif was_work_busy and not work_busy:
        was_work_busy = False
        last_work_end = now
    if busy:
        idle_since = None
    elif idle_since is None:
        idle_since = now
    idle = 0 if busy else int(now - idle_since)
    if action == "resume":
        drained = False
    elif action == "drain" and (hold or (not busy and idle >= minimum_idle)):
        drained = True
    activity = dict(queue_service.get_activity())
    work_idle = None
    if work_count > 0:
        work_idle = 0 if work_busy else (int(now - last_work_end) if last_work_end is not None else 0)
    activity["work_count"] = work_count
    activity["work_idle_seconds"] = work_idle
    return {"ready": True, "busy": busy, "drained": drained, "idle_seconds": idle,
            "activity": activity}


def actor_from_headers(headers) -> dict | None:
    """The actor a request carries, read exactly the way the admission middleware reads it.

    The middleware only runs for HTTP scopes, so a WebSocket handshake has to ask here instead.
    """
    return extract_identity(headers, IDENTITY_TOKEN, os.environ.get("STUDIO_IDENTITY_ENCODING", "raw"),
                            os.environ.get("STUDIO_TRUST_FORWARDED_IDENTITY", "false").lower() == "true")


class AdmissionMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global inflight, idle_since, work_inflight
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        write_request = scope["method"] not in {"GET", "HEAD", "OPTIONS"}
        if drained and write_request:
            from starlette.responses import JSONResponse
            return await JSONResponse({"detail": "Studio is shutting down"}, status_code=503)(scope, receive, send)
        scope = dict(scope)
        scope.setdefault("headers", [])
        actor = actor_from_headers(Headers(scope=scope))
        token = CURRENT_ACTOR.set(actor)
        scope["headers"] = [(key, value) for key, value in scope["headers"]
                            if not key.lower().startswith(b"x-authentik-") and key.lower() != b"x-identity-token"]
        path = scope.get("path", "")
        is_work_write = scope["method"] == "POST" and any(
            path == prefix or (prefix.endswith("/") and path.startswith(prefix)) for prefix in WORK_PREFIXES
        )
        if write_request:
            inflight += 1
            idle_since = None
        if is_work_write:
            work_inflight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            CURRENT_ACTOR.reset(token)
            if is_work_write:
                work_inflight -= 1
            if write_request:
                inflight -= 1
                idle_since = None


async def start_control():
    async def handle(request):
        minimum = 0
        hold = False
        if request.path == "/drain":
            try:
                body = await request.json()
                if not isinstance(body, dict) or body.keys() - {"min_idle_seconds", "hold"}:
                    raise ValueError()
                minimum = body.get("min_idle_seconds", 0)
                hold = body.get("hold", False)
                if (type(minimum) is not int or minimum < 0 or type(hold) is not bool
                        or (hold and "min_idle_seconds" in body)):
                    raise ValueError()
            except (ValueError, TypeError):
                raise web.HTTPBadRequest()
        import json
        return web.json_response(state(request.path.lstrip("/"), minimum, hold=hold),
                                 dumps=lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    app = web.Application(client_max_size=1024)
    app.add_routes([web.get("/state", handle), web.post("/drain", handle), web.post("/resume", handle)])
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    if SOCKET.exists():
        if not SOCKET.is_socket():
            raise RuntimeError("Refusing to replace a non-socket lifecycle path")
        SOCKET.unlink()
    try:
        await web.UnixSite(runner, str(SOCKET)).start()
        SOCKET.chmod(0o600)
    except Exception:
        await runner.cleanup()
        raise
    return runner
