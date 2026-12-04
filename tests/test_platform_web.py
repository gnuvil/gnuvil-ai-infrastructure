"""Portal registration through the controller protocol, with no Docker or GPU."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_portal import web
from test_platform_state import POLICY, SPEC
from fastapi.testclient import TestClient
import platform_ui
from platform_api import Dispatcher

TOKEN = "t" * 48


class PlatformWebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dispatcher = Dispatcher(Path(self.tmp.name) / "platform.db", POLICY, TOKEN)
        self.client = TestClient(web.app, base_url=web.SETTINGS["public_origin"])
        self.addCleanup(self.client.close)
        self.secret = patch.object(platform_ui, "SECRET", TOKEN)
        self.secret.start()
        self.addCleanup(self.secret.stop)
        self.socket = patch.object(web, "controller_request", side_effect=self.call)
        self.socket.start()
        self.addCleanup(self.socket.stop)
        web._cache_lock = asyncio.Lock()
        self.headers = {"X-Portal-Token": "a" * 48, "X-Platform-Identity-Token": TOKEN,
                        "X-Authentik-Uid": "member", "X-Authentik-Groups": "gnuvil-members"}

    async def call(self, payload):
        if payload["action"].startswith("platform-"):
            return self.dispatcher.dispatch(payload)
        return {"ok": True, "data": {"services": {}, "metrics": {}}}

    def test_member_registration_and_admin_approval(self):
        self.assertEqual(self.client.get("/platform", headers=self.headers).status_code, 200)
        headers = {**self.headers, "Origin": web.SETTINGS["public_origin"],
                   "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        data = {"name": SPEC["name"], "description": "demo", "image": SPEC["image"],
                "mode": "service", "gpu": "yes", "port": "7860", "cpus": "", "memory_mib": "", "pids": ""}
        self.assertEqual(self.client.post("/platform/review", headers=self.headers, data=data).status_code, 403)
        review = self.client.post("/platform/review", headers=headers, data=data)
        self.assertEqual(review.status_code, 200)
        self.assertIn("신청 내용을 확인", review.text)
        data["id"] = "member-app"
        submitted = self.client.post("/platform/register", headers=headers, data=data)
        self.assertEqual(submitted.status_code, 200)
        self.assertIn("승인 대기", submitted.text)
        decision = {"id": "member-app", "decision": "approve"}
        self.assertEqual(self.client.post("/platform/decision", headers=headers, data=decision).status_code, 403)
        admin = {**headers, "X-Authentik-Uid": "admin", "X-Authentik-Groups": "gnuvil-admins"}
        self.assertEqual(self.client.post("/platform/decision", headers=admin, data=decision).status_code, 200)
        self.assertIn("승인됨", self.client.get("/platform", headers=self.headers).text)
        other = {**headers, "X-Authentik-Uid": "other"}
        self.assertNotIn("member-app", self.client.get("/platform", headers=other).text)

    def test_duplicate_identity_headers_are_denied(self):
        headers = list(self.headers.items()) + [("X-Authentik-Groups", "gnuvil-admins")]
        self.assertEqual(self.client.get("/platform", headers=headers).status_code, 403)

    def test_secret_and_exact_group_required(self):
        with patch.object(platform_ui, "SECRET", ""):
            self.assertEqual(self.client.get("/platform", headers=self.headers).status_code, 403)
        for groups in ("gnuvil-members-extra", "gnuvil-admins-extra", ""):
            self.assertEqual(self.client.get("/platform", headers={**self.headers, "X-Authentik-Groups": groups}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
