import importlib.util
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

spec = importlib.util.spec_from_file_location("muse_gateway", Path(__file__).resolve().parents[1] / "services/muse/gateway.py")
gateway = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gateway)


class MuseGatewayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gate = gateway.Gateway(None, "test-key")
        self.gate.status = AsyncMock(return_value=(True, False))
        app = web.Application()
        app.router.add_get("/models", self.gate.relay)
        app.router.add_post("/chat", self.gate.relay)
        app.router.add_post("/drain", self.gate.control)
        app.router.add_post("/resume", self.gate.control)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.headers = {"Authorization": "Bearer test-key"}

    async def test_models(self):
        for token in ("", "test-key", "Bearer wrong"):
            r = await self.client.get("/models", headers={"Authorization": token})
            self.assertEqual(r.status, 401)
        r = await self.client.get("/models", headers=self.headers)
        model = (await r.json())["data"][0]
        self.assertEqual((model["id"], model["context_length"]), ("muse-glimmer", 262144))

    async def test_drain_and_validation(self):
        self.gate.status.return_value = (True, True)
        r = await self.client.post("/drain", json={})
        self.assertFalse((await r.json())["drained"])
        r = await self.client.post("/drain", json={"hold": True})
        self.assertTrue((await r.json())["drained"])
        for content, expected in (([{"type": "image_url"}], 400), ("hello", 503)):
            body = {"model": "muse-glimmer", "messages": [{"role": "user", "content": content}]}
            r = await self.client.post("/chat", headers=self.headers, json=body)
            self.assertEqual(r.status, expected)
        r = await self.client.post("/resume")
        self.assertFalse((await r.json())["drained"])
        self.assertEqual(self.gate.work_count, 0)

    def test_zcode_project_context_keeps_role_and_all_text(self):
        prefix = "Common rules"
        for project in ("one", "two"):
            text = prefix + "\n\n# Session-specific guidance\n/home/node/.zcode/cli/memories/projects/" + project
            body = {"messages": [{"role": "system", "content": text}, {"role": "user", "content": "run"}],
                    "tools": [{"type": "function"}]}
            gateway.split_zcode_context(body)
            a, b, user = body["messages"]
            self.assertEqual(a["content"], prefix)
            self.assertEqual(a["content"] + b["content"], text)
            self.assertEqual([a["role"], b["role"], user["role"]], ["system", "system", "user"])
            gateway.split_zcode_context(body)
            self.assertEqual(len(body["messages"]), 3)
