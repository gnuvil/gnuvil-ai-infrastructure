"""Studio's ComfyUI health check: a slow answer from a ComfyUI that just answered is busy, not off."""
import asyncio
import sys
from pathlib import Path
from unittest import mock
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/studio/app/backend"))
sys.path.insert(0, str(ROOT / "scripts"))
try:
    import aiohttp
    from app.core.comfyui_client import ComfyUIClient
except ModuleNotFoundError as error:
    if error.name not in {"aiohttp", "PIL", "fastapi", "pydantic", "identity"}:
        raise
    ComfyUIClient = None


class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status, self.body = status, body if body is not None else {"devices": [{"name": "V100"}]}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self.body


class FakeSession:
    """aiohttp.ClientSession stand-in whose get() returns or raises what the test queued."""
    plan: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, timeout=None):
        step = FakeSession.plan.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


@unittest.skipIf(ComfyUIClient is None, "requires Studio's aiohttp dependency")
class BusyComfyUITests(unittest.TestCase):
    def setUp(self):
        self.client = ComfyUIClient("http://comfyui:8188")
        patcher = mock.patch.object(aiohttp, "ClientSession", FakeSession)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_plan(self, *steps):
        FakeSession.plan = list(steps)
        return asyncio.run(self.client.is_available())

    def test_slow_answer_after_a_recent_one_is_busy_not_off(self):
        self.assertTrue(self.run_plan(FakeResponse()))
        self.assertTrue(self.run_plan(asyncio.TimeoutError()))
        FakeSession.plan = [asyncio.TimeoutError()]
        stats = asyncio.run(self.client.get_system_stats())
        self.assertEqual(stats, {"devices": [{"name": "V100"}], "busy": True})

    def test_timeout_without_a_recent_answer_is_off(self):
        self.assertFalse(self.run_plan(asyncio.TimeoutError()))
        self.assertTrue(self.run_plan(FakeResponse()))
        self.client._last_ok -= self.client.BUSY_GRACE + 1
        self.assertFalse(self.run_plan(asyncio.TimeoutError()))

    def test_refused_connection_is_off_at_once(self):
        self.assertTrue(self.run_plan(FakeResponse()))
        refused = aiohttp.ClientConnectorError(mock.Mock(), OSError(111, "Connection refused"))
        self.assertFalse(self.run_plan(refused))
        self.assertFalse(self.run_plan(FakeResponse(status=503)))


if __name__ == "__main__":
    unittest.main()
