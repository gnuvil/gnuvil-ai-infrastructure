"""Chat recording in the Strata gateway. Runs without CUDA, model files or network:
python -m unittest services/strata/test_gateway.py (needs aiohttp, as in the image)."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import types
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

try:
    import serve.server_parts.base  # noqa: F401  (present in the image)
except ImportError:
    base = types.ModuleType("serve.server_parts.base")
    base.CTX_SLACK = 512
    sys.modules.update({"serve": types.ModuleType("serve"),
                        "serve.server_parts": types.ModuleType("serve.server_parts"),
                        "serve.server_parts.base": base})
# The container mounts the shared recorder at /opt/gnuvil-shared.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "llamacpp"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import chatlog  # noqa: E402
import gateway  # noqa: E402

KEY = "test-key"
MODEL = "qwen4-test"


def sse(content=None, finish=None):
    choice = {"index": 0, "delta": {"content": content} if content else {}, "finish_reason": finish}
    return ("data: " + json.dumps({"choices": [choice]}, ensure_ascii=False) + "\n\n").encode()


def backend_app(pause):
    async def chat(request):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for piece in ("안녕", "하세요"):
            await response.write(sse(piece))
            await asyncio.sleep(pause)
        await response.write(sse(finish="stop") + b"data: [DONE]\n\n")
        await response.write_eof()
        return response

    async def count(request):
        return web.json_response({"input_tokens": 3})

    app = web.Application()
    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_post("/v1/messages/count_tokens", count)
    return app


class RouteTests(TestCase):
    def test_portal_and_lan_clients(self):
        for remote in ("127.0.0.1", "172.18.0.1", "::1", "", None, "not-an-ip"):
            self.assertEqual(gateway.client_route(remote), ("portal", None), remote)
        self.assertEqual(gateway.client_route("192.168.50.6"), ("lan", "192.168.50.6"))
        self.assertEqual(gateway.client_route("::ffff:192.168.50.6"), ("lan", "192.168.50.6"))

    def test_recording_follows_the_environment(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(gateway.open_chat_log())
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"LLM_CHAT_LOG_DIR": folder}):
            self.assertIsInstance(gateway.open_chat_log(), chatlog.ChatLog)
            with patch.object(gateway, "chatlog", None):
                self.assertIsNone(gateway.open_chat_log())

    def test_lan_exchange_keeps_the_client_address(self):
        g = gateway.Gateway(Mock(), KEY, {MODEL: (Path("/m.json"), 4096)})
        request = Mock(path="/v1/chat/completions", remote="192.168.50.6", headers={})
        record = g.start_exchange(request, b'{"messages": []}').record()
        self.assertEqual((record["service"], record["via"], record["ip"], record["served_model"]),
                         ("strata", "lan", "192.168.50.6", MODEL))


class RecordingTests(IsolatedAsyncioTestCase):
    pause = 0

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.backend = TestServer(backend_app(self.pause))
        await self.backend.start_server()
        self.addAsyncCleanup(self.backend.close)
        backend = patch.object(gateway, "BACKEND", str(self.backend.make_url("")).rstrip("/"))
        backend.start()
        self.addCleanup(backend.stop)
        self.session = ClientSession()
        self.addAsyncCleanup(self.session.close)
        self.gateway = gateway.Gateway(self.session, KEY, {MODEL: (Path("/m.json"), 4096)},
                                       chatlog.ChatLog(self.folder))
        app = web.Application()
        for path in ("/v1/chat/completions", "/v1/messages", "/v1/responses", "/v1/messages/count_tokens"):
            app.router.add_post(path, self.gateway.relay)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def records(self):
        return [json.loads(line) for path in sorted(self.folder.glob("*.jsonl"))
                for line in path.read_text(encoding="utf-8").splitlines()]

    async def post(self, path="/v1/chat/completions", key=KEY, **body):
        return await self.client.post(path, json={"messages": [{"role": "user", "content": "인사해 줘"}], **body},
                                      headers={"Authorization": "Bearer " + key} if key else {})


class FinishedChatTests(RecordingTests):
    async def test_switch_and_hold_respect_drain_and_idle_accounting(self):
        handler = self.gateway
        handler.status = AsyncMock(return_value=(True, False))
        handler.switching = object()
        req = Mock(path="/drain", json=AsyncMock(return_value={}))
        state = json.loads((await handler.control(req)).text)
        self.assertTrue(state["busy"])
        self.assertFalse(state["drained"])
        req.json.return_value = {"hold": "false"}
        with self.assertRaises(web.HTTPBadRequest):
            await handler.control(req)
        req.json.return_value = {"hold": True}
        self.assertTrue(json.loads((await handler.control(req)).text)["drained"])
        self.assertEqual((await self.post()).status, 503)
        handler.switching = None
        await handler.control(Mock(path="/resume"))
        response = await self.post(stream=True)
        await response.read()
        await asyncio.sleep(0.1)
        activity = json.loads((await handler.control(Mock(path="/state"))).text)["activity"]
        self.assertEqual(activity["work_count"], 1)
        self.assertIsInstance(activity["work_idle_seconds"], int)

    async def test_unknown_or_busy_model_switch_is_refused(self):
        self.assertEqual((await self.post(model="missing")).status, 404)
        self.gateway.models["other"] = (Path("/other.json"), 4096)
        self.gateway.status = AsyncMock(return_value=(True, True))
        self.assertEqual((await self.post(model="other")).status, 409)
        self.assertEqual(self.gateway.model, MODEL)
        self.assertEqual(self.gateway.work_count, 0)

    async def test_streamed_chat_is_saved_with_its_reply(self):
        response = await self.post(stream=True)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers[chatlog.HEADER], "on")
        self.assertIn("안녕", await response.text())
        await asyncio.sleep(0.1)
        [record] = self.records()
        self.assertEqual(record["reply"], "안녕하세요")
        self.assertEqual(record["request"]["messages"][0]["content"], "인사해 줘")
        self.assertEqual((record["service"], record["via"], record["served_model"], record["status"]),
                         ("strata", "portal", MODEL, 200))
        self.assertTrue(record["complete"])
        self.assertFalse(record["client_left"])
        self.assertNotIn(KEY, json.dumps(record))
        self.assertEqual(self.gateway.active, 0)

    async def test_refused_and_token_count_requests_are_not_saved(self):
        self.assertEqual((await self.post(key="wrong")).status, 401)
        self.assertEqual((await self.post(key=None)).status, 401)
        response = await self.post("/v1/messages/count_tokens")
        self.assertEqual((response.status, await response.json()), (200, {"input_tokens": 3}))
        self.assertNotIn(chatlog.HEADER, response.headers)
        await asyncio.sleep(0.1)
        self.assertEqual(self.records(), [])

    async def test_a_failed_save_never_breaks_the_reply(self):
        self.gateway.chat_log = chatlog.ChatLog(self.folder / "missing")
        response = await self.post(stream=True)
        self.assertEqual(response.status, 200)
        self.assertIn("하세요", await response.text())
        self.assertEqual(self.gateway.active, 0)

    async def test_without_a_recorder_nothing_is_saved(self):
        self.gateway.chat_log = None
        response = await self.post(stream=True)
        self.assertIn("하세요", await response.text())
        self.assertNotIn(chatlog.HEADER, response.headers)
        self.assertEqual(self.records(), [])


class ClientLeavesTests(RecordingTests):
    pause = 0.5

    async def test_a_client_that_leaves_early_is_saved_as_such(self):
        response = await self.post(stream=True)
        self.assertIn(b"\xec\x95\x88\xeb\x85\x95", await response.content.readany())  # "안녕"
        response.close()
        for _ in range(40):
            await asyncio.sleep(0.1)
            if self.records():
                break
        [record] = self.records()
        self.assertTrue(record["client_left"])
        self.assertFalse(record["complete"])
        self.assertEqual(record["reply"], "안녕")
        self.assertEqual(self.gateway.active, 0)
