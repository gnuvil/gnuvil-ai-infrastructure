"""Slow-host hardening: longer read-only checks, grace in every step, wider self-healing; no Docker or GPU."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC, attest_gpu
from test_admin_takedown import Runtime
from discord_messages import notice_embed
from platform_builtin_gpu import BuiltinRuntime
from platform_gpu_queue import GpuQueue
from platform_sandbox import CHECK_TIMEOUT, SandboxRuntime
from platform_scheduler import Scheduler
from platform_state import Store, timestamp, utcnow


class StepRuntime(Runtime):
    """Runtime double whose readiness and drain can also fail like a slow Docker call."""

    def __init__(self):
        super().__init__()
        self.drain_result, self.stop_result = "busy", True

    def readiness(self, service, lease):
        if isinstance(self.ready, Exception):
            raise self.ready
        return self.ready

    def drain(self, service, lease):
        if isinstance(self.drain_result, Exception):
            raise self.drain_result
        return self.drain_result

    def stop(self, service, lease):
        return self.stop_result


class HardeningTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "state.db", POLICY)
        self.store.register(MEMBER, SPEC)
        self.store.decide(ADMIN, SPEC["id"], True)
        attest_gpu(self.store, SPEC["id"])
        self.lease = self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        self.runtime = StepRuntime()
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

    def set_lease(self, **values):
        assignments = ", ".join(f"{key}=?" for key in values)
        with self.store.transaction() as db:
            db.execute(f"UPDATE leases SET {assignments} WHERE id=?", (*values.values(), self.lease))

    def test_slow_checks_are_waited_out_in_every_step(self):
        slow = RuntimeError("Docker CLI timeout")
        cases = {
            "starting": dict(status="starting", expires_at=None, started_at=None),
            "draining": dict(status="draining", reason="lease expired"),
            "stopping": dict(status="stopping", reason="lease expired"),
        }
        for state, values in cases.items():
            with self.subTest(state=state):
                self.scheduler.failing_since.clear()
                self.set_lease(**values)
                self.runtime.matches, self.runtime.ready = slow, slow
                self.tick(10)
                self.tick(11)
                self.assertEqual(self.row()["status"], state)
                self.tick(11.6)  # Still failing after the 90 s grace.
                self.assertEqual((self.row()["status"], self.row()["reason"]), ("recovery_required", "runtime check failed"))
                self.runtime.matches, self.runtime.ready = True, "ready"

    def test_a_success_in_any_step_restarts_the_grace(self):
        self.set_lease(status="draining", reason="lease expired")
        self.runtime.matches = RuntimeError("Docker CLI timeout")
        self.tick(10)
        self.runtime.matches = True  # The drain step reports busy: a verified step.
        self.tick(10.5)
        self.runtime.matches = RuntimeError("Docker CLI timeout")
        self.tick(11.6)
        self.assertEqual(self.row()["status"], "draining")

    def test_an_expired_lease_starts_draining_even_while_checks_fail(self):
        self.runtime.work = RuntimeError("Docker CLI timeout")
        self.tick(61)
        self.assertEqual((self.row()["status"], self.row()["reason"]), ("draining", "lease expired"))

    def test_a_start_interrupted_by_a_restart_carries_on(self):
        self.set_lease(status="starting", expires_at=None, started_at=None)
        self.scheduler.recover_after_restart()
        self.assertEqual(self.row()["status"], "recovery_required")
        self.runtime.matches = RuntimeError("not yet")
        self.tick(1)
        self.assertEqual(self.row()["status"], "recovery_required")
        self.runtime.matches = True
        self.tick(1.1)
        self.assertEqual(self.row()["status"], "starting")
        self.tick(1.2)  # Readiness then sets a fresh expiry.
        self.assertEqual(self.row()["status"], "ready")
        self.assertEqual(self.row()["expires_at"], timestamp(self.now + timedelta(minutes=61.2)))

    def test_an_exited_workload_is_closed_only_once_the_gpu_is_free(self):
        self.set_lease(status="recovery_required", reason="runtime check failed")
        self.runtime.work, self.runtime.idle = "completed", False
        self.tick(5)
        self.assertEqual(self.row()["status"], "recovery_required")
        self.runtime.idle = True
        self.tick(5.1)
        row = self.row()
        self.assertEqual((row["status"], row["reason"]), ("completed", "workload exited"))
        self.assertEqual(row["ended_at"], timestamp(self.now + timedelta(minutes=5.1)))

    def outbox(self):
        with self.store.connect() as db:
            return [tuple(row) for row in db.execute(
                "SELECT event, delivered_at IS NOT NULL, last_error FROM discord_outbox WHERE category='lease' ORDER BY id")]

    def link_discord(self):
        self.store.set_notification_preferences(MEMBER, {"lease_events": True, "service_events": False})
        with self.store.transaction() as db:
            db.execute("INSERT INTO discord_links VALUES (?, ?, ?, ?)", (MEMBER.uid, "123456789012345678", "member", timestamp(self.now)))
            db.execute("DELETE FROM discord_outbox")

    def test_a_hiccup_the_member_never_heard_about_stays_silent(self):
        self.link_discord()
        self.set_lease(status="recovery_required", reason="runtime check failed")
        self.tick(5)
        self.assertEqual(self.row()["status"], "ready")
        self.assertEqual(self.outbox(), [("recovery_required", 1, "stale"), ("ready", 1, "stale")])

    def test_a_member_who_was_told_hears_that_it_is_back(self):
        self.link_discord()
        self.set_lease(status="recovery_required", reason="runtime check failed")
        with self.store.transaction() as db:
            db.execute("UPDATE discord_outbox SET delivered_at=? WHERE event='recovery_required'", (timestamp(self.now),))
        self.tick(5)
        self.assertEqual(self.outbox(), [("recovery_required", 1, None), ("ready", 0, None)])

    def test_an_admin_takedown_is_not_reported_as_the_member_s_failure(self):
        embed = notice_embed("failed", lease={"name": "ComfyUI", "reason": "admin_takedown"}, number=7)
        self.assertIn("운영진이 GPU 서비스를 내렸습니다", embed["title"])
        self.assertNotIn("작업이 실패", embed["title"])
        self.assertIn("작업이 실패", notice_embed("failed", lease={"name": "ComfyUI", "reason": "workload failed"})["title"])


class GatewayReuseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "platform.db", POLICY)
        self.runtime = BuiltinRuntime(POLICY, Mock(), self.store, Mock(), {"services": {"comfyui": {}}}, project="p", compose={})
        self.lease = GpuQueue(self.store, available=True, builtins=self.runtime.builtins).request(MEMBER, "builtin:comfyui", 60)
        self.proof = {"gpu": "test", "targets": {"comfyui": ["id"], "studio": ["companion"]}}
        self.runtime._proof = Mock(return_value=self.proof)
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', expires_at=? WHERE id=?",
                       (timestamp(utcnow() + timedelta(minutes=5)), self.lease))
            db.execute("UPDATE builtin_gpu_leases SET workload=? WHERE lease_id=?", (json.dumps(self.proof), self.lease))

    def test_a_confirmed_match_is_reused_briefly_but_the_lease_is_read_every_time(self):
        with patch("platform_builtin_gpu.time.monotonic", return_value=1000.0):
            for _ in range(5):
                self.runtime.authorize_access(MEMBER, "studio")
        self.assertEqual(self.runtime._proof.call_count, 1)
        with patch("platform_builtin_gpu.time.monotonic", return_value=1011.0):
            self.runtime.authorize_access(MEMBER, "comfyui")
        self.assertEqual(self.runtime._proof.call_count, 2)
        with patch("platform_builtin_gpu.time.monotonic", return_value=1012.0):
            with self.assertRaises(PermissionError):
                self.runtime.authorize_access(OTHER, "studio")
            with self.store.transaction() as db:
                db.execute("UPDATE leases SET status='completed' WHERE id=?", (self.lease,))
            with self.assertRaises(PermissionError):
                self.runtime.authorize_access(MEMBER, "studio")  # Ended leases never ride the reuse.

    def test_a_mismatch_is_never_remembered(self):
        self.runtime._proof.return_value = {"gpu": "test", "targets": {"comfyui": ["other"], "studio": ["companion"]}}
        for _ in range(2):
            with self.assertRaises(PermissionError):
                self.runtime.authorize_access(MEMBER, "studio")
        self.assertEqual(self.runtime._proof.call_count, 2)


class ReadOnlyCheckTimeoutTests(unittest.TestCase):
    def test_container_inspection_waits_for_a_busy_host(self):
        container = "a" * 64
        command = Mock(return_value=json.dumps({"Id": container}))
        SandboxRuntime(POLICY, Mock(), command=command)._inspect(container)
        self.assertEqual(command.call_args.kwargs["timeout"], CHECK_TIMEOUT)
        self.assertGreaterEqual(CHECK_TIMEOUT, 10)


if __name__ == "__main__":
    unittest.main()
