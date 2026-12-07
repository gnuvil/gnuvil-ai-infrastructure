"""Administrator takedown, transient check tolerance and self-healing leases; no Docker or GPU."""
import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC, attest_gpu
from test_portal import gpu, web
import platform_ui
from platform_api import Dispatcher
from platform_builtin_gpu import BuiltinRuntime
from platform_gpu_queue import GpuQueue, GpuQueueUnavailable
from platform_scheduler import Scheduler
from platform_state import Principal, Store, timestamp, utcnow
from service_runtime import ControlRefused, TakedownRefused

COMFY = {"mode": "service", "probe_socket": "/run/gnuvil-comfyui/lifecycle.sock",
         "companion_probe_sockets": ["/run/gnuvil-studio/lifecycle.sock"], "companions": ["studio"]}
GPU_POLICY = {"services": {"comfyui": COMFY, "gpu-smoke": "job"},
              "stop_timeout_seconds": 300, "idle_timeout_seconds": 30, "idle_memory_mib": 64}
TOKEN = "t" * 48


class FakeHost:
    """Docker containers by target, and a GPU that is free once they are gone."""

    def __init__(self, running, *, ignore_term=False, gpu_stuck=False):
        self.running, self.ignore_term, self.gpu_stuck = dict(running), ignore_term, gpu_stuck
        self.kills = []

    def run(self, command, **kwargs):
        assert command[:3] == (*gpu.DOCKER, "kill"), command
        signal, container = command[3].split("=", 1)[1], command[4]
        self.kills.append((container, signal))
        if signal == "SIGKILL" or not self.ignore_term:
            self.running.pop(container, None)
        return ""

    def patches(self, drain=None):
        def wait(predicate, seconds, message):
            for _ in range(3):
                if predicate():
                    return
            raise RuntimeError(message)
        return [
            patch.object(gpu, "run", side_effect=self.run),
            patch.object(gpu, "active_containers", side_effect=lambda project, targets: [
                c for c, t in self.running.items() if t in targets]),
            patch.object(gpu, "container_ids", side_effect=lambda project, target, running: [
                c for c, t in self.running.items() if t == target]),
            patch.object(gpu, "lease_container_ids", side_effect=lambda lease: [
                c for c, t in self.running.items() if t == f"lease-{lease}"]),
            patch.object(gpu, "gpu_idle", side_effect=lambda limit: not self.running and not self.gpu_stuck),
            patch.object(gpu, "active_lease_containers", return_value=[]),
            patch.object(gpu, "wait_until", side_effect=wait),
            patch.object(gpu, "hold_drain_services", drain or Mock(return_value=True)),
        ]


def apply(patches):
    for item in patches:
        item.start()
    return patches


class WorkloadTakedownTests(unittest.TestCase):
    def takedown(self, host, *, force=False, service="comfyui", drain=None, lease=7):
        patches = apply(host.patches(drain))
        try:
            gpu.takedown_workload(GPU_POLICY, lease_id=lease, force=force, project="p", config={}, service=service)
        finally:
            for item in patches:
                item.stop()

    def test_idle_service_closes_admission_then_stops_gracefully(self):
        host, drain = FakeHost({"a" * 64: "comfyui", "b" * 64: "studio"}), Mock(return_value=True)
        self.takedown(host, drain=drain)
        self.assertEqual(drain.call_count, 2)  # The companion first, then ComfyUI.
        self.assertEqual(sorted(signal for _, signal in host.kills), ["SIGTERM", "SIGTERM"])
        self.assertEqual(host.running, {})

    def test_busy_or_unverifiable_service_is_left_running_without_force(self):
        for name, drain in (("busy", Mock(return_value=False)), ("unverifiable", Mock(side_effect=ControlRefused("x")))):
            with self.subTest(name):
                host = FakeHost({"a" * 64: "comfyui"})
                with self.assertRaises(TakedownRefused) as refused:
                    self.takedown(host, drain=drain)
                self.assertIn("강제 종료", str(refused.exception))
                self.assertEqual(host.kills, [])

    def test_force_skips_the_drain_and_kills_what_ignores_sigterm(self):
        host, drain = FakeHost({"a" * 64: "comfyui"}, ignore_term=True), Mock(return_value=False)
        self.takedown(host, force=True, drain=drain)
        drain.assert_not_called()
        self.assertEqual([signal for _, signal in host.kills], ["SIGTERM", "SIGKILL"])
        self.assertEqual(host.running, {})

    def test_without_force_a_stubborn_container_is_never_killed(self):
        host = FakeHost({"a" * 64: "comfyui"}, ignore_term=True)
        with self.assertRaises(TakedownRefused):
            self.takedown(host)
        self.assertNotIn("SIGKILL", [signal for _, signal in host.kills])

    def test_running_job_needs_force(self):
        host = FakeHost({"a" * 64: "gpu-smoke"})
        with self.assertRaises(TakedownRefused):
            self.takedown(host, service="gpu-smoke")
        self.takedown(host, service="gpu-smoke", force=True)
        self.assertEqual(host.running, {})

    def test_member_lease_containers_are_found_by_their_label(self):
        host = FakeHost({"c" * 64: "lease-7"})
        self.takedown(host, service=None)
        self.assertEqual(host.running, {})
        # Another lease's container is never touched, and it keeps the GPU from counting as free.
        host = FakeHost({"c" * 64: "lease-7", "d" * 64: "lease-8"})
        with self.assertRaises(TakedownRefused):
            self.takedown(host, service=None)
        self.assertEqual(list(host.running), ["d" * 64])

    def test_gpu_that_never_frees_is_reported_not_hidden(self):
        host = FakeHost({"a" * 64: "comfyui"}, gpu_stuck=True)
        with self.assertRaises(TakedownRefused) as refused:
            self.takedown(host)
        self.assertIn("GPU가 비지 않았습니다", str(refused.exception))


class ConsoleTakedownTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "platform.db"
        self.store = Store(self.path, POLICY)
        self.lease = GpuQueue(self.store, available=True, builtins={"comfyui": "ComfyUI"}).request(MEMBER, "builtin:comfyui", 30)
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='recovery_required', reason='runtime check failed' WHERE id=?", (self.lease,))
        for item in (patch.object(gpu, "PLATFORM_STATE", self.path), patch.object(gpu, "LOCK_PATH", Path(folder.name) / "gpu.lock")):
            item.start()
            self.addCleanup(item.stop)

    def test_console_takedown_ends_the_lease_and_records_who(self):
        with patch.object(gpu, "takedown_workload") as workload:
            gpu.takedown_lease("p", GPU_POLICY, {}, self.lease, force=True, actor="cli:operator")
        workload.assert_called_once_with(GPU_POLICY, lease_id=self.lease, force=True, project="p", config={}, service="comfyui")
        with self.store.connect() as db:
            lease = db.execute("SELECT status, reason, ended_at FROM leases WHERE id=?", (self.lease,)).fetchone()
            builtin = db.execute("SELECT recovered_by FROM builtin_gpu_leases WHERE lease_id=?", (self.lease,)).fetchone()
            audit = db.execute("SELECT actor_uid, force, result FROM gpu_admin_takedowns").fetchone()
        self.assertEqual((lease["status"], lease["reason"]), ("failed", "admin_takedown"))
        self.assertIsNotNone(lease["ended_at"])
        self.assertEqual(builtin["recovered_by"], "cli:operator")
        self.assertEqual(tuple(audit), ("cli:operator", 1, "done"))

    def test_refused_workload_leaves_the_lease_untouched(self):
        with patch.object(gpu, "takedown_workload", side_effect=TakedownRefused("busy")):
            with self.assertRaises(TakedownRefused):
                gpu.takedown_lease("p", GPU_POLICY, {}, self.lease, force=False, actor="cli:operator")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM leases WHERE id=?", (self.lease,)).fetchone()[0], "recovery_required")

    def test_finished_lease_is_refused(self):
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='completed' WHERE id=?", (self.lease,))
        with patch.object(gpu, "takedown_workload") as workload, self.assertRaises(RuntimeError):
            gpu.takedown_lease("p", GPU_POLICY, {}, self.lease, force=False, actor="cli:operator")
        workload.assert_not_called()


class Runtime:
    """Scheduler runtime double; `work` is the next work_result, or an exception to raise."""

    def __init__(self):
        self.idle, self.ready, self.matches, self.work = True, "starting", True, "running"
        self.takedowns, self.takedown_error = [], None

    def exclusive(self):
        return nullcontext()

    def gpu_idle(self):
        return self.idle

    def is_current_member(self, uid):
        return True

    def preflight(self, lease):
        return True

    def start(self, lease):
        return None

    def readiness(self, service, lease):
        return self.ready

    def lease_workload_matches(self, service, lease):
        if isinstance(self.matches, Exception):
            raise self.matches
        return self.matches

    def work_result(self, service, lease):
        if isinstance(self.work, Exception):
            raise self.work
        return self.work

    def takedown(self, service, lease, *, force):
        self.takedowns.append((service, lease, force))
        if self.takedown_error:
            raise self.takedown_error


class SchedulerRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "state.db", POLICY)
        self.store.register(MEMBER, SPEC)
        self.store.decide(ADMIN, SPEC["id"], True)
        attest_gpu(self.store, SPEC["id"])
        self.lease = self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        self.runtime = Runtime()
        self.scheduler = Scheduler(self.store, self.runtime)
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.tick(0)
        self.runtime.ready = "ready"
        self.tick(0.1)
        self.assertEqual(self.row()["status"], "ready")

    def tick(self, minutes):
        self.scheduler.tick(self.now + timedelta(minutes=minutes))

    def row(self):
        with self.store.connect() as db:
            return db.execute("SELECT * FROM leases WHERE id=?", (self.lease,)).fetchone()

    def test_one_failed_check_does_not_strand_a_ready_lease(self):
        self.runtime.work = RuntimeError("nvidia-smi timed out")
        self.tick(2)
        self.tick(3)
        self.assertEqual(self.row()["status"], "ready")
        self.tick(3.6)  # Still failing after the 90 s grace.
        self.assertEqual((self.row()["status"], self.row()["reason"]), ("recovery_required", "runtime check failed"))

    def test_a_replaced_workload_is_never_waited_out(self):
        from platform_sandbox import WorkloadChanged
        self.runtime.matches = WorkloadChanged("another GPU workload appeared")
        self.tick(2)
        self.assertEqual((self.row()["status"], self.row()["reason"]),
                         ("recovery_required", "lease workload changed or cannot be verified"))
        self.runtime.matches = True
        self.tick(3)  # This reason is not self-healing: an administrator decides.
        self.assertEqual(self.row()["status"], "recovery_required")

    def test_a_successful_check_restarts_the_grace(self):
        self.runtime.work = RuntimeError("slow probe")
        self.tick(2)
        self.runtime.work = "running"
        self.tick(2.5)
        self.runtime.work = RuntimeError("slow probe")
        self.tick(3.6)
        self.assertEqual(self.row()["status"], "ready")

    def test_a_verified_workload_is_given_back_after_a_failed_check(self):
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='recovery_required', reason='runtime check failed' WHERE id=?", (self.lease,))
        self.runtime.work = RuntimeError("still slow")
        self.tick(5)
        self.assertEqual(self.row()["status"], "recovery_required")
        self.runtime.work = "running"
        self.tick(5.1)
        self.assertEqual((self.row()["status"], self.row()["reason"]), ("ready", None))

    def test_after_a_controller_restart_the_same_workload_continues(self):
        self.scheduler.recover_after_restart()
        self.tick(1)
        self.assertEqual(self.row()["status"], "ready")

    def test_expired_or_returned_lease_resumes_its_shutdown(self):
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='recovery_required', reason='runtime check failed' WHERE id=?", (self.lease,))
        self.tick(61)
        self.assertEqual((self.row()["status"], self.row()["reason"]), ("draining", "lease expired"))
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='recovery_required', reason='runtime check failed' WHERE id=?", (self.lease,))
            db.execute("INSERT INTO gpu_lease_events(lease_id, actor_uid, recorded_at, event) VALUES (?, ?, ?, 'release_requested')",
                       (self.lease, MEMBER.uid, timestamp(self.now)))
        self.tick(10)
        self.assertEqual((self.row()["status"], self.row()["reason"]), ("draining", "released early"))

    def test_changed_or_unverifiable_workload_is_never_given_back(self):
        for reason in ("lease workload changed or cannot be verified", "GPU return could not be verified"):
            with self.subTest(reason=reason):
                with self.store.transaction() as db:
                    db.execute("UPDATE leases SET status='recovery_required', reason=? WHERE id=?", (reason, self.lease))
                self.tick(5)
                self.assertEqual(self.row()["status"], "recovery_required")
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET reason='runtime check failed' WHERE id=?", (self.lease,))
        for matches in (False, RuntimeError("container changed")):
            self.runtime.matches = matches
            self.tick(6)
            self.assertEqual(self.row()["status"], "recovery_required")

    def test_admin_takedown_runs_first_and_ends_the_lease(self):
        queue = GpuQueue(self.store, available=True)
        with self.assertRaises(PermissionError):
            queue.request_takedown(MEMBER, self.lease, False)
        queue.request_takedown(ADMIN, self.lease, False)
        queue.request_takedown(ADMIN, self.lease, True)  # A second press upgrades the pending request.
        with self.store.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT count(*), max(force) FROM gpu_admin_takedowns").fetchone()), (1, 1))
        self.tick(1)
        self.assertEqual(self.runtime.takedowns, [(SPEC["id"], self.lease, True)])
        self.assertEqual((self.row()["status"], self.row()["reason"]), ("failed", "admin_takedown"))
        snapshot = GpuQueue(self.store, available=True).snapshot(ADMIN)
        self.assertIsNone(snapshot["active"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT result FROM gpu_admin_takedowns").fetchone()[0], "done")
        with self.assertRaises(GpuQueueUnavailable):
            queue.request_takedown(ADMIN, self.lease, False)

    def test_refused_or_unfinished_takedown_keeps_the_lease_and_says_why(self):
        queue = GpuQueue(self.store, available=True)
        for error, idle, text in ((TakedownRefused("진행 중인 작업이 있습니다."), True, "진행 중인 작업"),
                                  (None, False, "GPU를 쓰는 다른"), (OSError("docker"), True, "takedown --lease")):
            with self.subTest(text=text):
                self.runtime.takedown_error, self.runtime.idle = error, idle
                queue.request_takedown(ADMIN, self.lease, False)
                self.tick(1)
                self.assertEqual(self.row()["status"], "ready")
                takedown = GpuQueue(self.store, available=True).snapshot(ADMIN)["active"]["takedown"]
                self.assertIn(text, takedown["message"])
                self.assertNotEqual(takedown["result"], "done")

    def test_takedown_needs_a_running_worker_and_an_active_lease(self):
        with self.assertRaisesRegex(GpuQueueUnavailable, "takedown --lease"):
            GpuQueue(self.store, available=False).request_takedown(ADMIN, self.lease, False)
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='completed' WHERE id=?", (self.lease,))
        with self.assertRaises(GpuQueueUnavailable):
            GpuQueue(self.store, available=True).request_takedown(ADMIN, self.lease, False)


class GatewayTests(unittest.TestCase):
    def test_owner_keeps_access_to_the_verified_workload_of_an_unchecked_lease(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "platform.db", POLICY)
            runtime = BuiltinRuntime(POLICY, Mock(), store, Mock(), {"services": {"comfyui": {}}}, project="p", compose={})
            lease = GpuQueue(store, available=True, builtins=runtime.builtins).request(MEMBER, "builtin:comfyui", 60)
            proof = {"gpu": "test", "targets": {"comfyui": ["id"], "studio": ["companion"]}}
            runtime._proof = Mock(return_value=proof)
            with store.transaction() as db:
                db.execute("UPDATE leases SET status='recovery_required', reason='runtime check failed', expires_at=? WHERE id=?",
                           (timestamp(utcnow() + timedelta(minutes=5)), lease))
                db.execute("UPDATE builtin_gpu_leases SET workload=? WHERE lease_id=?", (json.dumps(proof), lease))
            runtime.authorize_access(MEMBER, "studio")
            with self.assertRaises(PermissionError):
                runtime.authorize_access(OTHER, "studio")
            runtime._verified.clear()  # Past the short reuse window: inspect again.
            runtime._proof.return_value = {"gpu": "test", "targets": {"comfyui": ["other"], "studio": ["companion"]}}
            with self.assertRaises(PermissionError):
                runtime.authorize_access(MEMBER, "studio")  # A different container never gets through.
            runtime._proof.return_value = proof
            with store.transaction() as db:
                db.execute("UPDATE leases SET expires_at=? WHERE id=?", (timestamp(utcnow() - timedelta(seconds=1)), lease))
            with self.assertRaises(PermissionError):
                runtime.authorize_access(MEMBER, "studio")


class PortalTakedownTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "platform.db"
        self.dispatcher = Dispatcher(path, POLICY, TOKEN)
        self.dispatcher.gpu_enabled = True
        self.dispatcher.gpu_runtime = SimpleNamespace(builtins={"comfyui": "ComfyUI · Image AI Studio"}, web_services=())
        self.store = Store(path, POLICY)
        member = Principal("member", frozenset({"gnuvil-members"}))
        self.lease = GpuQueue(self.store, available=True, builtins={"comfyui": "ComfyUI · Image AI Studio"}).request(
            member, "builtin:comfyui", 60)
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='recovery_required', reason='runtime check failed' WHERE id=?", (self.lease,))
        self.client = TestClient(web.app, base_url=web.SETTINGS["public_origin"])
        self.addCleanup(self.client.close)
        for item in (patch.object(platform_ui, "SECRET", TOKEN), patch.object(web, "controller_request", side_effect=self.call)):
            item.start()
            self.addCleanup(item.stop)
        web._cache_lock = asyncio.Lock()
        self.member = {"X-Portal-Token": "a" * 48, "X-Platform-Identity-Token": TOKEN,
                       "X-Authentik-Uid": "member", "X-Authentik-Groups": "gnuvil-members"}
        self.admin = {**self.member, "X-Authentik-Uid": "admin", "X-Authentik-Groups": "gnuvil-admins"}

    async def call(self, payload):
        if payload["action"].startswith("platform-"):
            return self.dispatcher.dispatch(payload)
        return {"ok": True, "data": {"services": {}, "metrics": {}}}

    def post(self, data):
        headers = {**self.admin, "Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        return self.client.post("/platform/gpu-takedown", headers=headers, data=data)

    def test_only_admins_see_the_takedown_and_it_queues_the_request(self):
        self.assertNotIn("/platform/gpu-takedown", self.client.get("/platform/queue", headers=self.member).text)
        page = self.client.get("/platform/queue", headers=self.admin)
        self.assertIn("/platform/gpu-takedown", page.text)
        self.assertIn(f"gpu-switch.py takedown --lease {self.lease}", page.text)
        self.assertEqual(self.post({"lease_id": str(self.lease)}).status_code, 400)  # The confirmation is required.
        self.assertEqual(self.post({"lease_id": str(self.lease), "confirm": "yes", "force": "no"}).status_code, 400)
        done = self.post({"lease_id": str(self.lease), "confirm": "yes", "force": "yes"})
        self.assertEqual(done.status_code, 200)
        self.assertIn("서비스를 내리는 중입니다", done.text)
        with self.store.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT lease_id, actor_uid, force FROM gpu_admin_takedowns").fetchone()),
                             (self.lease, "admin", 1))

    def test_queue_and_header_warn_when_an_external_workload_blocks_gpu(self):
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='completed' WHERE id=?", (self.lease,))
        dispatch = self.dispatcher.dispatch

        def with_host_sample(payload):
            result = dispatch(payload)
            if payload["action"] == "platform-gpu-queue" and result.get("ok"):
                result["host_gpu"] = "external"
            return result

        with patch.object(self.dispatcher, "dispatch", side_effect=with_host_sample):
            for url in ("/platform/queue", "/platform/queue-summary", "/platform/queue-summary?compact=1"):
                with self.subTest(url=url):
                    page = self.client.get(url, headers=self.member)
                    self.assertEqual(page.status_code, 200)
                    self.assertIn("외부 GPU 작업 감지", page.text)
                    self.assertNotIn("GPU 비어 있음", page.text)

    def test_llamacpp_restart_route_uses_controller_admin_authorization(self):
        self.dispatcher.gpu_runtime.builtins = {"llamacpp": "llama.cpp"}
        self.dispatcher.gpu_runtime.restart_llamacpp = Mock()
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', expires_at=? WHERE id=?",
                       (timestamp(utcnow() + timedelta(minutes=30)), self.lease))
            db.execute("UPDATE builtin_gpu_leases SET service='llamacpp', name='llama.cpp', workload='{}' WHERE lease_id=?",
                       (self.lease,))
        self.assertNotIn("/platform/gpu-restart", self.client.get("/platform/queue", headers=self.member).text)
        self.assertIn("/platform/gpu-restart", self.client.get("/platform/queue", headers=self.admin).text)
        csrf = {"Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        values = {"lease_id": str(self.lease)}
        denied = self.client.post("/platform/gpu-restart", headers={**self.member, **csrf}, data=values)
        accepted = self.client.post("/platform/gpu-restart", headers={**self.admin, **csrf}, data=values)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(accepted.status_code, 200)
        self.assertIn("llama.cpp 재시작 대기 중", accepted.text)
        self.dispatcher.gpu_runtime.restart_llamacpp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
