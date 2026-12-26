"""Expose only inference routes and keep lifecycle commands on the controller socket."""
import asyncio
import json
import os
from pathlib import Path
import signal
import sys
import time

from aiohttp import ClientError, ClientSession, ClientTimeout, web

BACKEND = "http://127.0.0.1:8080"
SOCKET = Path("/run/gnuvil-strata/lifecycle.sock")
CONFIG = Path("/data/strata-qwen4.json")


class Gateway:
    def __init__(self, session, key):
        self.session = session
        self.auth = {"Authorization": "Bearer " + key}
        self.active = 0
        self.work_count = 0
        self.last_work_end = None
        self.was_slot_busy = False
        self.drained = False
        self.lock = asyncio.Lock()

    def _record_slot_activity(self, ready, slot_busy):
        now = time.monotonic()
        if ready and slot_busy:
            if not self.was_slot_busy and not self.active:
                self.work_count += 1
            self.was_slot_busy = True
            self.last_work_end = now
        elif self.was_slot_busy:
            self.was_slot_busy = False
            if not self.active:
                self.last_work_end = now

    def _activity(self, busy):
        work_idle = None
        if self.work_count > 0:
            work_idle = 0 if busy else (int(time.monotonic() - self.last_work_end)
                                        if self.last_work_end is not None else 0)
        return {"active_users": [], "work_count": self.work_count, "work_idle_seconds": work_idle}

    async def status(self):
        try:
            async with self.session.get(BACKEND + "/health", timeout=1) as response:
                health = await response.json(content_type=None)
                if response.status != 200 or not health.get("loaded") or not health.get("api_key"):
                    return False, True
            async with self.session.get(BACKEND + "/slots", headers=self.auth, timeout=1) as response:
                slots = await response.json(content_type=None)
                if response.status != 200 or not isinstance(slots, list) or not slots:
                    return False, True
                slot_busy = any(slot.get("is_processing") is not False for slot in slots)
                self._record_slot_activity(True, slot_busy)
                return True, slot_busy
        except (ClientError, TimeoutError, ValueError, AttributeError):
            return False, True

    async def health(self, request):
        ready, busy = await self.status()
        return web.json_response({"loaded": ready, "busy": busy or bool(self.active)},
                                 status=200 if ready else 503)

    async def control(self, request):
        async with self.lock:
            hold = False
            if request.path == "/resume":
                self.drained = False
            if request.path == "/drain":
                body = await request.json()
                if not isinstance(body, dict) or set(body) - {"hold"} or type(body.get("hold", False)) is not bool:
                    raise web.HTTPBadRequest()
                hold = body.get("hold", False)
            ready, slot_busy = await self.status()
            busy = slot_busy or bool(self.active)
            if request.path == "/drain" and (hold or (ready and not busy)):
                self.drained = True
            return web.json_response({"ready": ready, "busy": busy, "drained": self.drained,
                                      "activity": self._activity(busy)})

    async def relay(self, request):
        counted = request.method == "POST"
        async with self.lock:
            if self.drained:
                raise web.HTTPServiceUnavailable()
            if counted:
                self.active += 1
                self.work_count += 1
                self.last_work_end = None
        try:
            headers = {k: v for k, v in request.headers.items() if k.lower() in {
                "content-type", "authorization", "x-api-key", "anthropic-version", "anthropic-beta", "accept"}}
            # Only inline image data may reach the engine via a shared gateway.
            # A foreign Origin invokes upstream's local-path guard.
            headers["Origin"] = "https://portal.invalid"
            body = await request.read()
            async with self.session.request(request.method, BACKEND + request.path,
                                            data=body, headers=headers, allow_redirects=False) as result:
                response = web.StreamResponse(status=result.status, headers={
                    "Content-Type": result.headers.get("Content-Type", "application/json"),
                    "Cache-Control": "no-store", "X-Accel-Buffering": "no"})
                await response.prepare(request)
                async for chunk in result.content.iter_any():
                    await response.write(chunk)
                await response.write_eof()
                return response
        finally:
            if counted:
                self.active -= 1
                if self.active == 0:
                    self.last_work_end = time.monotonic()


async def main():
    policy = json.loads(Path("availability.json").read_text())
    if policy.get("enabled") is not True:
        raise SystemExit(policy["reason"])
    key = Path("/run/secrets/strata").read_text().strip()
    if not key or not CONFIG.is_file():
        raise SystemExit("Prepare Strata and provision a private API key first")
    available = int(Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0])
    limit = Path("/sys/fs/cgroup/memory.max")
    if limit.is_file() and (cap := limit.read_text().strip()) != "max":
        used = int(limit.with_name("memory.current").read_text())
        available = min(available, (int(cap) - used) // 1024)
    if available < policy["min_available_gib"] * 1024**2:
        raise SystemExit("Insufficient available memory for the Strata preset")
    stopped = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stopped.set)
    async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=5)) as session:
        gateway = Gateway(session, key)
        public = web.Application(client_max_size=32 * 1024**2)
        public.router.add_get("/health", gateway.health)
        public.router.add_get("/v1/models", gateway.relay)
        for path in ("/v1/chat/completions", "/v1/messages", "/v1/responses", "/v1/messages/count_tokens"):
            public.router.add_post(path, gateway.relay)
        control = web.Application()
        control.router.add_get("/state", gateway.control)
        for path in ("/drain", "/resume"):
            control.router.add_post(path, gateway.control)
        api = web.AppRunner(public, access_log=None)
        admin = web.AppRunner(control, access_log=None)
        await api.setup()
        await admin.setup()
        SOCKET.unlink(missing_ok=True)
        await web.UnixSite(admin, str(SOCKET)).start()
        SOCKET.chmod(0o600)
        await web.TCPSite(api, "0.0.0.0", 8092).start()
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "serve/server.py", "--engine", "strata", "--offline", "--config", str(CONFIG),
            "--host", "127.0.0.1", "--port", "8080", env={**os.environ, "STRATA_API_KEY": key})
        await asyncio.wait([asyncio.create_task(proc.wait()), asyncio.create_task(stopped.wait())],
                           return_when=asyncio.FIRST_COMPLETED)
        gateway.drained = True
        await api.cleanup()
        await admin.cleanup()
        if proc.returncode is None:
            proc.terminate()
        code = await proc.wait()
        if not stopped.is_set():
            raise SystemExit(code or 1)


if __name__ == "__main__":
    asyncio.run(main())
