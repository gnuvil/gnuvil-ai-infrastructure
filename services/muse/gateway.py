"""Lease-managed text inference. Only the portal can call the public inference routes."""
import asyncio
import secrets
import signal
import time
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, web

BACKEND = "http://127.0.0.1:8080"
SOCKET = Path("/run/gnuvil-muse/lifecycle.sock")
MODEL = "muse-glimmer"
CONTEXT = 262144


def split_zcode_context(payload):
    """Keep ZCode's project-specific system instructions after the common tool definitions."""
    messages = payload["messages"]
    first = messages[0]
    content = first.get("content")
    if (not payload.get("tools") or first.get("role") != "system"
            or set(first) != {"role", "content"} or not isinstance(content, str)):
        return
    marker = "\n\n# Session-specific guidance\n"
    at = content.find(marker)
    if at > 0 and "/.zcode/cli/memories/projects/" in content[at:]:
        messages[:1] = [dict(first, content=content[:at]), dict(first, content=content[at:])]


class Gateway:
    def __init__(self, client, key):
        self.client = client
        self.key = key.encode()
        self.internal_key = secrets.token_hex(32)
        self.headers = {"Authorization": "Bearer " + self.internal_key}
        self.drained = False
        self.active = 0
        self.work_count = 0
        self.last_end = time.monotonic()

    async def status(self):
        try:
            async with self.client.get(BACKEND + "/health", timeout=1) as response:
                health = await response.json(content_type=None)
                if (response.status != 200 or not health.get("loaded") or not health.get("api_key")
                        or health.get("max_context") != CONTEXT):
                    return False, True
            async with self.client.get(BACKEND + "/slots", headers=self.headers, timeout=1) as response:
                slots = await response.json(content_type=None)
                if response.status != 200 or not isinstance(slots, list) or not slots:
                    return False, True
                busy = any(slot.get("is_processing") is not False for slot in slots)
                if busy:
                    self.last_end = time.monotonic()
                return True, busy or self.active > 0
        except (ClientError, TimeoutError, ValueError, AttributeError):
            return False, True

    async def health(self, request):
        ready, busy = await self.status()
        return web.json_response({"loaded": ready, "busy": busy}, status=200 if ready else 503)

    async def control(self, request):
        options = await request.json() if request.path == "/drain" else {}
        if not isinstance(options, dict) or type(options.get("hold", False)) is not bool:
            raise web.HTTPBadRequest()
        minimum = options.get("min_idle_seconds", 0)
        if type(minimum) is not int or minimum < 0:
            raise web.HTTPBadRequest()
        ready, busy = await self.status()
        idle = 0 if busy else int(time.monotonic() - self.last_end)
        # No await between the admission decision and closing the gate.
        if request.path == "/resume":
            self.drained = False
        elif request.path == "/drain" and (options.get("hold") or (ready and not busy and idle >= minimum)):
            self.drained = True
        activity = {"active_users": [], "work_count": self.work_count,
                    "work_idle_seconds": idle if self.work_count else None}
        return web.json_response({"ready": ready, "busy": busy, "drained": self.drained,
                                  "idle_seconds": idle, "activity": activity})

    async def relay(self, request):
        token = request.headers.get("Authorization", "")
        if not secrets.compare_digest(token.encode(), b"Bearer " + self.key):
            raise web.HTTPUnauthorized()
        if request.method == "GET":
            return web.json_response({"object": "list", "data": [
                {"object": "model", "id": MODEL, "owned_by": "gnuvil", "context_length": CONTEXT}
            ]})
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            payload = await request.json()
        except (ValueError, RecursionError) as error:
            raise web.HTTPBadRequest() from error
        if not isinstance(payload, dict) or payload.get("model") != MODEL:
            raise web.HTTPBadRequest(text="Expected model muse-glimmer")
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            raise web.HTTPBadRequest(text="Expected messages")
        for message in messages:
            if not isinstance(message, dict):
                raise web.HTTPBadRequest()
            content = message.get("content")
            if isinstance(content, list):
                if any(not isinstance(part, dict) or part.get("type") != "text"
                       or not isinstance(part.get("text"), str) for part in content):
                    raise web.HTTPBadRequest(text="Only text content is supported")
            elif content is not None and not isinstance(content, str):
                raise web.HTTPBadRequest()
        split_zcode_context(payload)
        if self.drained:
            raise web.HTTPServiceUnavailable()
        self.active += 1
        self.work_count += 1
        try:
            async with self.client.post(BACKEND + "/v1/chat/completions", headers=self.headers,
                                        json=payload, allow_redirects=False) as upstream:
                result = web.StreamResponse(status=upstream.status, headers={
                    "Content-Type": upstream.headers.get("Content-Type", "application/json"),
                    "Cache-Control": "no-store", "X-Accel-Buffering": "no"})
                await result.prepare(request)
                async for chunk in upstream.content.iter_any():
                    await result.write(chunk)
                await result.write_eof()
                return result
        except (ClientError, TimeoutError) as error:
            raise web.HTTPBadGateway() from error
        finally:
            self.active -= 1
            self.last_end = time.monotonic()


async def main():
    key = Path("/run/secrets/muse").read_text().strip()
    if len(key) < 32:
        raise SystemExit("Provision the Muse gateway key")
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=5)) as client:
        gateway = Gateway(client, key)
        public = web.Application(client_max_size=32 * 1024**2)
        public.router.add_get("/health", gateway.health)
        public.router.add_get("/v1/models", gateway.relay, allow_head=False)
        public.router.add_post("/v1/chat/completions", gateway.relay)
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
        await web.TCPSite(api, "0.0.0.0", 8094).start()
        engine = await asyncio.create_subprocess_exec(
            "basalt", "serve", "--host", "127.0.0.1", "--port", "8080",
            "--api-key", gateway.internal_key, "--model", "/models/model.basalt", "--alias", MODEL,
            "--max-context", str(CONTEXT), "--gpu", "0", "--kv", "nvfp4", "--spec", "16",
            "--prompt-cache", "12", "--prompt-cache-root", "256", "--checkpoint-pool-mib", "4096",
            "--conversation-cache-mib", "4096")
        try:
            await asyncio.wait([asyncio.create_task(stop.wait()), asyncio.create_task(engine.wait())],
                               return_when=asyncio.FIRST_COMPLETED)
            if not stop.is_set():
                raise SystemExit(engine.returncode or 1)
        finally:
            gateway.drained = True
            await api.cleanup()
            await admin.cleanup()
            if engine.returncode is None:
                engine.terminate()
                await engine.wait()


if __name__ == "__main__":
    asyncio.run(main())
