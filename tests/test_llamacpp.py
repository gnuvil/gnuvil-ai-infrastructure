import asyncio
import sys
import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path

try:
    from aiohttp import ClientSession, web
    from aiohttp.test_utils import TestClient, TestServer
except ModuleNotFoundError:
    ClientSession = None

if ClientSession is not None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "llamacpp"))
    from lifecycle import Lifecycle
    import lifecycle as llamacpp_lifecycle
    sys.path.pop(0)
    sys.path.pop(0)


@unittest.skipUnless(ClientSession, "requires the llama.cpp image's aiohttp dependency")
class LlamaLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stream_end = asyncio.Event()
        self.received = asyncio.Event()
        self.upstream_closed = asyncio.Event()
        self.delay_headers = False
        self.model_event_closed = asyncio.Event()
        self.metrics_check = asyncio.Event()
        self.metrics_end = asyncio.Event()
        self.metrics_end.set()
        self.models = [{"id": "model / 1", "status": {"value": "loaded"}}]
        self.processing = 0
        self.deferred = 0

        upstream = web.Application()
        upstream.add_routes([
            web.get("/v1/models", self.model_list),
            web.get("/metrics", self.metrics),
            web.post("/v1/chat/completions", self.stream),
            web.get("/health", self.health),
            web.get("/models/sse", self.model_events),
        ])
        self.upstream = TestServer(upstream)
        self.addAsyncCleanup(self.upstream.close)
        await self.upstream.start_server()
        session = ClientSession()
        self.addAsyncCleanup(session.close)
        self.lifecycle = Lifecycle(session, str(self.upstream.make_url("/")).rstrip("/"))

        public = web.Application()
        public.router.add_route("*", "/{path:.*}", self.lifecycle.forward)
        # TestServer otherwise enables handler cancellation even if production forgets it.
        class PublicServer(TestServer):
            async def _make_runner(self, **kwargs):
                return llamacpp_lifecycle.public_proxy_runner(self.app)

        self.public = TestClient(PublicServer(public))
        self.addAsyncCleanup(self.public.close)
        await self.public.start_server()
        control = web.Application()
        control.add_routes([web.get("/state", self.lifecycle.control), web.post("/drain", self.lifecycle.control),
                            web.post("/resume", self.lifecycle.control)])
        self.control = await self.start_client(control)
        self.addCleanup(self.stream_end.set)
        self.addCleanup(self.metrics_end.set)

    async def start_client(self, application):
        client = TestClient(TestServer(application))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        return client

    async def model_list(self, request):
        return web.json_response({"data": self.models})

    async def health(self, request):
        return web.json_response({"status": "ok"})

    async def metrics(self, request):
        self.assertEqual(dict(request.query), {"model": "model / 1", "autoload": "false"})
        self.metrics_check.set()
        await self.metrics_end.wait()
        return web.Response(text=f"llamacpp:requests_processing {self.processing}\n"
                                 f"llamacpp:requests_deferred {self.deferred}\n")

    async def model_events(self, request):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(b"data: status\n\n")
        try:
            # Detect the proxy closing the subscription without depending on
            # aiohttp handler cancellation defaults.
            while not self.stream_end.is_set():
                if request.transport is None or request.transport.is_closing():
                    break
                await asyncio.sleep(0.05)
        finally:
            self.model_event_closed.set()
        return response

    async def stream(self, request):
        self.upstream_headers = request.headers
        self.assertEqual(await request.json(), {"model": "model / 1", "stream": True})
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        self.received.set()
        if self.delay_headers:
            await self.wait_for_disconnect(request)
            return response
        await response.prepare(request)
        await response.write(b"data: first\n\n")
        await self.wait_for_disconnect(request)
        if self.upstream_closed.is_set():
            return response
        await response.write(b"data: [DONE]\n\n")
        return response

    async def wait_for_disconnect(self, request):
        try:
            while not self.stream_end.is_set():
                if request.transport is None or request.transport.is_closing():
                    return
                await asyncio.sleep(0.01)
        finally:
            if not self.stream_end.is_set():
                self.upstream_closed.set()

    async def drain(self):
        async with self.control.post("/drain", json={}) as response:
            self.assertEqual(response.status, 200)
            return {key: value for key, value in (await response.json()).items() if key != "activity"}

    async def test_inference_identity_is_not_forwarded_and_stays_until_stream_finishes(self):
        token = "s" * 48
        headers = {"X-Identity-Token": token, "X-Authentik-Uid": "user-1", "X-Authentik-Name": "Test"}
        with patch.object(llamacpp_lifecycle, "IDENTITY_TOKEN", token):
            response = await self.public.post("/v1/chat/completions", headers=headers,
                                              json={"model": "model / 1", "stream": True})
            self.assertEqual(await response.content.readline(), b"data: first\n")
            self.assertNotIn("X-Authentik-Uid", self.upstream_headers)
            self.assertNotIn("X-Identity-Token", self.upstream_headers)
            async with self.control.get("/state") as state_response:
                activity = (await state_response.json())["activity"]
                self.assertEqual(activity["active_users"][0]["uid"], "user-1")
                self.assertEqual(activity["active_users"][0]["active_requests"], 1)
            self.stream_end.set()
            self.assertIn(b"data: [DONE]", await response.read())
            async with asyncio.timeout(1):
                while self.lifecycle.requests:
                    await asyncio.sleep(0.01)

    async def test_disconnect_stops_stream_but_drain_still_checks_worker(self):
        log = self.lifecycle.chat_log = AsyncMock()
        response = await self.public.post("/v1/chat/completions", json={"model": "model / 1", "stream": True})
        self.assertEqual(await response.content.readline(), b"data: first\n")
        self.processing = 1
        response.close()
        async with asyncio.timeout(2):
            await self.upstream_closed.wait()
        self.assertFalse(self.lifecycle.requests)
        self.assertEqual(self.lifecycle.active, 0)
        log.finish.assert_awaited_once()
        exchange = log.finish.await_args.args[0]
        self.assertTrue(exchange.client_left)
        self.assertFalse(exchange.complete)
        self.assertTrue((await self.drain())["busy"])
        self.processing = 0
        self.assertTrue((await self.drain())["drained"])

    async def test_cancel_before_headers_closes_router_connection(self):
        self.delay_headers = True
        log = self.lifecycle.chat_log = AsyncMock()
        pending = asyncio.ensure_future(self.public.post(
            "/v1/chat/completions", json={"model": "model / 1", "stream": True}))
        async with asyncio.timeout(2):
            await self.received.wait()
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            await self.upstream_closed.wait()
        self.assertFalse(self.lifecycle.requests)
        self.assertEqual(self.lifecycle.active, 0)
        log.finish.assert_awaited_once()
        exchange = log.finish.await_args.args[0]
        self.assertTrue(exchange.client_left)
        self.assertFalse(exchange.complete)

    async def test_held_drain_blocks_new_requests_while_stream_finishes(self):
        active = await self.public.post("/v1/chat/completions", json={"model": "model / 1", "stream": True})
        self.assertEqual(await active.content.readline(), b"data: first\n")
        async with self.control.post("/drain", json={"hold": True}) as response:
            self.assertEqual({k: v for k, v in (await response.json()).items() if k != "activity"}, {"ready": True, "busy": True, "drained": True})
        async with self.public.get("/v1/models") as response:
            self.assertEqual(response.status, 503)
        self.stream_end.set()
        await active.read()
        async with asyncio.timeout(1):
            while self.lifecycle.active:
                await asyncio.sleep(0.01)
        async with self.control.get("/state") as response:
            self.assertEqual({k: v for k, v in (await response.json()).items() if k != "activity"}, {"ready": True, "busy": False, "drained": True})
        async with self.public.get("/v1/models") as response:
            self.assertEqual(response.status, 503)
        async with self.control.post("/resume", json={}) as response:
            self.assertFalse((await response.json())["drained"])

    async def test_held_drain_stays_closed_if_backend_status_unknown(self):
        self.models[0]["status"]["value"] = "unknown"
        async with self.control.post("/drain", json={"hold": True}) as response:
            self.assertEqual({k: v for k, v in (await response.json()).items() if k != "activity"}, {"ready": False, "busy": True, "drained": True})
        async with self.public.get("/v1/models") as response:
            self.assertEqual(response.status, 503)

    async def test_drain_blocks_new_requests_during_check_and_until_resume(self):
        self.metrics_end.clear()
        drain = asyncio.create_task(self.drain())
        async with asyncio.timeout(1):
            await self.metrics_check.wait()
        async with self.public.get("/v1/models") as response:
            self.assertEqual(response.status, 503)
        async with self.public.get("/health") as response:
            self.assertEqual(response.status, 200)
        self.metrics_end.set()
        self.assertTrue((await drain)["drained"])
        async with self.public.get("/v1/models") as response:
            self.assertEqual(response.status, 503)
        async with self.control.post("/resume", json={}) as response:
            self.assertFalse((await response.json())["drained"])
        async with self.public.get("/v1/models") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.json(), {"data": self.models})

    async def test_queued_loading_or_unverifiable_work_prevents_shutdown(self):
        self.deferred = 1
        self.assertEqual(await self.drain(), {"ready": True, "busy": True, "drained": False})
        self.models[0]["status"]["value"] = "loading"
        self.assertEqual(await self.drain(), {"ready": True, "busy": True, "drained": False})
        self.models[0]["status"]["value"] = "unknown"
        self.assertEqual(await self.drain(), {"ready": False, "busy": True, "drained": False})
        async with self.control.post("/drain", json={"min_idle_seconds": 14400}) as response:
            self.assertEqual(response.status, 400)

    async def test_model_management_is_reserved_for_portal(self):
        for method in ("POST", "DELETE"):
            async with self.public.request(method, "/models", json={"model": "other"}) as response:
                self.assertEqual(response.status, 403)
        self.assertEqual(self.lifecycle.active, 0)

    async def test_passive_model_events_do_not_prevent_drain(self):
        response = await self.public.get("/models/sse")
        self.assertEqual(await response.content.readline(), b"data: status\n")
        self.assertEqual(self.lifecycle.active, 0)
        self.assertTrue((await self.drain())["drained"])
        self.stream_end.set()
        response.close()

    async def test_disconnected_passive_subscription_is_reaped(self):
        response = await self.public.get("/models/sse")
        self.assertEqual(await response.content.readline(), b"data: status\n")
        response.close()
        async with asyncio.timeout(4):
            await self.model_event_closed.wait()
        self.assertEqual(self.lifecycle.active, 0)
