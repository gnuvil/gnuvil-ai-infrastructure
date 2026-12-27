"""빚다 (bitda): one illustration in, a textured and auto-rigged 3D character out.

A GPU service of the club AI Lab: the platform starts it for one member's GPU lease, the member gateway
proxies https://bitda.ai.gnuvil.org to it with an X-Identity-Token, and the controller drains it through the
host-only lifecycle socket before stopping it (configs/gpu-policy.yaml)."""

import asyncio
import io
import json
import os
import random
import shutil
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from aiohttp import web
from identity import extract_identity, read_identity_token

from datetime import datetime

from store import KST, Store
import worker as pipeline

DATA = Path(os.environ.get("BITDA_OUTPUTS", "/data/outputs"))
STATIC = Path(__file__).resolve().parent / "static"
SOCKET = Path(os.environ.get("BITDA_LIFECYCLE_SOCKET", "/run/gnuvil-bitda/lifecycle.sock"))
TOKEN_FILE = os.environ.get("BITDA_IDENTITY_TOKEN_FILE", "/run/gnuvil-identity/token")
ENCODING = os.environ.get("BITDA_IDENTITY_ENCODING", "raw")
MAX_UPLOAD = 25 * 2**20
MAX_PIXELS = 40_000_000
MAX_ACTIVE_PER_USER = 3
MAX_JOBS_PER_USER = 60
MIN_FREE_BYTES = 8 * 2**30
ACTOR = web.RequestKey("actor", dict)
STORE = web.AppKey("store", Store)
LIFECYCLE = web.AppKey("lifecycle", object)
CONTROL = web.AppKey("control_handler", object)
JSON = {"dumps": lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":"))}


class Lifecycle:
    """The cooperative drain contract shared by every GPU service (see scripts/service_runtime.py)."""

    def __init__(self, store):
        self.store = store
        self.worker = None
        self.drained = False
        self.inflight = 0
        self.idle_since = None
        self.work_count = 0
        self.last_work_end = None
        self.was_work_busy = False

    def work_busy(self):
        if self.worker and self.worker.current:
            return True
        return not self.drained and bool(self.store.queued())

    def busy(self):
        if self.inflight or self.work_busy():
            return True
        return False

    def touch(self):
        self.idle_since = None

    def record_work(self):
        self.work_count += 1
        self.was_work_busy = True
        self.last_work_end = time.monotonic()

    def state(self, action="state", minimum_idle=0, hold=False):
        if action == "resume":
            self.drained = False
            if self.worker:
                self.worker.wake()
        elif action == "drain" and hold:
            self.drained = True
        work_busy = self.work_busy()
        busy = self.inflight > 0 or work_busy
        now = time.monotonic()
        if work_busy:
            self.work_count = max(self.work_count, 1)
            self.was_work_busy = True
            self.last_work_end = now
        elif self.was_work_busy:
            self.was_work_busy = False
            self.last_work_end = now
        if busy:
            self.idle_since = None
        elif self.idle_since is None:
            self.idle_since = now
        idle = 0 if busy else int(now - self.idle_since)
        if action == "drain" and not hold and not busy and idle >= minimum_idle:
            self.drained = True
        return {"ready": True, "busy": busy, "drained": self.drained, "idle_seconds": idle,
                "activity": self.activity(work_busy=work_busy)}

    def activity(self, *, work_busy=False):
        users = {}
        for job in self.store.active():
            owner = job["owner"]
            user = users.setdefault(owner["uid"], {"uid": owner["uid"][:80], "name": (owner["name"] or owner["uid"])[:48],
                                                   "running": 0, "queued": 0,
                                                   "oldest_submitted_at": job.get("queued_at", job["created_at"])})
            user["running" if job["status"] == "running" else "queued"] += 1
            user["oldest_submitted_at"] = min(user["oldest_submitted_at"], job.get("queued_at", job["created_at"]))
        work_idle = None
        if self.work_count > 0:
            work_idle = 0 if work_busy else (int(time.monotonic() - self.last_work_end)
                                             if self.last_work_end is not None else 0)
        return {"active_users": list(users.values())[:8], "unknown_running": 0, "unknown_queued": 0,
                "work_count": self.work_count, "work_idle_seconds": work_idle}


def summary(store, job, *, detail=False):
    job_dir = store.path(job["id"])
    files = pipeline.outputs(job_dir)
    result = {key: job.get(key) for key in ("id", "name", "status", "message", "created_at", "started_at", "finished_at", "options")}
    result["stages"] = [{key: stage.get(key) for key in ("name", "label", "status", "sec", "progress")} for stage in job["stages"]]
    result["files"] = sorted(files)
    result["views"] = ["front", *pipeline.extra_views(job)]
    result["remaining_seconds"] = pipeline.estimate(job) if job["status"] in ("queued", "running") else 0
    if job["status"] == "queued":
        queue = store.queued()
        result["queue_position"] = next(i for i, item in enumerate(queue) if item["id"] == job["id"]) + 1
    if detail:
        result["log"] = pipeline.log_tail(job_dir, job)
    return result


def make_app(store=None, *, token=None, socket_path=SOCKET):
    store = store or Store(DATA)
    lifecycle = Lifecycle(store)
    token = read_identity_token(TOKEN_FILE) if token is None else token

    @web.middleware
    async def guard(request, handler):
        if not request.path.startswith("/api/") or request.path == "/api/health":
            return await handler(request)
        actor = extract_identity(request.headers, token, ENCODING)
        if actor is None:
            raise web.HTTPForbidden(text=json.dumps({"error": "AI Lab 포털의 GPU 사용권으로 접속하세요."}), content_type="application/json")
        writing = request.method not in ("GET", "HEAD", "OPTIONS")
        if writing:
            origin = request.headers.get("Origin")
            if not origin or urlsplit(origin).netloc != request.host:
                raise web.HTTPForbidden(text=json.dumps({"error": "다른 사이트에서 보낸 요청은 받지 않습니다."}), content_type="application/json")
            lifecycle.inflight += 1
            lifecycle.touch()
        request[ACTOR] = actor
        try:
            return await handler(request)
        finally:
            if writing:
                lifecycle.inflight -= 1
                lifecycle.touch()

    def error(status, message):
        return web.json_response({"error": message}, status=status, **JSON)

    def owned(request):
        try:
            return store.owned(request.match_info["job_id"], request[ACTOR]["uid"])
        except KeyError:
            raise web.HTTPNotFound(text=json.dumps({"error": "작업을 찾을 수 없습니다."}), content_type="application/json")

    async def index(_request):
        return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    async def health(_request):
        return web.json_response({"ok": True})

    async def me(request):
        actor = request[ACTOR]
        return web.json_response({"name": actor["name"], "accepting": not lifecycle.drained,
                                  "running": lifecycle.worker.current if lifecycle.worker else None,
                                  "queued": len(store.queued()),
                                  "quality": {key: value["label"] for key, value in pipeline.QUALITY.items()}}, **JSON)

    async def list_jobs(request):
        return web.json_response({"jobs": [summary(store, job) for job in store.list(request[ACTOR]["uid"])]}, **JSON)

    async def get_job(request):
        return web.json_response(summary(store, owned(request), detail=True), **JSON)

    async def create_job(request):
        actor = request[ACTOR]
        if lifecycle.drained:
            return error(503, "GPU 사용권이 끝나 가고 있어 새 작업을 받지 않습니다.")
        mine = store.list(actor["uid"])
        if sum(job["status"] in ("queued", "running") for job in mine) >= MAX_ACTIVE_PER_USER:
            return error(429, f"진행 중인 작업은 {MAX_ACTIVE_PER_USER}개까지입니다.")
        if len(mine) >= MAX_JOBS_PER_USER:
            return error(429, f"작업은 {MAX_JOBS_PER_USER}개까지 보관됩니다. 오래된 작업을 지운 뒤 다시 올려 주세요.")
        if shutil.disk_usage(store.root).free < MIN_FREE_BYTES:
            return error(507, "서버 저장 공간이 부족합니다. 운영진에게 알려 주세요.")
        if not request.content_type.startswith("multipart/"):
            return error(400, "이미지를 올려 주세요.")
        fields, images = {}, {}
        reader = await request.multipart()
        async for part in reader:
            # "image" is the front; image_left / image_back / image_right are optional drawings of the same character
            if part.name == "image" or (part.name.startswith("image_") and part.name[6:] in pipeline.EXTRA_VIEWS):
                data = await part.read()
                if len(data) > MAX_UPLOAD:
                    return error(413, "이미지는 25 MB 이하만 받습니다.")
                if data:
                    images["front" if part.name == "image" else part.name[6:]] = data
            elif part.name in ("name", "quality", "rig", "skirt_fix"):
                fields[part.name] = (await part.text())[:80]
        if "front" not in images:
            return error(400, "정면 그림을 올려 주세요.")
        kinds = {}
        for tag, data in images.items():
            try:
                from PIL import Image
                Image.MAX_IMAGE_PIXELS = MAX_PIXELS
                with Image.open(io.BytesIO(data)) as probe:
                    kind, size = probe.format, probe.size
                    probe.verify()
            except Exception:
                return error(400, "PNG, JPEG, WebP 이미지만 받습니다.")
            # profiles cut from a turnaround sheet are tall and narrow: judge the long side
            if kind not in ("PNG", "JPEG", "WEBP") or max(size) < 384 or min(size) < 64:
                return error(400, "PNG, JPEG, WebP 이미지(긴 변 384 px 이상)만 받습니다.")
            kinds[tag] = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}[kind]
        quality = fields.get("quality", "high")
        if quality not in pipeline.QUALITY:
            return error(400, "품질 값이 올바르지 않습니다.")
        options = {"quality": quality, "rig": fields.get("rig", "true") == "true",
                   "skirt_fix": fields.get("skirt_fix", "false") == "true", "seed": random.randrange(1, 2**31)}
        if lifecycle.drained:          # re-check after the upload finished arriving
            return error(503, "GPU 사용권이 끝나 가고 있어 새 작업을 받지 않습니다.")
        now = int(time.time())
        name = " ".join(fields.get("name", "").split())[:40] or datetime.now(KST).strftime("캐릭터 %m-%d %H:%M")
        job = {"id": store.new_id(), "name": name, "owner": {"uid": actor["uid"], "name": actor["name"]},
               "status": "queued", "message": "", "created_at": now, "queued_at": now, "options": options,
               "upload": "upload." + kinds["front"], "stages": pipeline.plan(options),
               "uploads": {tag: ("upload." if tag == "front" else f"upload_{tag}.") + ext for tag, ext in kinds.items()}}
        job_dir = store.create(job)
        for tag, data in images.items():
            (job_dir / job["uploads"][tag]).write_bytes(data)
        lifecycle.record_work()
        lifecycle.worker.wake()
        return web.json_response(summary(store, job), status=201, **JSON)

    async def cancel_job(request):
        job = owned(request)
        if job["status"] not in ("queued", "running"):
            return error(409, "진행 중인 작업만 취소할 수 있습니다.")
        await lifecycle.worker.cancel(job)
        return web.json_response(summary(store, job), **JSON)

    async def resume_job(request):
        job = owned(request)
        if job["status"] not in ("failed", "canceled", "interrupted"):
            return error(409, "멈춘 작업만 이어서 할 수 있습니다.")
        if lifecycle.drained:
            return error(503, "GPU 사용권이 끝나 가고 있어 새 작업을 받지 않습니다.")
        active = sum(item["status"] in ("queued", "running") for item in store.list(request[ACTOR]["uid"]))
        if active >= MAX_ACTIVE_PER_USER:
            return error(429, f"진행 중인 작업은 {MAX_ACTIVE_PER_USER}개까지입니다.")
        for stage in job["stages"]:
            if stage["status"] in ("failed", "running"):
                stage["status"] = "pending"
        job.update(status="queued", message="", queued_at=int(time.time()), finished_at=None)
        store.save(job)
        lifecycle.record_work()
        lifecycle.worker.wake()
        return web.json_response(summary(store, job), **JSON)

    async def delete_job(request):
        job = owned(request)
        if job["status"] in ("queued", "running"):
            return error(409, "진행 중인 작업은 먼저 취소하세요.")
        store.delete(job["id"])
        return web.json_response({"deleted": job["id"]})

    async def download(request):
        job = owned(request)
        name = request.match_info["name"]
        path = pipeline.outputs(store.path(job["id"])).get(name)
        if path is None:
            raise web.HTTPNotFound()
        headers = {"Cache-Control": "private, max-age=60"}
        if request.query.get("download"):
            filename = f"bitda-{job['name']}-{name}"
            headers["Content-Disposition"] = f"attachment; filename=\"bitda-{job['id']}-{name}\"; filename*=UTF-8''{quote(filename)}"
        return web.FileResponse(path, headers=headers)

    app = web.Application(middlewares=[guard], client_max_size=MAX_UPLOAD + 2**20)
    app.add_routes([
        web.get("/", index),
        web.get("/api/health", health),
        web.get("/api/me", me),
        web.get("/api/jobs", list_jobs),
        web.post("/api/jobs", create_job),
        web.get("/api/jobs/{job_id}", get_job),
        web.post("/api/jobs/{job_id}/cancel", cancel_job),
        web.post("/api/jobs/{job_id}/resume", resume_job),
        web.delete("/api/jobs/{job_id}", delete_job),
        web.get("/api/jobs/{job_id}/files/{name}", download),
        web.static("/static", STATIC),
    ])
    app[STORE], app[LIFECYCLE] = store, lifecycle

    async def control_handler(request):
        minimum, hold = 0, False
        if request.path == "/drain":
            try:
                body = await request.json()
                if not isinstance(body, dict) or body.keys() - {"min_idle_seconds", "hold"}:
                    raise ValueError()
                minimum, hold = body.get("min_idle_seconds", 0), body.get("hold", False)
                if (type(minimum) is not int or minimum < 0 or type(hold) is not bool
                        or (hold and "min_idle_seconds" in body)):
                    raise ValueError()
            except (ValueError, TypeError):
                raise web.HTTPBadRequest()
        return web.json_response(lifecycle.state(request.path.lstrip("/"), minimum, hold=hold), **JSON)

    app[CONTROL] = control_handler

    async def lifecycle_ctx(app):
        store.pause_unfinished("서비스가 다시 시작돼 일시정지했습니다. 이어하기로 계속합니다.")
        lifecycle.worker = pipeline.Worker(store, lambda: lifecycle.drained)
        lifecycle.worker.start()
        runner = None
        if socket_path is not None:
            control = web.Application(client_max_size=1024)
            control.add_routes([web.get("/state", control_handler), web.post("/drain", control_handler),
                                web.post("/resume", control_handler)])
            runner = web.AppRunner(control, access_log=None)
            await runner.setup()
            if socket_path.exists():
                if not socket_path.is_socket():
                    raise RuntimeError("Refusing to replace a non-socket lifecycle path")
                socket_path.unlink()
            await web.UnixSite(runner, str(socket_path)).start()
            socket_path.chmod(0o600)
        lifecycle.state()
        try:
            yield
        finally:
            await lifecycle.worker.shutdown()
            if runner is not None:
                await runner.cleanup()
                socket_path.unlink(missing_ok=True)

    app.cleanup_ctx.append(lifecycle_ctx)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host="0.0.0.0", port=int(os.environ.get("BITDA_PORT", "8000")), access_log=None,
                shutdown_timeout=20)
