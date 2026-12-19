"""Run with the PolyStrata environment, without CUDA, model files or network."""
import asyncio
import json
from pathlib import Path
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web

import gateway
import prepare

PRESETS = json.loads(Path(__file__).with_name("preset.json").read_text())["models"]
FIRST, SECOND, THIRD = [p["id"] for p in PRESETS.values()]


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


class Profiles(TestCase):
    def test_contexts(self):
        self.assertEqual(len({FIRST, SECOND, THIRD}), 3)
        for k, p in PRESETS.items():
            self.assertEqual(p["context"], 393216 if k == "sc117" else 131072)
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
