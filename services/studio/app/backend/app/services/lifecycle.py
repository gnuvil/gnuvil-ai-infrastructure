"""Host-only cooperative drain for Studio's HTTP requests and job queue."""

import time
from pathlib import Path

from aiohttp import web

SOCKET = Path("/run/gnuvil-studio/lifecycle.sock")
drained = False
inflight = 0
idle_since = None


def state(action="state", minimum_idle=0):
    global drained, idle_since
    # Imported lazily: queue_service also consults the admission gate.
    from app.services import queue_service
    queue = queue_service.get_queue_snapshot()
    busy = inflight > 0 or bool(queue["queued"]) or queue["current"] is not None
    now = time.monotonic()
    if busy:
        idle_since = None
    elif idle_since is None:
        idle_since = now
    idle = 0 if busy else int(now - idle_since)
    if action == "resume":
        drained = False
    elif action == "drain" and not busy and idle >= minimum_idle:
        drained = True
    return {"ready": True, "busy": busy, "drained": drained, "idle_seconds": idle}


class AdmissionMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global inflight, idle_since
        if scope["type"] != "http" or scope["method"] in {"GET", "HEAD", "OPTIONS"}:
            return await self.app(scope, receive, send)
        if drained:
            from starlette.responses import JSONResponse
            return await JSONResponse({"detail": "Studio is shutting down"}, status_code=503)(scope, receive, send)
        inflight += 1
        idle_since = None
        try:
            await self.app(scope, receive, send)
        finally:
            inflight -= 1
            idle_since = None


async def start_control():
    async def handle(request):
        minimum = 0
        if request.path == "/drain":
            try:
                body = await request.json()
                if not isinstance(body, dict) or body.keys() - {"min_idle_seconds"}:
                    raise ValueError()
                minimum = body.get("min_idle_seconds", 0)
                if type(minimum) is not int or minimum < 0:
                    raise ValueError()
            except (ValueError, TypeError):
                raise web.HTTPBadRequest()
        return web.json_response(state(request.path.lstrip("/"), minimum))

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
