"""Track requests to the private llama.cpp router and coordinate safe shutdown."""

import asyncio
from contextlib import suppress
import json
import math
import os
from pathlib import Path
import signal
import sys
import time

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from yarl import URL
import chatlog
from identity import extract_identity, read_identity_token

ROUTER = "http://127.0.0.1:8082"
SOCKET = Path("/run/gnuvil-llamacpp/lifecycle.sock")
IDENTITY_TOKEN = read_identity_token("/run/gnuvil-identity/token")
METRICS = {"llamacpp:requests_processing", "llamacpp:requests_deferred"}
INFERENCE_PATHS = {"/completion", "/infill", "/embedding", "/embeddings", "/reranking",
                   "/v1/completions", "/v1/chat/completions", "/v1/responses", "/v1/embeddings", "/v1/messages"}
HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade"}


def forwarded_headers(headers):
    tokens = {part.strip().lower() for value in headers.getall("Connection", ()) for part in value.split(",")}
    return [(key, value) for key, value in headers.items()
            if key.lower() not in HOP_HEADERS | tokens | {"host", "x-identity-token"}
            and not key.lower().startswith("x-authentik-")]


def worker_idle(metrics):
    counts = {}
    for line in metrics.splitlines():
        parts = line.split()
        if parts and parts[0] in METRICS:
            if len(parts) != 2 or parts[0] in counts:
                raise ValueError("Invalid router activity metrics")
            count = float(parts[1])
            if not math.isfinite(count) or count < 0 or not count.is_integer():
                raise ValueError("Invalid router activity count")
            counts[parts[0]] = count
    if counts.keys() != METRICS:
        raise ValueError("Missing router activity metrics")
    return not any(counts.values())


class Lifecycle:
    def __init__(self, session, router=ROUTER, chat_log=None):
        self.session = session
        self.chat_log = chat_log
        self.router = router
        self.active = 0
        self.work_active = 0
        self.work_count = 0
        self.last_work_end = None
        self.was_backend_busy = False
        self.drained = False
        self.control_lock = asyncio.Lock()
        self.requests = {}

    def activity(self, *, backend_unattributed_busy=False, work_busy=False):
        users, unknown = {}, 0
        for actor, started in self.requests.values():
            if actor is None or len(actor["uid"]) > 80 or len(users) >= 8 and actor["uid"] not in users:
                unknown += 1
                continue
            user = users.setdefault(actor["uid"], {"uid": actor["uid"], "name": actor["name"][:48],
                                                   "active_requests": 0, "oldest_started_at": started})
            user["active_requests"] += 1
            user["oldest_started_at"] = min(user["oldest_started_at"], started)
        work_idle = None
        if self.work_count > 0:
            work_idle = 0 if work_busy else (int(time.monotonic() - self.last_work_end)
                                             if self.last_work_end is not None else 0)
        return {"active_users": list(users.values()), "unknown_active_requests": unknown,
                "backend_unattributed_busy": backend_unattributed_busy,
                "work_count": self.work_count, "work_idle_seconds": work_idle}

    async def backend_busy(self):
        # A completed or disconnected HTTP request does not prove its worker is idle.
        async with asyncio.timeout(2):
            async with self.session.get(self.router + "/v1/models", allow_redirects=False) as response:
                if response.status != 200:
                    raise ValueError("Model status unavailable")
                models = (await response.json())["data"]
            if not isinstance(models, list):
                raise ValueError("Invalid model list")
            for model in models:
                state = model["status"]["value"]
                if state in {"unloaded", "sleeping"}:
                    continue
                if state == "loading":
                    return True
                if state != "loaded" or not isinstance(model["id"], str) or not model["id"]:
                    raise ValueError("Invalid model state")
                params = {"model": model["id"], "autoload": "false"}
                async with self.session.get(self.router + "/metrics", params=params, allow_redirects=False) as response:
                    if response.status != 200 or not worker_idle(await response.text()):
                        return True
            return False

    async def state(self, *, drain=False, hold=False):
        async with self.control_lock:
            if self.active:
                if drain and hold:
                    self.drained = True
                return {"ready": True, "busy": True, "drained": self.drained,
                        "activity": self.activity(work_busy=self.work_active > 0)}
            previous = self.drained
            if drain:
                # Admission and the counter run on this event loop. Close the gate
                # before awaiting the worker check so new requests cannot race it.
                self.drained = True
            try:
                busy = await self.backend_busy()
                ready = True
            except (ClientError, TimeoutError, KeyError, TypeError, ValueError):
                busy, ready = True, False
            if ready and busy:
                if not self.was_backend_busy and not self.work_active:
                    self.work_count += 1
                self.was_backend_busy = True
                self.last_work_end = time.monotonic()
            elif ready and self.was_backend_busy:
                self.was_backend_busy = False
                if not self.work_active:
                    self.last_work_end = time.monotonic()
            if drain and busy and not hold:
                self.drained = previous
            work_busy = (ready and busy) or self.work_active > 0
            return {"ready": ready, "busy": busy or self.active > 0, "drained": self.drained,
                    "activity": self.activity(backend_unattributed_busy=ready and busy and not self.requests,
                                              work_busy=work_busy)}

    async def control(self, request):
        if request.path == "/resume":
            async with self.control_lock:
                self.drained = False
        hold = False
        if request.path == "/drain":
            # This service does not advertise a continuous idle-time counter.
            # Refuse automatic drain requests that specify an idle threshold.
            try:
                body = await request.json()
            except ValueError as error:
                raise web.HTTPBadRequest() from error
            if not isinstance(body, dict) or set(body) - {"hold"} or type(body.get("hold", False)) is not bool:
                raise web.HTTPBadRequest()
            hold = body.get("hold", False)
        return web.json_response(await self.state(drain=request.path == "/drain", hold=hold),
                                 dumps=lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    async def forward(self, request):
        if request.method in {"GET", "HEAD"} and request.path in {"/health", "/v1/health"}:
            return await self.relay(request)
        if self.drained:
            return web.json_response({"error": {"message": "llama.cpp is shutting down"}}, status=503)
        # The existing portal owns download/deletion. Do not create untracked workers.
        if request.path == "/models" and request.method in {"POST", "DELETE"}:
            return web.json_response({"error": {"message": "Use the Gnuvil model manager"}}, status=403)
        # Passive model status SSE is not inference and must not prevent a safe switch.
        if request.method == "GET" and request.path == "/models/sse":
            return await self.relay(request)
        self.active += 1
        counted_work = request.method == "POST" and (
            request.path in INFERENCE_PATHS or request.path in {"/models/load", "/v1/models/load"}
        )
        if counted_work:
            self.work_active += 1
            self.work_count += 1
            self.last_work_end = None
        marker = exchange = None
        recorded = self.chat_log is not None and request.method == "POST" and request.path in chatlog.PATHS
        if request.method == "POST" and (request.path in INFERENCE_PATHS or recorded):
            actor = extract_identity(request.headers, IDENTITY_TOKEN,
                                     os.environ.get("LLAMACPP_IDENTITY_ENCODING", "raw"))
            if request.path in INFERENCE_PATHS:
                marker = object()
                self.requests[marker] = (actor, int(time.time()))
            if recorded:
                exchange = chatlog.Exchange(request, actor)
        try:
            return await self.relay(request, exchange=exchange)
        except asyncio.CancelledError:
            if exchange is not None and not exchange.complete:
                exchange.client_left = request.transport is None or request.transport.is_closing()
            raise
        finally:
            try:
                # Saved before the request stops counting, so a service switch waits for it.
                if exchange is not None:
                    await self.chat_log.finish(exchange)
            finally:
                if marker is not None:
                    self.requests.pop(marker, None)
                if counted_work:
                    self.work_active -= 1
                    if self.work_active == 0:
                        self.last_work_end = time.monotonic()
                self.active -= 1

    async def relay(self, request, *, exchange=None):
        target = URL(self.router + request.rel_url.raw_path_qs, encoded=True)
        headers = forwarded_headers(request.headers)
        data = request.content.iter_chunked(65536) if request.can_read_body else None
        if exchange is not None:
            # The saved copy has to be readable, so ask for an uncompressed reply.
            headers = [(key, value) for key, value in headers if key.lower() != "accept-encoding"]
            if data is not None:
                data = exchange.copy_request(data)
        try:
            upstream = await self.session.request(
                request.method, target, headers=headers, data=data, allow_redirects=False,
            )
        except (ClientError, TimeoutError):
            if exchange is not None:
                exchange.status = 502
            return web.json_response({"error": {"message": "llama.cpp is unavailable"}}, status=502)
        async with upstream:
            reply_headers = forwarded_headers(upstream.headers)
            if exchange is not None:
                exchange.status = upstream.status
                exchange.content_type = upstream.headers.get("Content-Type", "")
                reply_headers.append((chatlog.HEADER, "on"))
            response = web.StreamResponse(status=upstream.status, headers=reply_headers)
            try:
                await response.prepare(request)
                async for chunk in upstream.content.iter_any():
                    if exchange is not None:
                        exchange.feed_reply(chunk)
                    await response.write(chunk)
                await response.write_eof()
            except ConnectionError:
                # A write can fail before aiohttp cancels the request handler.
                upstream.close()
                if exchange is not None:
                    exchange.client_left = True
                raise
            if exchange is not None:
                exchange.complete = True
            return response


def public_proxy_runner(app):
    # Cancel the upstream request even while waiting for headers or a silent prefill.
    # The control socket is separate and backend_busy still checks worker metrics.
    return web.AppRunner(app, access_log=None, auto_decompress=False, handler_cancellation=True)


async def main(args):
    os.umask(0o077)
    chat_log = chatlog.ChatLog.from_env()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    child = await asyncio.create_subprocess_exec(
        "/opt/llama.cpp/build/bin/llama-server", *args, "--host", "127.0.0.1", "--port", "8082", "--metrics",
    )
    child_exit = asyncio.create_task(child.wait())
    stop_request = asyncio.create_task(stop.wait())
    timeout = ClientTimeout(total=None, sock_connect=3, sock_read=None)
    cleanup = asyncio.create_task(chat_log.purge_forever()) if chat_log else None
    try:
        async with ClientSession(timeout=timeout, auto_decompress=False, skip_auto_headers={"Accept-Encoding"}) as session:
            lifecycle = Lifecycle(session, chat_log=chat_log)
            public = web.Application()
            public.router.add_route("*", "/{path:.*}", lifecycle.forward)
            control = web.Application(client_max_size=1024)
            control.add_routes([web.get("/state", lifecycle.control), web.post("/drain", lifecycle.control),
                                web.post("/resume", lifecycle.control)])
            public_runner = public_proxy_runner(public)
            control_runner = web.AppRunner(control, access_log=None)
            try:
                await public_runner.setup()
                await control_runner.setup()
                await web.TCPSite(public_runner, "0.0.0.0", 8080).start()
                if SOCKET.is_socket():
                    SOCKET.unlink()
                await web.UnixSite(control_runner, str(SOCKET)).start()
                SOCKET.chmod(0o600)
                await asyncio.wait((child_exit, stop_request), return_when=asyncio.FIRST_COMPLETED)
                lifecycle.drained = True
                if child.returncode is None:
                    with suppress(ProcessLookupError):
                        child.terminate()
                return await child_exit
            finally:
                await control_runner.cleanup()
                await public_runner.cleanup()
                if SOCKET.is_socket():
                    SOCKET.unlink()
    finally:
        stop_request.cancel()
        if cleanup:
            cleanup.cancel()
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.terminate()
            await child_exit


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
