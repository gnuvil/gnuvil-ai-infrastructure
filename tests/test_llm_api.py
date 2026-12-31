"""Personal API key lifecycle, lease visibility checks, and LLM API relay tests."""

import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from test_portal import web
from test_platform_state import ADMIN, MEMBER, OTHER, POLICY
import llm_api
from platform_api import Dispatcher
from platform_builtin_gpu import BuiltinRuntime
from platform_gpu_queue import GpuQueue
from platform_state import (API_KEY_PATTERN, ApiKeyRefused, ApiKeyUnauthorized,
                            MAX_API_KEYS_PER_MEMBER, Principal, Store, timestamp, utcnow)
from platform_update import changes_for
import platform_ui

TOKEN = "k" * 48
OUTSIDER_MEMBER = Principal("friend-uid", frozenset({"gnuvil-members"}))


class ApiKeyStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.db"
        self.store = Store(self.path, POLICY)

    def test_migration_from_v32_creates_api_keys_table(self):
        with self.store.transaction() as db:
            db.execute("DROP TABLE api_keys")
            db.execute("PRAGMA user_version=32")
        upgraded = Store(self.path, POLICY)
        with closing(upgraded.connect()) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 33)
            cols = {row["name"] for row in db.execute("PRAGMA table_info(api_keys)")}
            self.assertEqual(cols, {"id", "owner_uid", "name", "key_prefix", "key_hash",
                                    "created_at", "expires_at", "last_used_at", "revoked_at"})

    def test_create_list_authenticate_touch_and_revoke(self):
        now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
        created = self.store.create_api_key(MEMBER, "  Cursor IDE  ", expires_days=90, now=now)
        raw_key = created["key"]
        self.assertRegex(raw_key, API_KEY_PATTERN)
        self.assertEqual(created["name"], "Cursor IDE")
        self.assertEqual(created["key_prefix"], raw_key[:12])
        self.assertEqual(created["expires_at"], timestamp(now + timedelta(days=90)))

        # Plaintext key is never stored in SQLite or returned in list_api_keys.
        with closing(self.store.connect()) as db:
            saved = dict(db.execute("SELECT * FROM api_keys WHERE id=?", (created["id"],)).fetchone())
        self.assertNotIn(raw_key, json.dumps(saved))
        self.assertEqual(len(saved["key_hash"]), 64)

        listed = self.store.list_api_keys(MEMBER, now=now)
        self.assertEqual(len(listed), 1)
        self.assertNotIn("key", listed[0])
        self.assertNotIn("key_hash", listed[0])
        self.assertFalse(listed[0]["expired"])
        self.assertEqual(self.store.list_api_keys(OTHER, now=now), [])

        record = self.store.authenticate_api_key(raw_key, now=now + timedelta(minutes=1))
        self.assertEqual(record["owner_uid"], MEMBER.uid)
        self.store.touch_api_key(record["id"], record["last_used_at"], now=now + timedelta(minutes=1))
        first_used = self.store.list_api_keys(MEMBER, now=now)[0]["last_used_at"]
        self.assertEqual(first_used, timestamp(now + timedelta(minutes=1)))
        # Throttled within 60 seconds.
        self.store.touch_api_key(record["id"], first_used, now=now + timedelta(seconds=80))
        self.assertEqual(self.store.list_api_keys(MEMBER, now=now)[0]["last_used_at"], first_used)
        # Updated once >= 60 seconds have elapsed.
        self.store.touch_api_key(record["id"], first_used, now=now + timedelta(minutes=3))
        self.assertEqual(self.store.list_api_keys(MEMBER, now=now)[0]["last_used_at"],
                         timestamp(now + timedelta(minutes=3)))

        # Expiry blocks authentication and marks listed entry as expired.
        after_expiry = now + timedelta(days=90, seconds=1)
        with self.assertRaises(ApiKeyUnauthorized):
            self.store.authenticate_api_key(raw_key, now=after_expiry)
        self.assertTrue(self.store.list_api_keys(MEMBER, now=after_expiry)[0]["expired"])

        # Another member cannot revoke MEMBER's key.
        with self.assertRaises(ValueError):
            self.store.revoke_api_key(OTHER, created["id"], now=now)
        self.store.revoke_api_key(MEMBER, created["id"], now=now)
        self.assertEqual(self.store.list_api_keys(MEMBER, now=now), [])
        with self.assertRaises(ApiKeyUnauthorized):
            self.store.authenticate_api_key(raw_key, now=now)

    def test_validation_and_per_member_cap(self):
        for bad_name in ("", "   ", "a" * 65, "bad\nname", "bad\x00name"):
            with self.subTest(name=bad_name), self.assertRaises(ValueError):
                self.store.create_api_key(MEMBER, bad_name)
        for bad_days in (0, -1, 15, "90", True):
            with self.subTest(days=bad_days), self.assertRaises(ValueError):
                self.store.create_api_key(MEMBER, "valid", expires_days=bad_days)

        no_expiry = self.store.create_api_key(MEMBER, "No Expiry", expires_days=None)
        self.assertIsNone(no_expiry["expires_at"])
        for index in range(MAX_API_KEYS_PER_MEMBER - 1):
            self.store.create_api_key(MEMBER, f"Key {index}")
        with self.assertRaises(ApiKeyRefused):
            self.store.create_api_key(MEMBER, "Overflow")
        # Revoking one frees a slot.
        self.store.revoke_api_key(MEMBER, no_expiry["id"])
        replacement = self.store.create_api_key(MEMBER, "Replacement")
        self.assertRegex(replacement["key"], API_KEY_PATTERN)


class LlmApiPortalAndRelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.dispatcher = Dispatcher(self.root / "platform.db", POLICY, TOKEN)
        self.store = self.dispatcher._get_store()

        self.membership = Mock()
        self.membership.is_current_member.return_value = True
        self.gpu = Mock(COMPOSE=("docker", "compose"))
        self.gpu.active_containers.return_value = []
        gpu_policy = {"services": {
            "muse": {"mode": "service"},
            "strata": {"mode": "service"},
            "polystrata": {"mode": "service"},
            "llamacpp": {"mode": "service"},
            "comfyui": {"mode": "service", "companions": ["studio"]},
        }}
        self.runtime = BuiltinRuntime(POLICY, self.membership, self.store, self.gpu, gpu_policy,
                                      project="test", compose={})
        self.proofs = {
            name: {"gpu": "GPU-11111111-2222-3333-4444-555555555555", "targets": {name: ["cid", "img", "now"]}}
            for name in ("muse", "strata", "polystrata", "llamacpp")
        }
        self.runtime._proof = Mock(side_effect=lambda key, **_: self.proofs[key])
        self.dispatcher.gpu_runtime = self.runtime
        self.dispatcher.gpu_enabled = True

        self.strata_secret = self.root / "strata-key"
        self.strata_secret.write_text("internal-strata-secret\n", encoding="utf-8")
        self.poly_secret = self.root / "polystrata-key"
        self.poly_secret.write_text("internal-polystrata-secret\n", encoding="utf-8")

        self.captured = []
        self.upstream_handler = self.default_upstream

        def mock_build_request(client_self, method, url, *, content=None, headers=None, **kwargs):
            return httpx.Request(method, url, content=content, headers=headers)

        async def mock_send(client_self, request, *, stream=False, **kwargs):
            self.captured.append(request)
            return self.upstream_handler(request)

        self.p_secret = patch.object(platform_ui, "SECRET", TOKEN)
        self.p_secret.start()
        self.addCleanup(self.p_secret.stop)
        self.p_socket = patch.object(web, "controller_request", side_effect=self.call_controller)
        self.p_socket.start()
        self.addCleanup(self.p_socket.stop)
        self.p_secrets_map = patch.dict(llm_api.DEFAULT_SECRETS,
                                        {"strata": self.strata_secret, "polystrata": self.poly_secret})
        self.p_secrets_map.start()
        self.addCleanup(self.p_secrets_map.stop)
        self.p_send = patch.object(httpx.AsyncClient, "send", mock_send)
        self.p_send.start()
        self.addCleanup(self.p_send.stop)
        self.p_build = patch.object(httpx.AsyncClient, "build_request", mock_build_request)
        self.p_build.start()
        self.addCleanup(self.p_build.stop)

        web._cache_lock = asyncio.Lock()
        self.client = TestClient(web.app, base_url=web.SETTINGS["public_origin"])
        self.addCleanup(self.client.close)
        self.proxy_only = {"X-Portal-Token": "a" * 48}
        self.member_headers = {
            **self.proxy_only,
            "X-Platform-Identity-Token": TOKEN,
            "X-Authentik-Uid": MEMBER.uid,
            "X-Authentik-Groups": "gnuvil-members",
        }

    def default_upstream(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, headers={"Content-Type": "application/json"},
                                  content=b'{"object":"list","data":[{"id":"qwen4-35b-a3b"}]}')
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream", "X-Gnuvil-Chat-Logging": "on"},
            content=b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n',
        )

    async def call_controller(self, payload):
        if payload["action"].startswith("platform-"):
            return self.dispatcher.dispatch(payload)
        return {"ok": True, "data": {"services": {
            key: {"state": "ready"} for key in web.SETTINGS["services"]
        }, "metrics": {}}}

    def start_ready_lease(self, service, owner=MEMBER, *, visibility="private", accounts=""):
        queue = GpuQueue(self.store, available=True, builtins=self.runtime.builtins)
        lease_id = queue.request(owner, f"builtin:{service}", 60, visibility=visibility, accounts=accounts)
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', expires_at=? WHERE id=?",
                       (timestamp(utcnow() + timedelta(minutes=30)), lease_id))
            db.execute("UPDATE builtin_gpu_leases SET workload=? WHERE lease_id=?",
                       (json.dumps(self.proofs[service]), lease_id))
        return lease_id

    def test_portal_pages_expose_api_urls_and_manage_keys_with_csrf(self):
        # Service catalog stays compact without inline API URL boxes; detail pages expose full API endpoints.
        catalog = self.client.get("/services", headers=self.member_headers)
        self.assertEqual(catalog.status_code, 200)
        for service in ("polystrata", "strata", "llamacpp"):
            self.assertNotIn(f"https://ai.gnuvil.org/api/{service}/v1", catalog.text)
            detail = self.client.get(f"/services/{service}", headers=self.member_headers)
            self.assertEqual(detail.status_code, 200)
            self.assertIn(f"https://ai.gnuvil.org/api/{service}/v1", detail.text)
            self.assertIn(f"https://ai.gnuvil.org/api/{service}", detail.text)
            self.assertIn("/platform/settings#api-keys", detail.text)

        # Settings page focuses strictly on key issuance/management (no service endpoint list).
        settings_page = self.client.get("/platform/settings", headers=self.member_headers)
        self.assertEqual(settings_page.status_code, 200)
        self.assertNotIn("https://ai.gnuvil.org/api/strata/v1", settings_page.text)
        csrf = {"Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}

        # Missing CSRF is rejected.
        self.assertEqual(
            self.client.post("/platform/api-keys/create", headers=self.member_headers,
                             data={"name": "Claude Code", "expires_days": "90"}).status_code,
            403,
        )
        created_resp = self.client.post("/platform/api-keys/create", headers=self.member_headers | csrf,
                                        data={"name": "Claude Code", "expires_days": "90"})
        self.assertEqual(created_resp.status_code, 200)
        self.assertIn('id="api-key-dialog"', created_resp.text)
        self.assertIn("data-auto-dialog", created_resp.text)
        import re
        match = re.search(r"gnv_[A-Za-z0-9_-]{43}", created_resp.text)
        self.assertIsNotNone(match)
        issued_key = match.group(0)

        # Subsequent GET never includes the full API key, only the prefix.
        reloaded = self.client.get("/platform/settings", headers=self.member_headers)
        self.assertNotIn(issued_key, reloaded.text)
        self.assertIn(issued_key[:12] + "…", reloaded.text)

        # Active lease queue page displays the active LLM API base URL to permitted viewers only;
        # dashboard summary stays compact without the API box.
        self.start_ready_lease("strata", owner=MEMBER, visibility="private")
        summary = self.client.get("/platform/queue-summary", headers=self.member_headers)
        self.assertEqual(summary.status_code, 200)
        self.assertNotIn("https://ai.gnuvil.org/api/strata/v1", summary.text)
        owner_queue = self.client.get("/platform/queue", headers=self.member_headers)
        self.assertIn("https://ai.gnuvil.org/api/strata/v1", owner_queue.text)
        other_headers = {**self.member_headers, "X-Authentik-Uid": OTHER.uid}
        other_queue = self.client.get("/platform/queue", headers=other_headers)
        self.assertNotIn("https://ai.gnuvil.org/api/strata/v1", other_queue.text)

        # Revoke via settings UI.
        key_id = self.store.list_api_keys(MEMBER)[0]["id"]
        revoked_resp = self.client.post("/platform/api-keys/revoke", headers=self.member_headers | csrf,
                                        data={"key_id": str(key_id)})
        self.assertEqual(revoked_resp.status_code, 200)
        self.assertEqual(self.store.list_api_keys(MEMBER), [])

    def test_muse_lease_is_separate_from_qwen(self):
        headers = {**self.proxy_only, "Authorization": "Bearer " + self.store.create_api_key(MEMBER, "Test")["key"]}
        self.assertEqual(self.client.get("/api/muse/v1/models", headers=headers).status_code, 403)
        self.start_ready_lease("muse", owner=MEMBER, visibility="private")
        self.assertEqual(self.client.get("/api/strata/v1/models", headers=headers).status_code, 403)
        secret = self.root / "muse-key"
        secret.write_text("internal-muse-secret")
        with patch.dict(llm_api.DEFAULT_SECRETS, {"muse": secret}):
            result = self.client.post("/api/muse/v1/chat/completions", headers=headers,
                                      json={"model": "muse-glimmer", "messages": [], "stream": True})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.captured[-1].url.host, "muse")
        self.assertEqual(self.captured[-1].headers["Authorization"], "Bearer internal-muse-secret")

    def test_api_relay_enforces_key_membership_and_lease_visibility(self):
        owner_key = self.store.create_api_key(MEMBER, "Owner")["key"]
        other_key = self.store.create_api_key(OTHER, "Other")["key"]
        friend_key = self.store.create_api_key(OUTSIDER_MEMBER, "Friend")["key"]

        # Unproxied direct request without X-Portal-Token returns JSON 403.
        direct = self.client.get("/api/strata/v1/models", headers={"Authorization": f"Bearer {owner_key}"})
        self.assertEqual(direct.status_code, 403)
        self.assertEqual(direct.json()["error"]["type"], "permission_error")

        # Missing or malformed key -> 401 JSON.
        self.assertEqual(self.client.get("/api/strata/v1/models", headers=self.proxy_only).status_code, 401)
        self.assertEqual(self.client.get("/api/strata/v1/models",
                                         headers={**self.proxy_only, "Authorization": "Bearer wrong"}).status_code, 401)
        # Conflicting Authorization and x-api-key headers -> 401.
        self.assertEqual(
            self.client.get("/api/strata/v1/models", headers={
                **self.proxy_only, "Authorization": f"Bearer {owner_key}", "x-api-key": other_key,
            }).status_code,
            401,
        )

        # Valid key without an active lease -> 403 (and upstream is never contacted).
        no_lease = self.client.get("/api/strata/v1/models",
                                   headers={**self.proxy_only, "Authorization": f"Bearer {owner_key}"})
        self.assertEqual(no_lease.status_code, 403)
        self.assertEqual(self.captured, [])

        # Private Strata lease: owner succeeds (POST works without browser CSRF!), other gets 403.
        lease_id = self.start_ready_lease("strata", owner=MEMBER, visibility="private")
        denied_other = self.client.get("/api/strata/v1/models",
                                       headers={**self.proxy_only, "Authorization": f"Bearer {other_key}"})
        self.assertEqual(denied_other.status_code, 403)

        ok_chat = self.client.post(
            "/api/strata/v1/chat/completions",
            headers={**self.proxy_only, "Authorization": f"Bearer {owner_key}", "Content-Type": "application/json"},
            content=b'{"model":"qwen4","messages":[{"role":"user","content":"hi"}],"stream":true}',
        )
        self.assertEqual(ok_chat.status_code, 200)
        self.assertIn("data: [DONE]", ok_chat.text)
        self.assertEqual(len(self.captured), 1)
        # Internal backend secret was injected; user's personal gnv_ key was never sent upstream!
        self.assertEqual(self.captured[0].headers["authorization"], "Bearer internal-strata-secret")
        self.assertNotIn(owner_key, str(self.captured[0].headers))

        # Switch visibility to 'accounts' with friend-uid: friend succeeds via x-api-key, other still 403.
        GpuQueue(self.store, available=True).update_sharing(MEMBER, lease_id, "accounts", OUTSIDER_MEMBER.uid)
        ok_friend = self.client.post(
            "/api/strata/v1/messages",
            headers={
                **self.proxy_only, "x-api-key": friend_key,
                "anthropic-version": "2023-06-01", "Content-Type": "application/json",
            },
            content=b'{"model":"qwen4","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}',
        )
        self.assertEqual(ok_friend.status_code, 200)
        self.assertEqual(self.captured[-1].headers.get("anthropic-version"), "2023-06-01")
        self.assertEqual(
            self.client.get("/api/strata/v1/models",
                            headers={**self.proxy_only, "x-api-key": other_key}).status_code,
            403,
        )

        # Switch visibility to 'members': other member now succeeds.
        GpuQueue(self.store, available=True).update_sharing(MEMBER, lease_id, "members", "")
        self.assertEqual(
            self.client.get("/api/strata/v1/models",
                            headers={**self.proxy_only, "Authorization": f"Bearer {other_key}"}).status_code,
            200,
        )

        # If Authentik membership check fails (account deactivated / left club), access immediately fails 403.
        self.membership.is_current_member.side_effect = lambda uid: uid != OTHER.uid
        self.assertEqual(
            self.client.get("/api/strata/v1/models",
                            headers={**self.proxy_only, "Authorization": f"Bearer {other_key}"}).status_code,
            403,
        )
        self.membership.is_current_member.side_effect = None
        self.membership.is_current_member.return_value = True

        # Early release request closes new API calls even before container teardown finishes.
        self.store.release(MEMBER, lease_id)
        self.assertEqual(
            self.client.get("/api/strata/v1/models",
                            headers={**self.proxy_only, "Authorization": f"Bearer {owner_key}"}).status_code,
            403,
        )

    def test_polystrata_and_llamacpp_headers_and_error_sanitization(self):
        owner_key = self.store.create_api_key(MEMBER, "CLI")["key"]
        lease_id = self.start_ready_lease("polystrata", owner=MEMBER, visibility="private")

        res = self.client.post(
            "/api/polystrata/v1/responses",
            headers={
                **self.proxy_only, "Authorization": f"Bearer {owner_key}",
                "X-Forwarded-For": "203.0.113.10, 192.168.50.8", "Content-Type": "application/json",
            },
            content=b'{"model":"qwen4-35b-a3b","input":"hello"}',
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("x-gnuvil-chat-logging"), "on")
        sent = self.captured[-1]
        self.assertEqual(str(sent.url), "http://polystrata:8093/v1/responses")
        self.assertEqual(sent.headers["authorization"], "Bearer internal-polystrata-secret")
        self.assertEqual(sent.headers["x-gnuvil-via"], "api")
        self.assertEqual(sent.headers["x-gnuvil-uid"], MEMBER.uid)
        self.assertEqual(sent.headers["x-real-ip"], "203.0.113.10")

        # Switch active lease to llamacpp: user key is stripped and embeddings endpoint is available.
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='completed', ended_at=? WHERE id=?",
                       (timestamp(utcnow()), lease_id))
        self.start_ready_lease("llamacpp", owner=MEMBER, visibility="private")
        emb = self.client.post(
            "/api/llamacpp/v1/embeddings",
            headers={**self.proxy_only, "Authorization": f"Bearer {owner_key}", "Content-Type": "application/json"},
            content=b'{"model":"embed","input":"text"}',
        )
        self.assertEqual(emb.status_code, 200)
        llama_req = self.captured[-1]
        self.assertEqual(str(llama_req.url), "http://llamacpp:8080/v1/embeddings")
        self.assertNotIn("authorization", llama_req.headers)
        self.assertNotIn("x-api-key", llama_req.headers)

        # Method/route guards and upstream error passthrough vs sanitization.
        self.assertEqual(self.client.delete("/api/llamacpp/v1/models", headers=self.proxy_only).status_code, 405)
        self.assertEqual(self.client.get("/api/llamacpp/v1/admin", headers=self.proxy_only).status_code, 404)
        self.assertEqual(self.client.get("/api/unknown/v1/models", headers=self.proxy_only).status_code, 404)
        self.assertEqual(
            self.client.post("/api/llamacpp/v1/chat/completions",
                             headers={**self.proxy_only, "Authorization": f"Bearer {owner_key}",
                                      "Content-Type": "text/plain"},
                             content=b"plain").status_code,
            415,
        )

        # Safe JSON 409 error passes through; unexpected HTML 500 is sanitized to JSON 502.
        self.upstream_handler = lambda _: httpx.Response(
            409, headers={"Content-Type": "application/json"},
            content=b'{"error":{"message":"Model switch in progress"}}',
        )
        conflict = self.client.post(
            "/api/llamacpp/v1/chat/completions",
            headers={**self.proxy_only, "Authorization": f"Bearer {owner_key}", "Content-Type": "application/json"},
            content=b"{}",
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"]["message"], "Model switch in progress")

        self.upstream_handler = lambda _: httpx.Response(
            500, headers={"Content-Type": "text/html"}, content=b"<html>internal traceback /srv/secret</html>",
        )
        sanitized = self.client.post(
            "/api/llamacpp/v1/chat/completions",
            headers={**self.proxy_only, "Authorization": f"Bearer {owner_key}", "Content-Type": "application/json"},
            content=b"{}",
        )
        self.assertEqual(sanitized.status_code, 502)
        self.assertNotIn("/srv/secret", sanitized.text)

    def test_update_classifier_treats_llm_api_as_portal_bundle(self):
        plan = changes_for(["scripts/llm_api.py"])
        self.assertEqual(plan, {"portal": True, "build": True, "controller": False,
                                "discord": False, "migration": False})


if __name__ == "__main__":
    unittest.main()
