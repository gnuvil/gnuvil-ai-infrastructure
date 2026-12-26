"""Host-only lifecycle control for the pinned ComfyUI PromptQueue."""

import hmac
import json
import contextvars
from collections import Counter
import os
from pathlib import Path
import time
from identity import extract_identity, read_identity_token

SOCKET_PATH = Path("/run/gnuvil-comfyui/lifecycle.sock")
CURRENT_ACTOR = contextvars.ContextVar("gnuvil_comfy_actor", default=None)
IDENTITY_TOKEN = read_identity_token("/run/gnuvil-identity/token")
# Only Image AI Studio may queue prompts. The internal token above is known to Studio and ComfyUI alone
# (NPM never gets it), so a prompt without it comes from someone using ComfyUI directly. Set
# COMFY_STUDIO_ONLY=false to accept direct prompts again.
STUDIO_ONLY = os.environ.get("COMFY_STUDIO_ONLY", "true").strip().lower() not in {"false", "0", "no", "off"}
STUDIO_ONLY_MESSAGE = "ComfyUI에는 직접 작업을 보낼 수 없습니다. Image AI Studio에서 생성해 주세요."
PROMPT_PATHS = {"/prompt", "/api/prompt"}


def from_studio(headers, token=None):
    """True only for exactly one X-Identity-Token header equal to the configured internal token."""
    token = IDENTITY_TOKEN if token is None else token
    getter = getattr(headers, "getall", None)
    values = list(getter("X-Identity-Token", [])) if getter else [headers.get("X-Identity-Token", "")]
    if len(token) < 32 or len(values) != 1:
        return False
    try:
        return hmac.compare_digest(values[0].encode("ascii"), token.encode("ascii"))
    except UnicodeError:
        return False


class WorkAdmissionClosed(RuntimeError):
    pass


class QueueLifecycle:
    def __init__(self, server):
        self.queue = server.prompt_queue
        self.enqueue = self.queue.put
        self.notify_queue_updated = server.queue_updated
        self.drained = False
        self.idle_since = None
        self.work_count = 0
        self.last_work_end = None
        self.was_busy = False
        self.actors = {}

    def activity(self, *, busy=False):
        """Called under the upstream queue RLock; metadata never affects drain."""
        pending, running = self.queue.queue, self.queue.currently_running
        if not isinstance(pending, list) or not isinstance(running, dict):
            return None
        try:
            queued_ids = [item[1] for item in pending]
            running_ids = [item[1] for item in running.values()]
            ids = queued_ids + running_ids
            if not all(isinstance(pid, str) and len(pid) <= 128 for pid in ids):
                return None
            counts = Counter(ids)
            self.actors = {pid: actor for pid, actor in self.actors.items() if pid in counts}
            users, unknown = {}, {"running": 0, "queued": 0}
            for kind, jobs in (("running", running_ids), ("queued", queued_ids)):
                for pid in jobs:
                    record = self.actors.get(pid) if counts[pid] == 1 else None
                    actor = record[0] if record else None
                    if actor is None or len(actor["uid"]) > 80 or len(users) >= 8 and actor["uid"] not in users:
                        unknown[kind] += 1
                        continue
                    user = users.setdefault(actor["uid"], {"uid": actor["uid"], "name": actor["name"][:48],
                                                            "running": 0, "queued": 0, "oldest_submitted_at": record[1]})
                    user[kind] += 1
                    user["oldest_submitted_at"] = min(user["oldest_submitted_at"], record[1])
            work_idle = None
            if self.work_count > 0:
                work_idle = 0 if busy else (int(time.monotonic() - self.last_work_end)
                                            if self.last_work_end is not None else 0)
            return {"active_users": list(users.values()), "unknown_running": unknown["running"],
                    "unknown_queued": unknown["queued"], "work_count": self.work_count,
                    "work_idle_seconds": work_idle}
        except (KeyError, IndexError, TypeError):
            return None

    def state(self, *, action="state", minimum_idle=0, hold=False):
        with self.queue.mutex:
            busy = self.queue.get_tasks_remaining() > 0
            now = time.monotonic()
            if busy:
                self.idle_since = None
                self.work_count = max(self.work_count, 1)
                self.was_busy = True
                self.last_work_end = now
            else:
                if self.idle_since is None:
                    self.idle_since = now
                if self.was_busy:
                    self.was_busy = False
                    self.last_work_end = now
            idle_seconds = 0 if busy else int(now - self.idle_since)
            if action == "resume":
                self.drained = False
            elif action == "drain" and (hold or (not busy and idle_seconds >= minimum_idle)):
                self.drained = True
            result = {"ready": True, "busy": busy, "drained": self.drained, "idle_seconds": idle_seconds}
            activity = self.activity(busy=busy)
            if activity is not None:
                result["activity"] = activity
            return result

    def put(self, item):
        # The same RLock protects both job admission and the drain decision.
        with self.queue.mutex:
            if self.drained:
                raise WorkAdmissionClosed("ComfyUI is shutting down. Submit again after it starts.")
            self.work_count += 1
            self.was_busy = True
            self.last_work_end = time.monotonic()
            if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], str):
                pid = item[1]
                # Duplicate client-chosen IDs are ambiguous and are never attributed.
                self.actors[pid] = (CURRENT_ACTOR.get(), int(time.time())) if pid not in self.actors else None
            return self.enqueue(item)

    def queue_updated(self):
        self.state()
        self.notify_queue_updated()


def install(server, socket_path=SOCKET_PATH):
    from aiohttp import web

    lifecycle = QueueLifecycle(server)

    @web.middleware
    async def identity_middleware(request, handler):
        from multidict import CIMultiDict
        actor = None
        if request.method == "POST" and request.path in PROMPT_PATHS:
            if STUDIO_ONLY and not from_studio(request.headers):
                return web.json_response({"error": {"type": "studio_only", "message": STUDIO_ONLY_MESSAGE,
                                                    "details": "", "extra_info": {}}, "node_errors": {}}, status=403)
            actor = extract_identity(request.headers, IDENTITY_TOKEN,
                                     os.environ.get("COMFY_IDENTITY_ENCODING", "raw"))
        token = CURRENT_ACTOR.set(actor)
        try:
            headers = CIMultiDict((key, value) for key, value in request.headers.items()
                                  if not key.lower().startswith("x-authentik-") and key.lower() != "x-identity-token")
            return await handler(request.clone(headers=headers))
        finally:
            CURRENT_ACTOR.reset(token)

    server.app.middlewares.append(identity_middleware)

    def put(item):
        try:
            return lifecycle.put(item)
        except WorkAdmissionClosed as error:
            raise web.HTTPServiceUnavailable(
                text=json.dumps({"error": {"type": "service_stopping", "message": str(error)}}),
                content_type="application/json",
            ) from error

    async def state(_request):
        return web.json_response(lifecycle.state(), dumps=lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    async def drain(request):
        try:
            payload = await request.json()
        except ValueError as error:
            raise web.HTTPBadRequest() from error
        if not isinstance(payload, dict) or payload.keys() - {"min_idle_seconds", "hold"}:
            raise web.HTTPBadRequest()
        minimum_idle = payload.get("min_idle_seconds", 0)
        hold = payload.get("hold", False)
        if (type(minimum_idle) is not int or minimum_idle < 0 or type(hold) is not bool
                or (hold and "min_idle_seconds" in payload)):
            raise web.HTTPBadRequest()
        return web.json_response(lifecycle.state(action="drain", minimum_idle=minimum_idle, hold=hold))

    async def resume(_request):
        return web.json_response(lifecycle.state(action="resume"))

    async def control_socket(_app):
        control = web.Application(client_max_size=1024)
        control.add_routes([web.get("/state", state), web.post("/drain", drain), web.post("/resume", resume)])
        runner = web.AppRunner(control, access_log=None)
        await runner.setup()
        if socket_path.is_socket():
            socket_path.unlink()
        site = web.UnixSite(runner, str(socket_path))
        await site.start()
        socket_path.chmod(0o600)
        lifecycle.state()
        try:
            yield
        finally:
            await runner.cleanup()
            socket_path.unlink(missing_ok=True)

    server.app.cleanup_ctx.append(control_socket)
    server.prompt_queue.put = put
    server.queue_updated = lifecycle.queue_updated
