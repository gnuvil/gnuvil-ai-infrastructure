"""Portal registration through the controller protocol, with no Docker or GPU."""
import asyncio
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_portal import web
from test_platform_state import POLICY, SPEC
from legacy_cpu import insert_cpu_service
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

    def test_strata_q4lp_lease_switch(self):
        from datetime import timedelta
        import os
        from unittest.mock import Mock
        from platform_builtin_gpu import BuiltinRuntime
        from platform_gpu_queue import GpuQueue
        from platform_state import timestamp, utcnow
        from test_platform_state import MEMBER

        store = self.dispatcher._get_store()
        gpu = Mock(COMPOSE=("docker", "compose"))
        gpu.active_containers.return_value = []
        folder = Path(self.tmp.name) / "state/strata-q4lp"
        folder.mkdir(parents=True)
        state = folder / "q4lp-state"
        state.write_text("off")
        mount = {"type": "bind", "source": str(folder), "target": "/data"}
        runtime = BuiltinRuntime(POLICY, Mock(), store, gpu, {"services": {"strata": {"mode": "service"}}},
                                 project="test", compose={"services": {"strata": {"volumes": [mount]}}})
        runtime.gpu_idle = Mock(return_value=True)
        runtime.start_delay = Mock(return_value=None)
        runtime._proof = Mock(return_value={"targets": {"strata": ["id"]}})
        self.dispatcher.gpu_runtime, self.dispatcher.gpu_enabled = runtime, True
        queue = GpuQueue(store, available=True, builtins=runtime.builtins)
        lease = queue.request(MEMBER, "builtin:strata", 30, visibility="members")
        url = "/platform/gpu-q4lp"
        page = "/platform/queue"
        admin = {**self.headers, "X-Authentik-Uid": "admin", "X-Authentik-Groups": "gnuvil-admins"}
        shared = {**self.headers, "X-Authentik-Uid": "friend"}
        with patch.dict(os.environ, GNUVIL_DATA_ROOT=self.tmp.name):
            gpu.run.side_effect = lambda command: self.assertEqual(state.read_text().strip(), "on")
            runtime.start({"builtin": "strata"})
            with store.transaction() as db:
                db.execute("UPDATE leases SET status='ready', expires_at=? WHERE id=?",
                           (timestamp(utcnow() + timedelta(minutes=10)), lease))
                db.execute("UPDATE builtin_gpu_leases SET workload='{}' WHERE lease_id=?", (lease,))
            owner = {**self.headers, "X-Authentik-Uid": MEMBER.uid}
            self.assertIn(url, self.client.get(page, headers=owner).text)
            self.assertNotIn(url, self.client.get(page, headers=shared).text)
            csrf = {"Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
            fields = {"lease_id": str(lease), "enabled": "off"}
            self.assertEqual(self.client.post(url, headers=owner, data=fields).status_code, 403)
            self.assertEqual(self.client.post(url, headers=shared | csrf, data=fields).status_code, 403)
            self.assertEqual(self.client.post(url, headers=owner | csrf, data=fields | {"enabled": "bad"}).status_code, 400)
            self.assertEqual(state.read_text().strip(), "on")
            result = self.client.post(url, headers=owner | csrf, data=fields)
            self.assertEqual(result.status_code, 200)
            self.assertIn('aria-checked="false"', result.text)
            self.assertEqual(state.read_text().strip(), "off")
            result = self.client.post(url, headers=admin | csrf, data=fields | {"enabled": "on"})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(state.read_text().strip(), "on")
            gpu.run.assert_called_once()
            with store.transaction() as db:
                db.execute("UPDATE leases SET expires_at=? WHERE id=?", (timestamp(utcnow()), lease))
            self.assertEqual(self.client.post(url, headers=admin | csrf, data=fields).status_code, 403)
            self.assertEqual(state.read_text().strip(), "on")
            mount["source"] = str(folder.parent / "strata")
            self.assertIsNone(runtime.q4lp_enabled())

    def test_shared_schedules_authorization_preview_and_actions(self):
        from datetime import datetime, timedelta
        from types import SimpleNamespace
        from platform_state import KST
        self.dispatcher.gpu_enabled = True
        self.dispatcher.gpu_runtime = SimpleNamespace(builtins={"studio": "Studio"})
        path = "/platform/admin/schedules"
        admin = {**self.headers, "X-Authentik-Uid": "admin", "X-Authentik-Groups": "gnuvil-admins"}
        self.assertEqual(self.client.get(path, headers=self.headers).status_code, 403)
        self.assertEqual(self.client.get(path, headers=admin).status_code, 200)
        self.assertEqual(self.client.post(path, headers=admin).status_code, 403)
        headers = {**admin, "Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        tomorrow = (datetime.now(KST).date() + timedelta(days=1)).isoformat()
        fields = dict(action="preview", name="저녁 <작업>", service_id="builtin:studio", mode="fixed",
                      minutes="60", minimum="15", marker="0", retries="0", start_day=tomorrow, end_day=tomorrow,
                      start_clock="01:00", end_clock="", cron="", exclusions="", **{f"d{n}": "on" for n in range(1, 8)})
        self.assertEqual(self.client.post(path, headers={**headers, **self.headers}, data=fields).status_code, 403)
        preview = self.client.post(path, headers=headers, data=fields)
        self.assertIn("다음 실행 미리보기", preview.text)
        self.assertIn(tomorrow + " 01:00", preview.text)
        saved = self.client.post(path, headers=headers, data=fields | {"action": "create"})
        self.assertIn("이번 회차 건너뛰기", saved.text)
        self.assertIn("저녁 &lt;작업&gt;", saved.text)
        self.assertEqual(self.client.post(path, headers=headers, data=fields | {"action": "create"}).status_code, 409)
        self.assertIn("동아리 공용", self.client.get("/platform/queue", headers=self.headers).text)
        self.assertIn("일정 등록", self.client.get("/platform/admin/audit", headers=admin).text)
        paused = self.client.post(path, headers=headers, data={"action": "pause", "id": "1"})
        self.assertIn("재개", paused.text)
        self.assertNotIn("이번 회차 건너뛰기", paused.text)

    def test_update_page_enforces_authentik_and_csrf_and_reads_persisted_job(self):
        from platform_update import Mailbox

        directory = Path(self.tmp.name) / "updates"
        directory.mkdir(mode=0o700)
        self.dispatcher.updater = Mailbox(directory)
        path = "/platform/admin/updates"
        admin = {**self.headers, "X-Authentik-Uid": "admin", "X-Authentik-Groups": "gnuvil-admins"}
        self.assertEqual(self.client.get(path, headers=self.headers).status_code, 403)
        self.assertEqual(self.client.get(path + "/status", headers=self.headers).status_code, 403)
        page = self.client.get(path, headers=admin)
        self.assertEqual(page.status_code, 200)
        self.assertIn("업데이트 확인", page.text)
        self.assertEqual(self.client.post(path, headers=admin, data={"operation": "check"}).status_code, 403)
        headers = {**admin, "Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        self.assertEqual(self.client.post(path, headers=headers, data={"operation": "check"}).status_code, 200)
        self.assertIn("실행기 대기", self.client.get(path + "/status", headers=admin).text)
        self.assertEqual(self.client.post(path, headers=headers, data={"operation": "check"}).status_code, 409)

    def test_gpu_preview_renders_hypothetical_slot_without_writing_a_lease(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace

        self.dispatcher.gpu_enabled = True
        self.dispatcher.gpu_runtime = SimpleNamespace(builtins={"studio": "Studio"})
        with patch("platform_gpu_queue.utcnow", return_value=datetime.now(timezone.utc)):
            response = self.client.get("/platform/gpu-preview?service=builtin:studio&minutes=60", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["preview"]["estimated_minutes"], 60)
        self.assertIn("slot-preview", response.json()["timeline"])
        with self.dispatcher._get_store().transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM leases").fetchone()[0], 0)
        self.client.get("/platform/queue", headers=self.headers)
        headers = {**self.headers, "Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        result = self.client.post("/platform/gpu-request", headers=headers, data={
            "id": "builtin:studio", "minutes": "60", "mode": "queue", "date": "", "scheduled_at": "",
            "duration_mode": "flexible", "minimum_minutes": "35",
        })
        self.assertEqual(result.status_code, 200)
        with self.dispatcher._get_store().transaction() as db:
            self.assertEqual(tuple(db.execute("SELECT duration_mode,minimum_minutes FROM leases").fetchone()), ("flexible", 35))

    def test_gap_finder_preview_and_post_keep_the_selected_window(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from platform_gpu_queue import GpuQueue
        from test_platform_state import MEMBER

        self.dispatcher.gpu_enabled = True
        self.dispatcher.gpu_runtime = SimpleNamespace(builtins={"studio": "Studio"})
        store = self.dispatcher._get_store()
        queue = GpuQueue(store, available=True, builtins=self.dispatcher.gpu_runtime.builtins)
        moment = datetime(2026, 12, 6, 7, tzinfo=timezone.utc)
        with patch("platform_gpu_queue.utcnow", return_value=moment):
            for hour in (17, 19, 22):
                queue.request(MEMBER, "builtin:studio", 60, scheduled_at=f"2026-12-06T{hour}:00")
            page = self.client.get("/platform/queue?service=builtin:studio", headers=self.headers)
            self.assertIn("선택한 빈 구간에서만 사용", page.text)
            available = self.client.get("/platform/gpu-availability?day=2026-12-06&minutes=60", headers=self.headers).json()
            self.assertEqual([s["start"][-5:] for s in available["slots"]], ["20:15", "20:30", "20:45", "23:15", "23:30", "23:45"])
            self.assertEqual(available["recommended"], "2026-12-06T20:15")
            gap = available["gaps"][1]
            value = gap["start"] + "|" + gap["end"]
            params = {"service": "builtin:studio", "duration_mode": "gap", "minutes": 60, "gap": value}
            preview = self.client.get("/platform/gpu-preview", params=params, headers=self.headers).json()
            self.assertEqual(preview["preview"]["estimated_minutes"], 35)
            headers = {**self.headers, "Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
            fields = dict(id="builtin:studio", minutes=60, mode="queue", date="2026-12-06", scheduled_at="",
                          visibility="private", accounts="", duration_mode="gap", gap=value)
            bad = self.client.post("/platform/gpu-request", headers=headers, data=dict(fields, gap="wrong"))
            self.assertEqual(bad.status_code, 400)
            result = self.client.post("/platform/gpu-request", headers=headers, data=fields)
            self.assertEqual(result.status_code, 200)
            self.assertIn("빈 구간만", result.text)
            with store.transaction() as db:
                row = db.execute("SELECT gap_start, gap_end FROM leases WHERE duration_mode='gap'").fetchone()
                self.assertEqual(tuple(row), (gap["start"], gap["end"]))

    def test_strata_continuous_extension_and_advance(self):
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        from platform_gpu_queue import GpuQueue
        from platform_state import timestamp
        from test_platform_state import MEMBER

        self.dispatcher.gpu_enabled = True
        self.dispatcher.gpu_runtime = SimpleNamespace(builtins={"strata": "Strata"}, gpu_idle=lambda: True)
        store = self.dispatcher._get_store()
        queue = GpuQueue(store, available=True, builtins={"strata": "Strata"})
        moment = datetime(2026, 12, 6, tzinfo=timezone.utc)
        owner = {**self.headers, "X-Authentik-Uid": MEMBER.uid}
        with patch("platform_gpu_queue.utcnow", return_value=moment), patch("platform_state.utcnow", return_value=moment):
            job = queue.request(MEMBER, "builtin:strata", 120)
            with store.transaction() as db:
                db.execute("UPDATE leases SET status='ready', started_at=?, expires_at=? WHERE id=?",
                           (timestamp(moment), timestamp(moment + timedelta(hours=2)), job))
            page = self.client.get("/platform/queue", headers=owner)
            self.assertIn("2시간 연장", page.text)
            headers = {**owner, "Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
            data = {"lease_id": str(job), "expected_extensions": "0", "units": "4"}
            response = self.client.post("/platform/gpu-extend", headers=headers, data=data)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("2시간 연장", response.text)
            self.assertEqual(self.client.post("/platform/gpu-extend", headers=headers, data=data).status_code, 400)
            with store.transaction() as db:
                row = db.execute("SELECT * FROM leases WHERE id=?", (job,)).fetchone()
                self.assertEqual(row["expires_at"], timestamp(moment + timedelta(hours=4)))
                self.assertEqual(row["status"], "ready")
                db.execute("UPDATE leases SET status='completed' WHERE id=?", (job,))
            booking = queue.request(MEMBER, "builtin:strata", 120, scheduled_at="2026-12-06T10:00")
            self.assertIn("지금부터 이어서 사용", self.client.get("/platform/queue", headers=owner).text)
            self.dispatcher.gpu_runtime.gpu_idle = lambda: False
            denied = self.client.post("/platform/gpu-advance", headers=headers, data={"lease_id": str(booking)})
            self.assertEqual(denied.status_code, 400)
            self.assertEqual(queue.snapshot(MEMBER)["reservations"][0]["scheduled_at"], timestamp(moment + timedelta(hours=1)))
            self.dispatcher.gpu_runtime.gpu_idle = lambda: True
            result = self.client.post("/platform/gpu-advance", headers=headers, data={"lease_id": str(booking)})
            self.assertEqual(result.status_code, 200)
            self.assertIn("예약을 앞당겼습니다", result.text)

    def test_reservation_request_and_conflict_use_same_portal_flow(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace

        self.dispatcher.gpu_enabled = True
        self.dispatcher.gpu_runtime = SimpleNamespace(builtins={"studio": "Studio"})
        moment = datetime(2026, 12, 6, tzinfo=timezone.utc)
        data = {"id": "builtin:studio", "minutes": "60", "mode": "reservation",
                "date": "2026-12-06", "scheduled_at": "2026-12-06T10:00"}
        with patch("platform_gpu_queue.utcnow", return_value=moment):
            page = self.client.get("/platform/queue", headers=self.headers)
            self.assertIn("시간 지정 예약", page.text)
            slots = self.client.get("/platform/gpu-availability?day=2026-12-06&minutes=60", headers=self.headers).json()
            self.assertIn(data["scheduled_at"], [slot["start"] for slot in slots["slots"]])
            headers = {**self.headers, "Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
            booked = self.client.post("/platform/gpu-request", headers=headers, data=data)
            self.assertEqual(booked.status_code, 200)
            self.assertIn("예약 확정", booked.text)
            self.assertIn("예약 취소", booked.text)
            conflict = self.client.post("/platform/gpu-request", headers=headers, data=data)
            self.assertEqual(conflict.status_code, 400)
            self.assertIn("GPU 반환 여유 시간과 겹칩니다", conflict.text)

    def test_gravatar_requires_trusted_identity_and_valid_single_email(self):
        email = 'Member@Example.org'
        digest = hashlib.sha256(email.lower().encode()).hexdigest()
        expected = f'https://0.gravatar.com/avatar/{digest}?s=72&amp;d=404&amp;r=g'
        headers = {**self.headers, 'X-Authentik-Email': email}
        page = self.client.get('/', headers=headers)
        self.assertIn(expected, page.text)
        self.assertNotIn(email, page.text)
        self.assertIn('https://0.gravatar.com', page.headers['content-security-policy'])
        forged = self.client.get('/', headers={**headers, 'X-Platform-Identity-Token': 'invalid'})
        self.assertNotIn('gravatar.com/avatar/', forged.text)
        malformed = self.client.get('/', headers={**headers, 'X-Authentik-Email': 'bad@'})
        self.assertNotIn('gravatar.com/avatar/', malformed.text)
        repeated = list(headers.items()) + [('X-Authentik-Email', 'other@example.org')]
        self.assertNotIn('gravatar.com/avatar/', self.client.get('/', headers=repeated).text)
        self.assertIn('avatar-preference', self.client.get('/platform/settings', headers=headers).text)

    def test_storage_status_checks_service_ownership_before_access(self):
        from test_platform_state import ADMIN, MEMBER, SPEC
        store = self.dispatcher._get_store()
        store.register(MEMBER, SPEC)
        store.decide(ADMIN, SPEC["id"], True)
        path = f"/platform/storage/{SPEC['id']}"
        with patch("platform_member_storage.configured_member_storage") as configure:
            other = {**self.headers, "X-Authentik-Uid": "other"}
            self.assertEqual(self.client.get(path, headers=other).status_code, 403)
            configure.assert_not_called()
            configure.return_value.usage.return_value = {
                "limit_mib": 128, "capacity_bytes": 128 * 1048576,
                "used_bytes": 80 * 1048576, "available_bytes": 32 * 1048576,
            }
            owner = self.client.get(path, headers={**self.headers, "X-Authentik-Uid": MEMBER.uid})
            self.assertEqual(owner.status_code, 200)
            self.assertIn("영구 저장소", owner.text)
            self.assertIn("32.0 MiB", owner.text)
            self.assertNotIn("/srv/ai-data", owner.text)
            configure.return_value.usage.assert_called_once_with(SPEC["id"])

    def test_gateway_requires_both_proxy_secret_and_member_assertion(self):
        from unittest.mock import Mock
        runtime = Mock()
        runtime.web_services = {"member-app"}
        runtime.web_route.return_value = "172.20.0.2:7860"
        self.dispatcher.gpu_runtime = runtime
        self.dispatcher.gpu_enabled = True
        path = "/internal/member-web-route"
        request = {**self.headers, "X-Member-Service": "member-app"}
        with patch.object(platform_ui, "MEMBER_ROUTE_TOKEN", "g" * 48):
            self.assertEqual(self.client.get(path, headers=request).status_code, 403)
            runtime.web_route.assert_not_called()
            request["X-Member-Route-Token"] = "g" * 48
            self.assertEqual(self.client.get(path, headers={**request, "X-Platform-Identity-Token": "forged"}).status_code, 403)
            self.assertEqual(self.client.get(path, headers={**request, "X-Member-Service": "unlisted"}).status_code, 403)
            runtime.web_route.assert_not_called()
            reply = self.client.get(path, headers=request)
            self.assertEqual(reply.status_code, 204)
            self.assertEqual(reply.headers["X-Gnuvil-Upstream"], "172.20.0.2:7860")
            runtime.web_route.assert_called_once()
            self.dispatcher.gpu_enabled = False
            self.assertEqual(self.client.get(path, headers=request).status_code, 403)

    def test_builtin_gateway_fails_closed_without_current_worker(self):
        from unittest.mock import Mock
        self.dispatcher.gpu_runtime = Mock()
        path = "/internal/builtin-gpu-access"
        request = {**self.headers, "X-Member-Service": "studio", "X-Member-Route-Token": "g" * 48}
        with patch.object(platform_ui, "MEMBER_ROUTE_TOKEN", "g" * 48):
            self.assertEqual(self.client.get(path, headers=request).status_code, 403)
            self.dispatcher.gpu_enabled = True
            self.assertEqual(self.client.get(path, headers={**request, "X-Member-Route-Token": "wrong"}).status_code, 403)
            self.assertEqual(self.client.get(path, headers={**request, "X-Platform-Identity-Token": "forged"}).status_code, 403)
            self.dispatcher.gpu_runtime.authorize_access.assert_not_called()
            self.assertEqual(self.client.get(path, headers=request).status_code, 204)
            self.dispatcher.gpu_runtime.authorize_access.assert_called_once()

    def test_llamacpp_sharing_from_request_to_gateway(self):
        from datetime import timedelta
        import json
        from unittest.mock import Mock

        from platform_builtin_gpu import BuiltinRuntime
        from platform_state import timestamp, utcnow

        store = self.dispatcher._get_store()
        runtime = BuiltinRuntime(POLICY, Mock(), store, Mock(), {"services": {"llamacpp": {}}},
                                 project="test", compose={})
        proof = {"gpu": "test", "targets": {"llamacpp": ["id"]}}
        runtime._proof = Mock(return_value=proof)
        self.dispatcher.gpu_runtime, self.dispatcher.gpu_enabled = runtime, True
        request_form = {"id": "builtin:llamacpp", "minutes": "60", "visibility": "accounts", "accounts": "friend"}
        page = self.client.get("/platform/queue", headers=self.headers)
        self.assertIn('<option value="private" selected>비공개</option>', page.text)
        self.assertNotIn('<option value="public"', page.text)
        self.assertIn('<option value="builtin:llamacpp" data-shareable', page.text)
        headers = {**self.headers, "Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        self.assertEqual(self.client.post("/platform/gpu-request", headers=headers,
                                          data={**request_form, "visibility": "public"}).status_code, 400)
        self.assertEqual(self.client.post("/platform/gpu-request", headers=headers, data=request_form).status_code, 200)
        with store.transaction() as db:
            lease = db.execute("SELECT id, visibility, shared_uids FROM leases").fetchone()
            self.assertEqual((lease["visibility"], json.loads(lease["shared_uids"])), ("accounts", ["friend"]))
            db.execute("UPDATE leases SET status='ready', expires_at=? WHERE id=?",
                       (timestamp(utcnow() + timedelta(minutes=5)), lease["id"]))
            db.execute("UPDATE builtin_gpu_leases SET workload=? WHERE lease_id=?", (json.dumps(proof), lease["id"]))

        path = "/internal/builtin-gpu-access"
        gateway = {"X-Portal-Token": "a" * 48, "X-Platform-Identity-Token": TOKEN,
                   "X-Member-Service": "llamacpp", "X-Member-Route-Token": "g" * 48}
        friend = {**gateway, "X-Authentik-Uid": "friend"}
        member = {**gateway, "X-Authentik-Uid": "another", "X-Authentik-Groups": "gnuvil-members"}
        sharing = "/platform/gpu-sharing"
        with patch.object(platform_ui, "MEMBER_ROUTE_TOKEN", "g" * 48):
            self.assertEqual(self.client.get(path, headers=friend).status_code, 204)
            self.assertEqual(self.client.get(path, headers=member).status_code, 403)
            self.assertEqual(self.client.get(path, headers=gateway).status_code, 403)
            self.assertEqual(self.client.get(path, headers={**member, "X-Authentik-Uid": ""}).status_code, 403)
            self.assertEqual(self.client.get(path, headers={**friend, "X-Platform-Identity-Token": "forged"}).status_code, 403)
            # The same account, with or without a group assertion, cannot reach management endpoints.
            for identity in (friend, {**friend, "X-Authentik-Groups": "external"}):
                for url in ("/platform/queue", "/platform/admin", "/models/manage", "/models"):
                    self.assertEqual(self.client.get(url, headers=identity).status_code, 403)
                csrf = {"Origin": headers["Origin"], "X-CSRF-Token": headers["X-CSRF-Token"]}
                self.assertEqual(self.client.post("/models/delete", headers={**identity, **csrf},
                                                  json={"name": "example.gguf", "confirm": True}).status_code, 403)
                self.assertEqual(self.client.post(sharing, headers={**identity, **csrf}, data=request_form).status_code, 403)
            fields = {"lease_id": str(lease["id"]), "visibility": "members", "accounts": ""}
            self.assertEqual(self.client.post(sharing, headers={**headers, "X-Authentik-Uid": "another"},
                                              data=fields).status_code, 403)
            self.assertEqual(self.client.post(sharing, headers=headers, data=fields).status_code, 200)
            self.assertEqual(self.client.get(path, headers=member).status_code, 204)
            self.assertEqual(self.client.get(path, headers=friend).status_code, 403)

            self.assertEqual(self.client.post(sharing, headers=headers,
                                              data={**fields, "visibility": "public"}).status_code, 400)
            self.assertEqual(self.client.get(path, headers=member).status_code, 204)
            fields["visibility"] = "private"
            self.assertEqual(self.client.post(sharing, headers=headers, data=fields).status_code, 200)
            self.assertEqual(self.client.get(path, headers=member).status_code, 403)
            self.assertEqual(self.client.get(path, headers={**gateway, **self.headers}).status_code, 204)

    def test_queue_log_button_links_to_the_dedicated_log_page(self):
        import json
        from datetime import timedelta
        from unittest.mock import Mock

        from platform_builtin_gpu import BuiltinRuntime
        from platform_state import timestamp, utcnow

        store = self.dispatcher._get_store()
        runtime = BuiltinRuntime(POLICY, Mock(), store, Mock(), {"services": {"llamacpp": {}}},
                                 project="test", compose={})
        proof = {"gpu": "test", "targets": {"llamacpp": ["id"]}}
        runtime._proof = Mock(return_value=proof)
        self.dispatcher.gpu_runtime, self.dispatcher.gpu_enabled = runtime, True
        self.client.get("/platform/queue", headers=self.headers)
        headers = {**self.headers, "Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        self.assertEqual(self.client.post("/platform/gpu-request", headers=headers,
                                          data={"id": "builtin:llamacpp", "minutes": "60"}).status_code, 200)
        with store.transaction() as db:
            lease = db.execute("SELECT id FROM leases").fetchone()
            db.execute("UPDATE leases SET status='ready', expires_at=? WHERE id=?",
                       (timestamp(utcnow() + timedelta(minutes=5)), lease["id"]))
            db.execute("UPDATE builtin_gpu_leases SET workload=? WHERE lease_id=?", (json.dumps(proof), lease["id"]))
        page = self.client.get("/platform/queue", headers=self.headers)
        self.assertIn(f'/platform/gpu-logs/{lease["id"]}?from=queue', page.text)
        self.assertNotIn('action="/platform/gpu-logs"', page.text)

        history = self.client.get("/platform/jobs?gpu_from=2000-01-01", headers=self.headers)
        self.assertEqual(history.status_code, 200)
        self.assertIn('aria-controls="job-range" aria-expanded="true"', history.text)
        self.assertIn('name="gpu_from" type="date" value="2000-01-01"', history.text)
        self.assertIn(f'data-key="job-{lease["id"]}"', history.text)
        self.assertIn(f'/platform/gpu-logs/{lease["id"]}?from=jobs', history.text)
        self.assertNotIn('/platform/gpu-cleanup', history.text)

    def test_local_image_selection_and_registration(self):
        image = 'sha256:' + 'f' * 64
        self.dispatcher.image_lister = lambda: {'ids': [image], 'truncated': False}
        page = self.client.get('/platform/new', headers=self.headers)
        self.assertIn('load-local-images', page.text)
        listing = self.client.get('/platform/local-images', headers=self.headers)
        self.assertEqual(listing.json()['ids'], [image])
        self.assertEqual(listing.headers['cache-control'], 'no-store')
        self.assertEqual(self.client.get('/platform/local-images', headers={**self.headers, 'X-Authentik-Groups': 'other'}).status_code, 403)
        headers = {**self.headers, 'Origin': web.SETTINGS['public_origin'], 'X-CSRF-Token': self.client.cookies.get(web.COOKIE)}
        data = {'name': SPEC['name'], 'image': image, 'mode': 'job', 'port': ''}
        review = self.client.post('/platform/review', headers=headers, data=data)
        self.assertEqual(review.status_code, 200)
        self.assertIn(image, review.text)
        submitted = self.client.post('/platform/register', headers=headers, data={**data, 'id': 'local-job'})
        self.assertEqual(submitted.status_code, 200)
        self.assertIn('승인 대기', submitted.text)

    def test_notification_preferences_save_and_remain_private(self):
        page = self.client.get('/platform/settings', headers=self.headers)
        self.assertIn('Bot이 활성화되면', page.text)
        headers = {**self.headers, 'Origin': web.SETTINGS['public_origin'], 'X-CSRF-Token': self.client.cookies.get(web.COOKIE)}
        response = self.client.post('/platform/notification-settings', headers=headers, data={'lease_events': 'yes'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="lease_events" value="yes" checked', response.text)
        other = self.client.get('/platform/settings', headers={**self.headers, 'X-Authentik-Uid': 'other'})
        self.assertNotIn('name="lease_events" value="yes" checked', other.text)
        self.assertEqual(self.client.post('/platform/notification-settings', headers=headers, data={'owner_uid': 'other'}).status_code, 400)
        self.assertEqual(self.client.post('/platform/notification-settings', headers=headers, data={'job_events': 'yes'}).status_code, 400)
        self.assertNotIn('job_events', page.text)

    def test_test_notification_status_is_visible_only_to_requester(self):
        store = self.dispatcher._get_store()
        with store.transaction() as db:
            db.execute("""INSERT INTO discord_outbox(owner_uid,category,object_id,event,delivered_at,last_error)
                          VALUES ('member','test',0,'test','2026-01-01T00:00:00Z','delivery_abandoned')""")
        owner = self.client.get("/platform/settings", headers=self.headers)
        self.assertIn("최근 테스트 알림 · 발송 실패", owner.text)
        other = self.client.get("/platform/settings", headers={**self.headers, "X-Authentik-Uid": "other"})
        self.assertNotIn("최근 테스트 알림", other.text)

    def test_discord_notification_history_is_private_and_bounded(self):
        store = self.dispatcher._get_store()
        with store.transaction() as db:
            db.executemany("""INSERT INTO discord_outbox(owner_uid,category,object_id,event,delivered_at,last_error)
                              VALUES ('member','lease',?,'ready',?,?)""",
                           [(number, None, None) for number in range(1000, 1011)] +
                           [(1011, "2026-01-01T00:00:00Z", "delivery_abandoned")])
        member = self.client.get("/platform/settings", headers=self.headers)
        self.assertIn("최근 Discord 알림", member.text)
        self.assertEqual(member.text.count("GPU 사용권이 준비되었습니다"), 10)
        self.assertIn("번호 1011", member.text)
        self.assertIn("발송 실패", member.text)
        self.assertIn("발송 대기", member.text)
        self.assertNotIn("delivery_abandoned", member.text)
        self.assertNotIn("번호 1001", member.text)

        admin = self.client.get("/platform/settings", headers={
            **self.headers, "X-Authentik-Uid": "operator", "X-Authentik-Groups": "gnuvil-admins",
        })
        self.assertNotIn("번호 1011", admin.text)

    def test_discord_link_through_bound_browser_and_unlink(self):
        from urllib.parse import parse_qs, urlsplit
        from test_platform_discord import FakeOAuth
        self.dispatcher.discord_oauth = FakeOAuth()
        self.client.get('/platform/settings', headers=self.headers)
        headers = {**self.headers, 'Origin': web.SETTINGS['public_origin'], 'X-CSRF-Token': self.client.cookies.get(web.COOKIE), 'Content-Type': 'application/x-www-form-urlencoded'}
        begin = self.client.post('/platform/discord/begin', headers=headers, data={})
        self.assertEqual(begin.status_code, 200)
        self.assertNotIn('browser', begin.json())
        state = parse_qs(urlsplit(begin.json()['url']).query)['state'][0]
        callback = self.client.get('/platform/discord/callback', headers=self.headers,
                                   params={'state': state, 'code': 'validcode', 'iss': 'https://discord.com'}, follow_redirects=False)
        self.assertEqual(callback.status_code, 303)
        self.assertEqual(callback.headers['referrer-policy'], 'no-referrer')
        self.assertIn('sample-user', self.client.get('/platform/settings', headers=self.headers).text)
        self.assertEqual(self.client.post('/platform/discord/unlink', headers=headers, data={}).status_code, 200)
        self.assertNotIn('sample-user', self.client.get('/platform/settings', headers=self.headers).text)

    def test_invalid_discord_callback_redirects_without_secret_parameters(self):
        callback = self.client.get("/platform/discord/callback", headers=self.headers,
                                   params={"code": "fake-sensitive-code", "state": "fake-state"},
                                   follow_redirects=False)
        self.assertEqual(callback.status_code, 303)
        self.assertEqual(callback.headers["location"], "/platform/settings?discord=restart")
        self.assertEqual(callback.headers["cache-control"], "no-store")
        self.assertEqual(callback.headers["referrer-policy"], "no-referrer")
        self.assertNotIn("fake-sensitive-code", callback.text)
        settings = self.client.get(callback.headers["location"], headers=self.headers)
        self.assertIn("Discord 연결을 완료하지 못했습니다", settings.text)

    def test_member_registration_and_admin_approval(self):
        self.assertEqual(self.client.get("/platform", headers=self.headers).status_code, 200)
        headers = {**self.headers, "Origin": web.SETTINGS["public_origin"],
                   "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        data = {"name": SPEC["name"], "description": "demo", "image": SPEC["image"],
                "mode": "service", "port": "7860", "cpus": "", "memory_mib": "", "pids": ""}
        self.assertEqual(self.client.post("/platform/review", headers=self.headers, data=data).status_code, 403)
        review = self.client.post("/platform/review", headers=headers, data=data)
        self.assertEqual(review.status_code, 200)
        self.assertIn("신청 내용을 확인", review.text)
        self.assertEqual(self.client.post("/platform/review", headers=headers, data={**data, "gpu": "no"}).status_code, 400)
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

    def test_image_update_requires_review_and_admin_approval(self):
        self.client.get("/platform", headers=self.headers)
        headers = {**self.headers, "Origin": web.SETTINGS["public_origin"],
                   "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        data = {"id": "member-app", "name": SPEC["name"], "description": "demo", "image": SPEC["image"],
                "mode": "service", "port": "7860"}
        self.assertEqual(self.client.post("/platform/register", headers=headers, data=data).status_code, 200)
        admin = {**headers, "X-Authentik-Uid": "admin", "X-Authentik-Groups": "gnuvil-admins"}
        self.assertEqual(self.client.post("/platform/decision", headers=admin, data={"id": "member-app", "decision": "approve"}).status_code, 200)
        new_image = "ghcr.io/gnuvil/example:2.0@sha256:" + "b" * 64
        response = self.client.post("/platform/update-image", headers=headers, data={"id": "member-app", "image": new_image})
        self.assertEqual(response.status_code, 200)
        self.assertIn("관리자 승인 전까지 기존 승인 버전이 유지", response.text)
        page = self.client.get("/platform/admin", headers=admin)
        self.assertIn(new_image, page.text)
        self.assertIn(SPEC["image"], page.text)
        with self.dispatcher._store.connect() as db:
            revision = db.execute("SELECT id FROM service_revisions WHERE status='pending'").fetchone()[0]
        decision = {"revision": str(revision), "decision": "approve"}
        self.assertEqual(self.client.post("/platform/decision-image", headers=headers, data=decision).status_code, 403)
        response = self.client.post("/platform/decision-image", headers=admin, data=decision)
        self.assertEqual(response.status_code, 200)
        self.assertIn("실제 배포는 이루어지지 않았습니다", response.text)
        self.assertIn(new_image, self.client.get("/platform", headers=headers).text)

    def test_registered_image_inspection_shows_unverified_hardware(self):
        from test_platform_image import metadata
        self.dispatcher.inspector = lambda image: metadata()
        self.client.get("/platform", headers=self.headers)
        headers = {**self.headers, "Origin": web.SETTINGS["public_origin"],
                   "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        data = {"id": "member-app", "name": SPEC["name"], "image": SPEC["image"],
                "mode": "service", "port": "7860"}
        self.client.post("/platform/register", headers=headers, data=data)
        response = self.client.post("/platform/inspect-image", headers=headers, data={"revision": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("로컬 이미지 검사 결과", response.text)
        self.assertIn("이 검사만으로 작업 실행이 승인되지는 않습니다", response.text)
        self.assertIn("7860/tcp", response.text)
        self.assertNotIn("must-not-be-returned", response.text)
        other = {**headers, "X-Authentik-Uid": "other"}
        self.assertEqual(self.client.post("/platform/inspect-image", headers=other, data={"revision": "1"}).status_code, 403)

    def test_retired_cpu_registration_offers_only_deletion(self):
        store = self.dispatcher._get_store()
        insert_cpu_service(store, owner="member")
        page = self.client.get("/platform", headers=self.headers)
        self.assertIn("CPU 전용 서비스 지원이 종료되었습니다", page.text)
        self.assertIn('action="/platform/delete-request"', page.text)
        for action in ("update-image", "update-settings", "cpu-submit", "preview-web", "member-web", "gpu-attest"):
            self.assertNotIn(action, page.text)
        headers = {**self.headers, "Origin": web.SETTINGS["public_origin"],
                   "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        for path in ("/platform/cpu-submit", "/platform/preview-cpu", "/platform/cpu-attest", "/platform/member-web/old-cpu"):
            with self.subTest(retired=path):
                self.assertEqual(self.client.post(path, headers=headers, data={}).status_code, 404)
        self.assertNotIn("이전 CPU 서비스", self.client.get("/services", headers=self.headers).text)

    def test_duplicate_identity_headers_are_denied(self):
        headers = list(self.headers.items()) + [("X-Authentik-Groups", "gnuvil-admins")]
        self.assertEqual(self.client.get("/platform", headers=headers).status_code, 403)

    def test_owner_requests_deletion_admin_approves_and_history_remains(self):
        self.client.get('/platform', headers=self.headers)
        headers = {**self.headers, 'Origin': web.SETTINGS['public_origin'], 'X-CSRF-Token': self.client.cookies.get(web.COOKIE)}
        data = {'id': 'member-app', 'name': '테스트 서비스', 'image': SPEC['image'], 'mode': 'service', 'port': '7860'}
        self.client.post('/platform/register', headers=headers, data=data)
        admin = {**headers, 'X-Authentik-Uid': 'admin', 'X-Authentik-Groups': 'gnuvil-admins'}
        self.client.post('/platform/decision', headers=admin, data={'id': 'member-app', 'decision': 'approve'})
        other = {**headers, 'X-Authentik-Uid': 'other'}
        request = {'id': 'member-app', 'reason': '<script>reason</script>'}
        self.assertEqual(self.client.post('/platform/delete-request', headers=other, data=request).status_code, 403)
        response = self.client.post('/platform/delete-request', headers=headers, data=request)
        self.assertIn('삭제 요청 검토 중', response.text)
        self.assertIn('&lt;script&gt;reason&lt;/script&gt;', response.text)
        self.assertNotIn('<script>reason</script>', response.text)
        decision = {'request_id': '1', 'decision': 'approve'}
        self.assertEqual(self.client.post('/platform/delete-decide', headers=headers, data=decision).status_code, 403)
        self.assertIn('삭제 승인', self.client.get('/platform/admin', headers=admin).text)
        response = self.client.post('/platform/delete-decide', headers=admin, data=decision)
        self.assertEqual(response.status_code, 200)
        self.assertIn('서비스 삭제 처리 이력', response.text)
        self.assertNotIn('테스트 서비스', self.client.get('/platform', headers=headers).text)
        self.assertNotIn('테스트 서비스', self.client.get('/services', headers=other).text)
        self.assertEqual(self.client.get('/services/member/member-app', headers=other).status_code, 404)

    def test_settings_update_requires_owner_and_admin_review(self):
        self.client.get('/platform', headers=self.headers)
        headers = {**self.headers, 'Origin': web.SETTINGS['public_origin'], 'X-CSRF-Token': self.client.cookies.get(web.COOKIE)}
        data = {'id': 'member-app', 'name': '테스트 서비스', 'image': SPEC['image'], 'mode': 'job', 'port': ''}
        self.client.post('/platform/register', headers=headers, data=data)
        admin = {**headers, 'X-Authentik-Uid': 'admin', 'X-Authentik-Groups': 'gnuvil-admins'}
        self.client.post('/platform/decision', headers=admin, data={'id': 'member-app', 'decision': 'approve'})
        changes = {'id': 'member-app', 'name': '테스트 서비스', 'description': '새 설명', 'cpus': '2', 'memory_mib': '2048', 'pids': '128', 'environment': 'LOG_LEVEL=info\nMODE=demo'}
        other = {**headers, 'X-Authentik-Uid': 'other'}
        self.assertEqual(self.client.post('/platform/update-settings', headers=other, data=changes).status_code, 403)
        invalid = {**changes, 'environment': 'DUP=a\nDUP=b'}
        self.assertEqual(self.client.post('/platform/update-settings', headers=headers, data=invalid).status_code, 400)
        response = self.client.post('/platform/update-settings', headers=headers, data=changes)
        self.assertEqual(response.status_code, 200)
        self.assertIn('운영진 승인 전에는 기존 설정이 유지', response.text)
        review = self.client.get('/platform/admin', headers=admin)
        self.assertIn('요청한 변경 내용', review.text)
        self.assertIn('LOG_LEVEL', review.text)
        self.assertIn('2048', review.text)
        self.assertEqual(self.client.post('/platform/decision-image', headers=headers, data={'revision':'2', 'decision':'approve'}).status_code, 403)
        self.assertEqual(self.client.post('/platform/decision-image', headers=admin, data={'revision':'2', 'decision':'approve'}).status_code, 200)
        updated = self.client.get('/platform', headers=headers)
        self.assertIn('새 설명', updated.text)
        self.assertIn('LOG_LEVEL=info', updated.text)

    def test_admin_audit_shows_decisions_without_private_specs(self):
        from test_platform_state import ADMIN, MEMBER, SPEC
        store = self.dispatcher._get_store()
        store.register(MEMBER, SPEC)
        store.decide(ADMIN, SPEC["id"], True)
        path = "/platform/admin/audit"
        self.assertEqual(self.client.get(path, headers=self.headers).status_code, 403)
        admin = {**self.headers, "X-Authentik-Uid": ADMIN.uid, "X-Authentik-Groups": "gnuvil-admins"}
        page = self.client.get(path, headers=admin)
        self.assertEqual(page.status_code, 200)
        self.assertIn("서비스 설정 심사", page.text)
        self.assertIn(SPEC["id"], page.text)
        self.assertIn(ADMIN.uid, page.text)
        self.assertNotIn(SPEC["image"], page.text)

    def test_pages_and_admin_navigation_require_exact_role(self):
        member = self.client.get('/platform', headers=self.headers)
        self.assertIn('href="/platform/new"', member.text)
        self.assertNotIn('href="/platform/admin"', member.text)
        self.assertNotIn('name="image"', member.text)
        self.assertIn('name="image"', self.client.get('/platform/new', headers=self.headers).text)
        self.assertEqual(self.client.get('/platform/admin', headers=self.headers).status_code, 403)
        admin = {**self.headers, 'X-Authentik-Uid': 'admin', 'X-Authentik-Groups': 'gnuvil-admins'}
        page = self.client.get('/platform/admin', headers=admin)
        self.assertEqual(page.status_code, 200)
        self.assertIn('href="/platform/admin" aria-current="page"', page.text)
        for path in ('/platform/queue', '/platform/jobs', '/platform/settings'):
            self.assertEqual(self.client.get(path, headers=self.headers).status_code, 200)
        self.assertEqual(self.client.get('/platform/jobs?page=0', headers=self.headers).status_code, 400)
        self.assertEqual(self.client.get('/platform/jobs?status=invalid', headers=self.headers).status_code, 400)
        self.assertEqual(self.client.get('/platform/jobs?gpu_page=0', headers=self.headers).status_code, 400)
        self.assertEqual(self.client.get('/platform/jobs?gpu_status=running', headers=self.headers).status_code, 400)
        filtered = self.client.get('/platform/jobs?gpu_status=ready&gpu_service=llama', headers=self.headers)
        self.assertEqual(filtered.status_code, 200)
        self.assertIn('name="gpu_service" value="llama"', filtered.text)
        self.assertIn('GPU 작업 이력', self.client.get('/platform/jobs', headers=self.headers).text)

    def test_gpu_queue_requests_and_cancellation_with_mock_scheduler(self):
        disabled = self.client.get('/platform/queue', headers=self.headers)
        self.assertIn('실행기가 연결되지 않았습니다', disabled.text)
        self.assertNotIn('대기열에 요청', disabled.text)
        headers = {**self.headers, 'Origin': web.SETTINGS['public_origin'], 'X-CSRF-Token': self.client.cookies.get(web.COOKIE)}
        data = {'id': 'member-gpu', 'name': '샘플 GPU', 'image': SPEC['image'], 'mode': 'job', 'port': ''}
        self.client.post('/platform/register', headers=headers, data=data)
        admin = {**headers, 'X-Authentik-Uid': 'admin', 'X-Authentik-Groups': 'gnuvil-admins'}
        self.client.post('/platform/decision', headers=admin, data={'id': 'member-gpu', 'decision': 'approve'})
        self.dispatcher.gpu_enabled = True
        page = self.client.get('/platform/queue', headers=self.headers)
        self.assertIn('호환성 검증이 완료된 GPU 서비스가 없습니다', page.text)
        detail = self.client.get('/services/member/member-gpu', headers=self.headers)
        self.assertNotIn('?service=member-gpu', detail.text)
        evidence = {'revision': '1', 'cpu_evidence': 'Ivy Bridge AVX dependencies reviewed', 'gpu_evidence': 'V100 sm_70 CUDA support verified'}
        self.assertEqual(self.client.post('/platform/gpu-attest', headers=headers, data=evidence).status_code, 403)
        self.assertEqual(self.client.post('/platform/gpu-attest', headers=admin, data=evidence).status_code, 200)
        page = self.client.get('/platform/queue', headers=self.headers)
        self.assertIn('샘플 GPU', page.text)
        detail = self.client.get('/services/member/member-gpu', headers=self.headers)
        self.assertIn('/platform/queue?service=member-gpu#gpu-request', detail.text)
        selected = self.client.get('/platform/queue?service=member-gpu', headers=self.headers)
        self.assertIn('<option value="member-gpu" data-shareable selected>', selected.text)
        self.assertIn('대기 중인 요청이 없습니다', selected.text)
        unknown = self.client.get('/platform/queue?service=missing', headers=self.headers)
        self.assertIn('지정한 서비스에 현재 사용권을 요청할 수 없습니다', unknown.text)
        self.assertNotIn('<option value="member-gpu" selected>', unknown.text)
        response = self.client.post('/platform/gpu-request', headers=headers, data={'id': 'member-gpu', 'minutes': '60'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('대기열에 등록했습니다', response.text)
        self.assertIn('내 요청', response.text)
        self.assertIn('예상 시작 미정', response.text)
        other = {**headers, 'X-Authentik-Uid': 'other'}
        self.assertEqual(self.client.post('/platform/gpu-cancel', headers=other, data={'lease_id': '1'}).status_code, 403)
        self.assertEqual(self.client.post('/platform/gpu-cancel', headers=headers, data={'lease_id': '1'}).status_code, 200)
        self.assertIn('대기 중인 요청이 없습니다', self.client.get('/platform/queue', headers=self.headers).text)

    def test_catalog_and_service_details_show_only_approved(self):
        self.client.get('/platform', headers=self.headers)
        headers = {**self.headers, 'Origin': web.SETTINGS['public_origin'], 'X-CSRF-Token': self.client.cookies.get(web.COOKIE)}
        data = {'id': 'member-app', 'name': '테스트 서비스', 'image': SPEC['image'], 'mode': 'service', 'port': '7860'}
        self.client.post('/platform/register', headers=headers, data=data)
        other = {**headers, 'X-Authentik-Uid': 'other'}
        self.assertNotIn('테스트 서비스', self.client.get('/services', headers=other).text)
        admin = {**headers, 'X-Authentik-Uid': 'admin', 'X-Authentik-Groups': 'gnuvil-admins'}
        self.client.post('/platform/decision', headers=admin, data={'id': 'member-app', 'decision': 'approve'})
        page = self.client.get('/services', headers=other)
        self.assertIn('테스트 서비스', page.text)
        self.assertIn('href="/services/member/member-app"', page.text)
        self.assertEqual(self.client.get('/services/member/member-app', headers=other).status_code, 200)
        from unittest.mock import Mock
        self.dispatcher.gpu_runtime = Mock(web_services={"member-app"})
        self.dispatcher.gpu_runtime.web_route.return_value = "172.20.0.2:7860"
        self.dispatcher.gpu_enabled = True
        with patch.object(platform_ui, "MEMBER_DOMAIN", "apps.example.com"):
            detail = self.client.get('/services/member/member-app', headers=other)
            self.assertIn("https://member-member-app.apps.example.com", detail.text)
            self.assertNotIn("172.20.0.2", detail.text)
            self.dispatcher.gpu_runtime.web_route.side_effect = PermissionError
            restricted = self.client.get('/services/member/member-app', headers=other)
            self.assertNotIn("https://member-member-app.apps.example.com", restricted.text)
        self.assertEqual(self.client.get('/services/member/missing', headers=other).status_code, 404)
        self.assertEqual(self.client.get('/services/gpu-smoke', headers=other).status_code, 200)

    def test_secret_and_exact_group_required(self):
        with patch.object(platform_ui, "SECRET", ""):
            self.assertEqual(self.client.get("/platform", headers=self.headers).status_code, 403)
        for groups in ("gnuvil-members-extra", "gnuvil-admins-extra", ""):
            self.assertEqual(self.client.get("/platform", headers={**self.headers, "X-Authentik-Groups": groups}).status_code, 403)


class LeaseTimelineTests(unittest.TestCase):
    """The reservation board names who asked for what and when the GPU frees up."""
    NOW = platform_ui.datetime(2026, 12, 6, 7, 0, tzinfo=platform_ui.timezone.utc)
    RESULT = {"ok": True, "available": True, "truncated": False,
              "active": {"id": 1, "status": "ready", "service_name": "ComfyUI", "own": False, "holder_name": "완두콩",
                         "requested_minutes": 120, "started_at": "2026-12-06T07:00:00+00:00", "expires_at": "2026-12-06T09:00:00+00:00"},
              "waiting": [{"id": 2, "service_name": "llama.cpp", "own": True, "holder_name": "김그누", "requested_minutes": 60,
                           "estimated_start_at": "2026-12-06T09:00:00+00:00"},
                          {"id": 3, "service_name": "Whisper", "own": False, "holder_name": None, "requested_minutes": 30,
                           "estimated_start_at": None}]}

    def test_segments_use_estimates_and_leave_unknown_waits_unplaced(self):
        view = platform_ui.lease_view(self.RESULT, self.NOW)
        active, mine = view["slots"]
        self.assertEqual((active["kind"], active["name"], active["who"], active["end"].isoformat()),
                         ("active", "ComfyUI", "완두콩", "2026-12-06T09:00:00+00:00"))
        self.assertEqual((mine["kind"], mine["who"], mine["start"].isoformat(), mine["minutes"]),
                         ("mine", "나", "2026-12-06T09:00:00+00:00", 60))
        self.assertEqual(view["unknown"], 1)
        self.assertEqual((active["width"], mine["left"], mine["width"]), (50, 50, 25))

    def test_half_hour_axis_preserves_immediate_handoff_and_gaps(self):
        now = self.NOW.replace(hour=16, minute=42)
        result = {**self.RESULT, "active": {**self.RESULT["active"], "expires_at": "2026-12-06T17:12:00+00:00"},
                  "waiting": [{**self.RESULT["waiting"][0], "estimated_start_at": "2026-12-06T17:12:00+00:00"}],
                  "reservations": [{"service_name": "Studio", "scheduled_at": "2026-12-06T18:30:00+00:00",
                                    "scheduled_end": "2026-12-06T20:00:00+00:00"}]}
        view = platform_ui.lease_view(result, now)
        self.assertEqual(view["now_position"], 5)
        self.assertEqual([(s["left"], s["width"]) for s in view["slots"]], [(5, 12.5), (17.5, 25), (50, 37.5)])
        self.assertEqual(view["markers"], [(17.5, "mine", "약 30분 뒤 시작", None), (42.5, "end", "약 1시간 30분 뒤 종료", None)])
        self.assertEqual([t.strftime("%H:%M") for t in view["ticks"]],
                         ["16:30", "17:00", "17:30", "18:00", "18:30", "19:00", "19:30", "20:00", "20:30"])

    def test_preview_outside_window_and_long_job_across_midnight(self):
        now = self.NOW.replace(hour=23, minute=42)
        preview = {"service_name": "Test", "estimated_minutes": 480,
                   "estimated_start_at": "2026-12-07T05:12:00+00:00",
                   "estimated_end_at": "2026-12-07T13:12:00+00:00"}
        result = {"ok": True, "waiting": [preview]}
        view = platform_ui.lease_view(result, now)
        self.assertEqual(view["later"], 1)
        self.assertEqual(view["ticks"][1].strftime("%d %H:%M"), "07 00:00")
        view = platform_ui.lease_view({"ok": True, "preview": preview}, now)
        self.assertIsNone(view["now_position"])
        self.assertEqual(view["ticks"][0].strftime("%d %H:%M"), "07 05:00")
        self.assertTrue(view["slots"][0]["continues"])
        self.assertEqual(view["slots"][0]["width"], 95)
        self.assertEqual(len(view["markers"]), 1)

    def test_own_end_clock_and_half_hour_rollover(self):
        result = {**self.RESULT, "active": {**self.RESULT["active"], "own": True}, "waiting": []}
        before = platform_ui.lease_view(result, self.NOW.replace(minute=29, second=59))
        after = platform_ui.lease_view(result, self.NOW.replace(minute=30))
        self.assertEqual(before["ticks"][1], after["ticks"][0])
        self.assertEqual(after["markers"], [(37.5, "end", "종료", self.NOW.replace(hour=9))])
        html = platform_ui.Jinja2Templates(directory=Path(platform_ui.__file__).resolve().parents[1] / "services/portal/templates")
        html.env.filters["minutes"] = platform_ui.humanize_minutes
        text = html.env.get_template("gpu_timeline.html").render(lease_view=after)
        self.assertIn('<b>종료 <time data-local-time="axis" datetime="2026-12-06T09:00:00+00:00">', text)
        self.assertIn('<span class="slot-name">ComfyUI<span class="slot-length"> · 2시간</span></span>', text)
        self.assertIn('<span class="slot-meta">내 작업</span>', text)
        self.assertNotIn("남음", text)

    def test_short_jobs_retain_minute_precision(self):
        result = {"ok": True, "waiting": [{**self.RESULT["waiting"][0], "requested_minutes": 1}]}
        slot, = platform_ui.lease_view(result, self.NOW)["slots"]
        self.assertAlmostEqual(slot["width"], 100 / 240, places=4)

    def test_template_keeps_relative_labels_off_axis_and_no_inline_styles(self):
        html = platform_ui.Jinja2Templates(directory=Path(platform_ui.__file__).resolve().parents[1] / "services/portal/templates")
        html.env.filters["minutes"] = platform_ui.humanize_minutes
        text = html.env.get_template("gpu_timeline.html").render(lease_view=platform_ui.lease_view(self.RESULT, self.NOW))
        self.assertNotIn("style=", text)
        self.assertIn('<span class="slot-meta">완두콩</span>', text)
        self.assertIn('data-local-time="clock"', text)
        self.assertIn("약 2시간 뒤 시작", text)
        axis = text.split('class="timeline-axis">')[1].split("</div>")[0]
        self.assertEqual(axis.count('data-local-time="axis"'), 9)
        self.assertNotIn("뒤", axis)


class NavStateCacheTests(unittest.TestCase):
    def test_nav_state_is_verified_once_per_request(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        headers = Mock()
        headers.getlist.side_effect = lambda name: ["value"]
        request = SimpleNamespace(headers=headers, state=SimpleNamespace())
        principal = SimpleNamespace(uid="member")
        with patch.object(platform_ui, "authenticate", return_value=principal) as authenticate, \
                patch.object(platform_ui, "principal_role", return_value="member"), \
                patch.object(platform_ui, "proxy_profile_field", return_value=""):
            first = platform_ui.nav_state(request)
            second = platform_ui.nav_state(request)
        self.assertEqual(authenticate.call_count, 1)
        self.assertIs(first, second)
        self.assertEqual((first["role"], first["uid"]), ("member", "member"))


if __name__ == "__main__":
    unittest.main()
