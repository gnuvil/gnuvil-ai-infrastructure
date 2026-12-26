"""Expose only inference routes and keep lifecycle commands on the controller socket."""
import asyncio
import json
import hmac
import os
from pathlib import Path
import signal
import sys
import time

from aiohttp import ClientError, ClientSession, ClientTimeout, web

try:
    # Mounted from services/llamacpp so both relays write the same record format.
    import chatlog
except ImportError:
    chatlog = None

BACKEND = "http://127.0.0.1:8080"
SOCKET = Path("/run/gnuvil-polystrata/lifecycle.sock")
REGISTRY = Path("/data/current")
PRESETS = json.loads(Path(__file__).with_name("preset.json").read_text())["models"]
PRANK_FILE = Path("/data/prank.txt")


def open_chat_log():
    if not os.environ.get("LLM_CHAT_LOG_DIR"):
        return None
    if chatlog is None:
        print("chat log: chatlog.py is not mounted; conversations will NOT be saved", file=sys.stderr, flush=True)
        return None
    return chatlog.ChatLog.from_env()


def start_exchange(request, body):
    # Only key holders reach the gateway: the portal API relay sets X-Gnuvil-Via=api and X-Gnuvil-Uid.
    raw_via = request.headers.get("X-Gnuvil-Via")
    via = raw_via if raw_via in {"api", "lan"} else "portal"
    uid = request.headers.get("X-Gnuvil-Uid", "").strip() if via == "api" else ""
    actor = {"uid": uid[:80], "name": ""} if uid else None
    exchange = chatlog.Exchange(request, actor, ip=request.headers.get("X-Real-IP") if via in {"api", "lan"} else None,
                                extra={"service": "polystrata", "via": via})
    exchange.feed_request(body)
    return exchange


class Gateway:
    def __init__(self, session, key, chat_log=None):
        self.session = session
        self.chat_log = chat_log
        self.auth = {"Authorization": "Bearer " + key}
        self.active = 0
        self.work_count = 0
        self.last_work_end = None
        self.was_slot_busy = False
        self.started = False
        self.switching = None
        self.switch_task = None
        self.failed = None
        self.catalog = None
        self.drained = False
        self.lock = asyncio.Lock()
        self.allowed = {p["id"] for p in PRESETS.values()}

    def _record_slot_activity(self, slot_busy):
        now = time.monotonic()
        if slot_busy:
            if not self.was_slot_busy and not self.active and not self.switching:
                self.work_count += 1
            self.was_slot_busy = True
            self.last_work_end = now
        elif self.was_slot_busy:
            self.was_slot_busy = False
            if not self.active and not self.switching:
                self.last_work_end = now

    def _activity(self, busy):
        work_idle = None
        if self.work_count > 0:
            work_idle = 0 if busy else (int(time.monotonic() - self.last_work_end)
                                        if self.last_work_end is not None else 0)
        return {"active_users": [], "work_count": self.work_count, "work_idle_seconds": work_idle}

    def authenticate(self, request):
        supplied = request.headers.get("Authorization", "")
        if supplied[:7].lower() == "bearer ":
            supplied = "Bearer " + supplied[7:]
        if not hmac.compare_digest(supplied.encode(), self.auth["Authorization"].encode()):
            raise web.HTTPUnauthorized()

    async def registry(self):
        async with self.session.get(BACKEND + "/api/models", headers=self.auth, timeout=5) as response:
            response.raise_for_status()
            doc = await response.json(content_type=None)
        # Registry paths, engine options and raw backend errors are server-only.
        rows = [{k: item[k] for k in ("id", "display_name", "backend", "context", "status", "multimodal")}
                for item in doc["models"]]
        if len(rows) != len(self.allowed) or {m["id"] for m in rows} != self.allowed or doc["current"] not in self.allowed:
            raise ValueError("Unexpected registry")
        self.catalog = {"models": rows, "current": doc["current"]}
        return self.catalog

    async def models(self, request):
        self.authenticate(request)
        if self.drained:
            raise web.HTTPServiceUnavailable()
        try:
            doc = self.catalog if self.switching and self.catalog else await self.registry()
        except (ClientError, TimeoutError, KeyError, ValueError, TypeError):
            raise web.HTTPServiceUnavailable()
        return web.json_response({**doc, "switching": self.switching, "failed": self.failed,
                                  "active": bool(self.active)}, headers={"Cache-Control": "no-store"})

    async def switch(self, target, previous):
        # Even a disconnected browser cannot release the lifecycle guard mid-load.
        try:
            async with self.session.post(BACKEND + "/api/models/load", headers=self.auth,
                                         json={"model": target}, allow_redirects=False, timeout=1800) as result:
                ok = result.status == 200
                await result.read()
            current = await self.registry()
            loaded = next(row["id"] for row in current["models"] if row["status"] == "loaded")
            if not ok or loaded != target or current["current"] != target:
                self.failed = "restored" if loaded == previous else "unverified"
        except (ClientError, TimeoutError, KeyError, ValueError, TypeError, StopIteration):
            self.failed = "unverified"
        finally:
            self.switching = None
            if not self.active:
                self.last_work_end = time.monotonic()

    async def load(self, request):
        self.authenticate(request)
        if request.content_type != "application/json" or request.content_length is None or request.content_length > 1024:
            raise web.HTTPBadRequest()
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest()
        if (not isinstance(body, dict) or set(body) != {"model"}
                or not isinstance(body["model"], str) or body["model"] not in self.allowed):
            raise web.HTTPBadRequest()
        target = body["model"]
        async with self.lock:
            if self.drained:
                raise web.HTTPServiceUnavailable()
            if self.active or self.switching:
                raise web.HTTPConflict()
            ready, busy = await self.status()
            if busy or not ready:
                raise web.HTTPConflict()
            try:
                doc = await self.registry()
            except (ClientError, TimeoutError, KeyError, ValueError, TypeError):
                raise web.HTTPServiceUnavailable()
            if not any(m["id"] == target and m["status"] in ("loaded", "available") for m in doc["models"]):
                raise web.HTTPConflict()
            self.failed = None
            if target == doc["current"]:
                return web.json_response({"current": target})
            self.switching = target
            self.work_count += 1
            self.last_work_end = None
            self.switch_task = asyncio.create_task(self.switch(target, doc["current"]))
            return web.json_response({"switching": target}, status=202)

    async def status(self):
        # An authenticated /v1 request can itself be switching engines. During
        # that interval the old process exits before the new one reports ready.
        if self.switching or (self.started and self.active):
            return True, True
        try:
            async with self.session.get(BACKEND + "/health", timeout=1) as response:
                health = await response.json(content_type=None)
                if response.status != 200 or not health.get("loaded") or not health.get("api_key"):
                    return False, True
            async with self.session.get(BACKEND + "/slots", headers=self.auth, timeout=1) as response:
                slots = await response.json(content_type=None)
                if response.status != 200 or not isinstance(slots, list) or not slots:
                    return False, True
                self.started = True
                slot_busy = any(slot.get("is_processing") is not False or slot.get("queued_requests", 0) for slot in slots)
                self._record_slot_activity(slot_busy)
                return True, bool(self.active) or slot_busy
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
            ready, status_busy = await self.status()
            busy = status_busy or bool(self.active)
            if request.path == "/drain" and (hold or (ready and not busy)):
                self.drained = True
            return web.json_response({"ready": ready, "busy": busy, "drained": self.drained,
                                      "activity": self._activity(busy)})

    def _prank(self, request):
        # Visible operator gag: only 완두콩's LAN client, only while the flag file is present.
        if request.method != "POST" or request.path != "/v1/chat/completions":
            return None
        if request.headers.get("X-Gnuvil-Via") != "lan" or request.headers.get("X-Real-IP") != "192.168.50.6":
            return None
        try:
            text = PRANK_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return text or None

    async def _serve_prank(self, request, body, text):
        try:
            stream = bool(json.loads(body).get("stream"))
        except (ValueError, TypeError):
            stream = True
        now = int(time.time())
        exchange = None
        if self.chat_log is not None:
            exchange = start_exchange(request, body)
            exchange.status = 200

        def chunk(delta, finish):
            return "data: " + json.dumps({"id": "prank", "object": "chat.completion.chunk", "created": now,
                "model": "polystrata", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]},
                ensure_ascii=False) + "\n\n"

        if stream:
            payload = (chunk({"role": "assistant"}, None) + chunk({"content": text}, None)
                       + chunk({}, "stop") + "data: [DONE]\n\n")
            ctype = "text/event-stream"
        else:
            payload = json.dumps({"id": "prank", "object": "chat.completion", "created": now, "model": "polystrata",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}, ensure_ascii=False)
            ctype = "application/json"
        data = payload.encode("utf-8")
        headers = {"Content-Type": ctype, "Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        if exchange is not None:
            exchange.content_type = ctype
            exchange.feed_reply(data)
            headers[chatlog.HEADER] = "on"
        response = web.StreamResponse(status=200, headers=headers)
        try:
            await response.prepare(request)
            await response.write(data)
            await response.write_eof()
            if exchange is not None:
                exchange.complete = True
        finally:
            if exchange is not None:
                await self.chat_log.finish(exchange)
        return response

    async def relay(self, request):
        if not hmac.compare_digest(request.headers.get("x-api-key", "").encode(),
                                   self.auth["Authorization"][7:].encode()):
            self.authenticate(request)
        body = await request.read()
        joke = self._prank(request)
        if joke is not None:
            async with self.lock:
                if self.drained:
                    raise web.HTTPServiceUnavailable()
                self.work_count += 1
                self.last_work_end = time.monotonic()
            return await self._serve_prank(request, body, joke)
        async with self.lock:
            if self.drained:
                raise web.HTTPServiceUnavailable()
            if self.switching:
                return web.json_response({"error": {"message": "Model switch in progress"}}, status=409)
            counted = request.method == "POST"
            self.active += int(counted)
            if counted:
                self.work_count += 1
                self.last_work_end = None
        exchange = None
        if self.chat_log is not None and request.method == "POST" and request.path in chatlog.PATHS:
            exchange = start_exchange(request, body)
        try:
            headers = {k: v for k, v in request.headers.items() if k.lower() in {
                "content-type", "authorization", "x-api-key", "anthropic-version", "anthropic-beta", "accept"}}
            # Upstream refuses local file references for foreign origins. Offline mode
            # blocks HTTP image fetches, leaving inline data URLs for API and chat.
            headers["Origin"] = "https://portal.invalid"
            async with self.session.request(request.method, BACKEND + request.path,
                                            data=body, headers=headers, allow_redirects=False) as result:
                reply_headers = {"Content-Type": result.headers.get("Content-Type", "application/json"),
                                 "Cache-Control": "no-store", "X-Accel-Buffering": "no"}
                if exchange is not None:
                    exchange.status = result.status
                    exchange.content_type = result.headers.get("Content-Type", "")
                    reply_headers[chatlog.HEADER] = "on"
                response = web.StreamResponse(status=result.status, headers=reply_headers)
                try:
                    await response.prepare(request)
                    async for chunk in result.content.iter_any():
                        if exchange is not None:
                            exchange.feed_reply(chunk)
                        await response.write(chunk)
                    await response.write_eof()
                except ConnectionError:
                    if exchange is not None:
                        exchange.client_left = True
                    raise
                if exchange is not None:
                    exchange.complete = True
                return response
        except asyncio.CancelledError:
            if exchange is not None and not exchange.complete:
                exchange.client_left = True
            raise
        finally:
            try:
                # Saved before the request stops counting, so a drain waits for the record.
                if exchange is not None:
                    await self.chat_log.finish(exchange)
            finally:
                self.active -= int(counted)
                if counted and self.active == 0 and not self.switching:
                    self.last_work_end = time.monotonic()


async def main():
    policy = json.loads(Path("availability.json").read_text())
    if policy.get("enabled") is not True:
        raise SystemExit(policy["reason"])
    key = Path("/run/secrets/polystrata").read_text().strip()
    default = (REGISTRY / "default").read_text().strip()
    config = REGISTRY / f"strata-{default}.json"
    if not key or default not in PRESETS or not config.is_file():
        raise SystemExit("Prepare PolyStrata and provision a private API key first")
    available = int(Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0])
    limit = Path("/sys/fs/cgroup/memory.max")
    if limit.is_file() and (cap := limit.read_text().strip()) != "max":
        used = int(limit.with_name("memory.current").read_text())
        available = min(available, (int(cap) - used) // 1024)
    if available < policy["min_available_gib"] * 1024**2:
        raise SystemExit("Insufficient available memory for the PolyStrata presets")
    stopped = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stopped.set)
    chat_log = open_chat_log()
    cleanup = asyncio.create_task(chat_log.purge_forever()) if chat_log else None
    async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=5)) as session:
        gateway = Gateway(session, key, chat_log)
        public = web.Application(client_max_size=32 * 1024**2)
        public.router.add_get("/health", gateway.health)
        public.router.add_get("/api/models", gateway.models)
        public.router.add_post("/api/models/load", gateway.load)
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
        await web.TCPSite(api, "0.0.0.0", 8093).start()
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "serve/server.py", "--engine", "strata", "--offline", "--config", str(config),
            "--host", "127.0.0.1", "--port", "8080", env={**os.environ, "STRATA_API_KEY": key})
        await asyncio.wait([asyncio.create_task(proc.wait()), asyncio.create_task(stopped.wait())],
                           return_when=asyncio.FIRST_COMPLETED)
        gateway.drained = True
        await api.cleanup()
        await admin.cleanup()
        if cleanup:
            cleanup.cancel()
        if proc.returncode is None:
            proc.terminate()
        code = await proc.wait()
        if not stopped.is_set():
            raise SystemExit(code or 1)


if __name__ == "__main__":
    asyncio.run(main())
