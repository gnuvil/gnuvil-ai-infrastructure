"""Expose only inference routes and keep lifecycle commands on the controller socket."""
import asyncio
from hmac import compare_digest
import ipaddress
import json
import logging
import os
from pathlib import Path
import signal
import sys
import time

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from serve.server_parts.base import CTX_SLACK

try:
    # Mounted from services/llamacpp so llama.cpp, PolyStrata and Strata write the same record format.
    import chatlog
except ImportError:
    chatlog = None

BACKEND = "http://127.0.0.1:8080"
SOCKET = Path("/run/gnuvil-strata/lifecycle.sock")
DATA = Path("/data")
MODEL_CONFIGS = DATA / "model-configs"
READY_TIMEOUT = 540
LOG = logging.getLogger(__name__)
# Docker's local proxy hands loopback connections (the portal, anything on the VM) to the
# container from the bridge gateway. LAN clients on the published port keep their own address.
LOCAL_NETS = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("172.16.0.0/12"),
              ipaddress.ip_network("::1/128"))


def open_chat_log():
    if not os.environ.get("LLM_CHAT_LOG_DIR"):
        return None
    if chatlog is None:
        print("chat log: chatlog.py is not mounted; conversations will NOT be saved", file=sys.stderr, flush=True)
        return None
    return chatlog.ChatLog.from_env()


def client_route(remote):
    try:
        address = ipaddress.ip_address(remote or "")
    except ValueError:
        return "portal", None
    if getattr(address, "ipv4_mapped", None):
        address = address.ipv4_mapped
    if any(address in net for net in LOCAL_NETS if net.version == address.version):
        return "portal", None
    return "lan", str(address)


class Gateway:
    def __init__(self, session, key, models, chat_log=None):
        self.session = session
        self.chat_log = chat_log
        self.key = key.encode()
        self.auth = {"Authorization": "Bearer " + key}
        self.models = models
        self.model = next(iter(models))
        self.process = None
        self.switching = None
        self.stopping = False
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

    def authorize(self, request):
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            token = request.headers.get("x-api-key", "")
        if not compare_digest(token.encode(), self.key):
            raise web.HTTPUnauthorized()

    async def models_response(self, request):
        self.authorize(request)
        return web.json_response({"object": "list", "data": [
            {"object": "model", "owned_by": "strata", "id": name, "context_length": ctx,
             "max_model_len": ctx, "limit": {"context": ctx, "output": ctx - CTX_SLACK},
             "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]}}
            for name, (_, ctx) in self.models.items()
        ]})

    async def launch(self, model):
        config, _ = self.models[model]
        env = {**os.environ, "STRATA_API_KEY": self.key.decode(),
               "STRATA_Q4LP_DIR": str(DATA / "q4lp" / config.stem)}
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "serve/server.py", "--engine", "strata", "--offline",
            "--config", str(config), "--host", "127.0.0.1", "--port", "8080", env=env)
        self.model = model

    async def stop_engine(self, timeout=None):
        if self.process is not None and self.process.returncode is None:
            try:
                self.process.terminate()
            except ProcessLookupError:
                pass
            await asyncio.wait_for(self.process.wait(), timeout)

    async def wait_ready(self):
        deadline = asyncio.get_running_loop().time() + READY_TIMEOUT
        while not self.stopping and self.process.returncode is None:
            ready, _ = await self.status()
            if ready:
                return True
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(1)
        return False

    async def switch_to(self, model):
        previous = self.model
        try:
            await self.stop_engine(90)
            if self.stopping:
                return False
            try:
                await self.launch(model)
                if await self.wait_ready():
                    return True
            except OSError:
                LOG.exception("Could not launch Strata model %s", model)
            if not self.stopping:
                await self.stop_engine(90)
                if not self.stopping:
                    await self.launch(previous)
            return False
        except (OSError, TimeoutError):
            LOG.exception("Could not switch Strata to model %s", model)
            return False
        finally:
            self.switching = None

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
        return web.json_response({"loaded": ready, "busy": busy or bool(self.active or self.switching)},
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
            busy = slot_busy or bool(self.active or self.switching)
            if request.path == "/drain" and (hold or (ready and not busy)):
                self.drained = True
            return web.json_response({"ready": ready, "busy": busy, "drained": self.drained,
                                      "activity": self._activity(busy)})

    async def relay(self, request):
        self.authorize(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        body = await request.read()
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError) as error:
            raise web.HTTPBadRequest() from error
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest()
        requested = payload.get("model")
        if requested is not None and (not isinstance(requested, str) or requested not in self.models):
            raise web.HTTPNotFound(text="Unknown Strata model")
        switch = None
        async with self.lock:
            if self.drained or self.stopping:
                raise web.HTTPServiceUnavailable()
            if self.switching:
                raise web.HTTPConflict(text="Strata is loading another model")
            if requested is not None and requested != self.model:
                _, busy = await self.status()
                if self.active or busy:
                    raise web.HTTPConflict(text="Wait for the current Strata request to finish")
                switch = self.switching = asyncio.create_task(self.switch_to(requested))
            self.active += 1
            self.work_count += 1
            self.last_work_end = None
        exchange = None
        try:
            if switch and not await asyncio.shield(switch):
                raise web.HTTPServiceUnavailable(text="Strata could not load the requested model")
            if self.chat_log is not None and request.path in chatlog.PATHS:
                exchange = self.start_exchange(request, body)
            headers = {k: v for k, v in request.headers.items() if k.lower() in {
                "content-type", "authorization", "x-api-key", "anthropic-version", "anthropic-beta", "accept"}}
            # Only inline image data may reach the engine via a shared gateway.
            # A foreign Origin invokes upstream's local-path guard.
            headers["Origin"] = "https://portal.invalid"
            async with self.session.request(request.method, BACKEND + request.path,
                                            data=body, headers=headers, allow_redirects=False) as result:
                response_headers = {
                    "Content-Type": result.headers.get("Content-Type", "application/json"),
                    "Cache-Control": "no-store", "X-Accel-Buffering": "no"}
                if language_policy := result.headers.get("X-Strata-Lang-Policy"):
                    response_headers["X-Strata-Lang-Policy"] = language_policy
                if exchange is not None:
                    exchange.status = result.status
                    exchange.content_type = result.headers.get("Content-Type", "")
                    response_headers[chatlog.HEADER] = "on"
                response = web.StreamResponse(status=result.status, headers=response_headers)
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
                self.active -= 1
                if not self.active:
                    self.last_work_end = time.monotonic()

    def start_exchange(self, request, body):
        # Only key holders get this far: the portal relays the lease holder's chat, LAN clients bring the API key.
        via, ip = client_route(request.remote)
        exchange = chatlog.Exchange(request, None, ip=ip,
                                    extra={"service": "strata", "via": via, "served_model": self.model})
        exchange.feed_request(body)
        return exchange


def model_catalog():
    preset = json.loads(Path("preset.json").read_text())
    catalog = {}
    for key, model in preset["models"].items():
        path = MODEL_CONFIGS / f"{key}.json"
        cfg = json.loads(path.read_text())
        args = cfg["args"]
        if cfg["model_name"] != model["id"] or "--native-head-gguf" in args or not cfg.get("vision"):
            raise ValueError(f"Unexpected Strata config: {path}")
        if not (DATA / "q4lp" / key / "runtime.json").is_file():
            raise ValueError(f"Missing Korean policy table for {key}")
        catalog[model["id"]] = (path, int(args[args.index("--max-context") + 1]))
    return catalog


async def main():
    policy = json.loads(Path("availability.json").read_text())
    if policy.get("enabled") is not True:
        raise SystemExit(policy["reason"])
    key = Path("/run/secrets/strata").read_text().strip()
    if not key:
        raise SystemExit("Provision a private Strata API key first")
    models = model_catalog()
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
    chat_log = open_chat_log()
    cleanup = asyncio.create_task(chat_log.purge_forever()) if chat_log else None
    async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=5)) as session:
        gateway = Gateway(session, key, models, chat_log)
        public = web.Application(client_max_size=32 * 1024**2)
        public.router.add_get("/health", gateway.health)
        public.router.add_get("/v1/models", gateway.models_response)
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
        try:
            await gateway.launch(gateway.model)
            while not stopped.is_set():
                if not gateway.switching and gateway.process.returncode is not None:
                    raise SystemExit(gateway.process.returncode or 1)
                try:
                    await asyncio.wait_for(stopped.wait(), 1)
                except TimeoutError:
                    pass
        finally:
            gateway.stopping = gateway.drained = True
            if gateway.switching:
                await gateway.switching
            await api.cleanup()
            await admin.cleanup()
            if cleanup:
                cleanup.cancel()
            await gateway.stop_engine()


if __name__ == "__main__":
    asyncio.run(main())
