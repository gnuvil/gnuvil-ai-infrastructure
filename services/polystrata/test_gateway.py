"""Run with the PolyStrata environment, without CUDA, model files or network."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web

# The container mounts the shared recorder at /opt/gnuvil-shared.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "llamacpp"))
import chatlog  # noqa: E402
import gateway  # noqa: E402
import prepare  # noqa: E402

PRESETS = json.loads(Path(__file__).with_name("preset.json").read_text())["models"]
FIRST, SECOND, *OTHERS = [p["id"] for p in PRESETS.values()]


def registry(current):
    return {"current": current, "models": [
        dict(id=p["id"], display_name=p["display_name"], config="/private", multimodal=True, backend=k,
             context=p["context"], status="loaded" if current == p["id"] else "available")
        for k, p in PRESETS.items()]}


def response(doc, status=200):
    result = Mock(status=status, json=AsyncMock(return_value=doc), read=AsyncMock())
    return Mock(__aenter__=AsyncMock(return_value=result), __aexit__=AsyncMock(return_value=False))


class GatewayTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Mock()
        self.g = gateway.Gateway(self.session, "test")
        self.req = Mock(path="/v1/chat/completions", method="POST", headers=self.g.auth, content_length=80, content_type="application/json",
                        json=AsyncMock(return_value={"model": SECOND}), read=AsyncMock(return_value=b""))
        self.session.get.side_effect = [response({"loaded": True, "api_key": True}),
                                        response([{"is_processing": False}]), response(registry(FIRST)),
                                        response(registry(SECOND))]

    async def test_switch_drain_and_exclusion(self):
        self.session.post.return_value = response({})
        self.assertEqual((await self.g.load(self.req)).status, 202)
        self.assertEqual(await self.g.status(), (True, True))
        with self.assertRaises(web.HTTPConflict):
            await self.g.load(self.req)
        self.assertEqual((await self.g.relay(self.req)).status, 409)
        self.req.path = "/drain"
        self.req.json.return_value = {}
        self.assertTrue(json.loads((await self.g.control(self.req)).body)["busy"])
        await self.g.switch_task
        self.assertIsNone(self.g.failed)
        self.assertEqual(self.g.catalog["current"], SECOND)
        self.assertNotIn("/private", str(self.g.catalog))
        with self.assertRaises(web.HTTPServiceUnavailable):
            await self.g.relay(self.req)

    async def test_failed_load_confirms_restoration(self):
        self.session.post.return_value = response({}, 500)
        self.session.get.side_effect = [response(registry(FIRST)), response({})]
        await self.g.switch(SECOND, FIRST)
        self.assertEqual(self.g.failed, "restored")
        await self.g.switch(SECOND, FIRST)
        self.assertEqual(self.g.failed, "unverified")

    async def test_live_stream_holds_gate_to_eof(self):
        entered, finish = asyncio.Event(), asyncio.Event()

        async def chunks():
            entered.set()
            await finish.wait()
            yield b"done"

        upstream = Mock(status=200, headers={}, content=Mock(iter_any=chunks))
        self.session.request.return_value = Mock(__aenter__=AsyncMock(return_value=upstream),
                                                __aexit__=AsyncMock(return_value=False))
        with patch.object(web, "StreamResponse", return_value=AsyncMock()):
            task = asyncio.create_task(self.g.relay(self.req))
            await asyncio.wait_for(entered.wait(), 1)
            with self.assertRaises(web.HTTPConflict):
                await self.g.load(self.req)
            finish.set()
            await task
        self.assertEqual(self.g.active, 0)
        self.session.post.assert_not_called()

    async def test_access_and_target(self):
        self.req.json.return_value = {"model": "../config"}
        with self.assertRaises(web.HTTPBadRequest):
            await self.g.load(self.req)
        self.req.headers = {}
        for route in (self.g.load, self.g.models, self.g.relay):
            with self.assertRaises(web.HTTPUnauthorized):
                await route(self.req)

    async def test_implicit_switch_only_holds_readiness_after_initial_load(self):
        self.g.active = 1
        self.session.get.side_effect = [response({"loaded": False}), response({"loaded": True, "api_key": True}),
                                        response([{"is_processing": False}])]
        self.assertEqual(await self.g.status(), (False, True))
        self.assertEqual(await self.g.status(), (True, True))
        self.assertEqual(await self.g.status(), (True, True))

    async def test_queued_backend(self):
        self.session.get.side_effect = [response({"loaded": True, "api_key": True}),
                                        response([{"is_processing": False, "queued_requests": 1}])]
        with self.assertRaises(web.HTTPConflict):
            await self.g.load(self.req)


class ChatLogTests(IsolatedAsyncioTestCase):
    SSE = [b'data: {"choices":[{"index":0,"delta":{"content":"\xec\x95\x88\xeb\x85\x95"}}]}\n\n',
           b'data: {"choices":[{"index":0,"delta":{"content":"\xed\x95\x98\xec\x84\xb8\xec\x9a\x94"}}],'
           b'"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\n',
           b"data: [DONE]\n\n"]

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.session = Mock()
        self.g = gateway.Gateway(self.session, "test", chatlog.ChatLog(self.folder.name))
        body = {"model": FIRST, "stream": True, "messages": [{"role": "user", "content": [
            {"type": "text", "text": "hello"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 200}}]}]}
        self.req = Mock(path="/v1/chat/completions", method="POST", remote="172.18.0.5",
                        headers={**self.g.auth, "Content-Type": "application/json"},
                        read=AsyncMock(return_value=json.dumps(body).encode()))

    def upstream(self, chunks):
        async def stream():
            for chunk in chunks:
                yield chunk

        result = Mock(status=200, headers={"Content-Type": "text/event-stream"}, content=Mock(iter_any=stream))
        self.session.request.return_value = Mock(__aenter__=AsyncMock(return_value=result),
                                                 __aexit__=AsyncMock(return_value=False))

    def records(self):
        return [json.loads(line) for path in sorted(Path(self.folder.name).glob("*.jsonl"))
                for line in path.read_text(encoding="utf-8").splitlines()]

    async def test_lan_stream_is_saved_with_client_address(self):
        self.req.headers.update({"X-Real-IP": "192.168.50.77", "X-Gnuvil-Via": "lan"})
        self.upstream(self.SSE)
        with patch.object(web, "StreamResponse") as stream:
            stream.return_value = AsyncMock()
            await self.g.relay(self.req)
        self.assertEqual(stream.call_args.kwargs["headers"][chatlog.HEADER], "on")
        [record] = self.records()
        self.assertEqual((record["service"], record["via"], record["ip"]), ("polystrata", "lan", "192.168.50.77"))
        self.assertEqual(record["reply"], "안녕하세요")
        self.assertEqual(record["usage"], {"prompt_tokens": 3, "completion_tokens": 2})
        self.assertEqual((record["complete"], record["client_left"], record["status"]), (True, False, 200))
        self.assertEqual(record["model"], FIRST)
        self.assertNotIn("AAAA", json.dumps(record))
        self.assertNotIn("test", json.dumps(record))
        self.assertEqual(self.g.active, 0)

    async def test_api_stream_records_authenticated_uid_and_address(self):
        self.req.headers.update({"X-Real-IP": "203.0.113.9", "X-Gnuvil-Via": "api", "X-Gnuvil-Uid": "member-1"})
        self.upstream(self.SSE)
        with patch.object(web, "StreamResponse") as stream:
            stream.return_value = AsyncMock()
            await self.g.relay(self.req)
        [record] = self.records()
        self.assertEqual((record["service"], record["via"], record["ip"]), ("polystrata", "api", "203.0.113.9"))
        self.assertEqual(record["user"], {"uid": "member-1", "name": ""})

    async def test_portal_request_ignores_address_header_and_keeps_partial_reply(self):
        self.req.headers["X-Real-IP"] = "10.0.0.1"
        self.upstream(self.SSE)
        writer = AsyncMock()
        writer.write.side_effect = [None, ConnectionResetError()]
        with patch.object(web, "StreamResponse", return_value=writer):
            with self.assertRaises(ConnectionResetError):
                await self.g.relay(self.req)
        [record] = self.records()
        self.assertEqual((record["via"], record["ip"]), ("portal", "172.18.0.5"))
        self.assertEqual((record["complete"], record["client_left"]), (False, True))
        self.assertEqual(record["reply"], "안녕하세요")
        self.assertEqual(self.g.active, 0)

    async def test_only_inference_posts_are_saved(self):
        self.req.method, self.req.path = "GET", "/v1/models"
        self.upstream([b'{"data": []}'])
        with patch.object(web, "StreamResponse") as stream:
            stream.return_value = AsyncMock()
            await self.g.relay(self.req)
        self.assertNotIn(chatlog.HEADER, stream.call_args.kwargs["headers"])
        self.assertEqual(self.records(), [])

    def test_recording_needs_directory_and_recorder(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(gateway.open_chat_log())
        with patch.dict("os.environ", {"LLM_CHAT_LOG_DIR": self.folder.name}), \
                patch.object(gateway, "chatlog", None), patch("sys.stderr") as err:
            self.assertIsNone(gateway.open_chat_log())
            self.assertIn("NOT be saved", "".join(c.args[0] for c in err.write.call_args_list))
        with patch.dict("os.environ", {"LLM_CHAT_LOG_DIR": self.folder.name}):
            self.assertIsInstance(gateway.open_chat_log(), chatlog.ChatLog)


class Registry(IsolatedAsyncioTestCase):
    async def test_every_preset_must_be_registered(self):
        g = gateway.Gateway(Mock(), "test")
        g.session.get.return_value = response(registry(FIRST))
        self.assertEqual({m["id"] for m in (await g.registry())["models"]}, {FIRST, SECOND, *OTHERS})
        short = registry(FIRST)
        del short["models"][1]
        g.session.get.return_value = response(short)
        with self.assertRaisesRegex(ValueError, "Unexpected registry"):
            await g.registry()


class Profiles(TestCase):
    def test_contexts(self):
        names = [n for p in PRESETS.values() for n in (p["id"], *p["aliases"])]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(PRESETS), {*prepare.QWEN, "gemma"})
        for k, p in PRESETS.items():
            self.assertEqual(p["context"], 393216 if k in ("sc117", "stock") else 131072)
            for ctx in sorted({131072, 262144, p["context"]}):
                cfg = prepare.config(k, dict(p, context=ctx), "body", "assistant", Path(k))
                self.assertTrue(cfg["switch_on_request"])
                self.assertTrue(cfg["vision"]["gpu"] and cfg["vision"]["elastic"])
                self.assertEqual(cfg["vision"]["model"], "body")
                self.assertEqual(cfg["vision"]["mmproj"], "/input/" + ("gemma" if k == "gemma" else "qwen") + "-vision.gguf")
                self.assertEqual(cfg["args"][cfg["args"].index("--cpu-share") + 1], "0")
                self.assertEqual(cfg["args"][cfg["args"].index("--expert-swaps") + 1], "128")
                self.assertEqual("--kv-resident" in cfg["args"], k != "gemma")
                self.assertEqual("--draft-model" in cfg["args"], k == "gemma" and ctx == 131072)
                self.assertEqual("--no-draft" in cfg["args"], k == "gemma" and ctx > 131072)
