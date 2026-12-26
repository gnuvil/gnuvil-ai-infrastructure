"""Scheduler simulation; no Docker, GPU or host changes."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from unittest.mock import patch
import tempfile
import unittest

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC, attest_gpu
from platform_gpu_queue import GpuQueue
from platform_scheduler import Scheduler
from platform_state import Store


class Runtime:
    def __init__(self):
        self.idle = True
        self.ready = "starting"
        self.drain_result = "busy"
        self.stop_result = True
        self.matches = True
        self.calls = []

    def exclusive(self):
        return nullcontext()

    def gpu_idle(self):
        return self.idle

    def is_current_member(self, uid):
        return True

    def preflight(self, lease):
        return True

    def start(self, lease):
        self.calls.append(("start", lease["service_id"], lease["id"]))

    def readiness(self, service, lease):
        return self.ready

    def lease_workload_matches(self, service, lease):
        self.calls.append(("verify", service, lease))
        return self.matches

    def drain(self, service, lease):
        self.calls.append(("drain", service, lease))
        return self.drain_result

    def stop(self, service, lease):
        self.calls.append(("stop", service, lease))
        return self.stop_result


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "state.db", POLICY)
        self.store.register(MEMBER, SPEC)
        self.store.decide(ADMIN, SPEC["id"], True)
        attest_gpu(self.store, SPEC["id"])
        self.first = self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        self.store.register(OTHER, {**SPEC, "id": "other-app"})
        self.store.decide(ADMIN, "other-app", True)
        attest_gpu(self.store, "other-app")
        self.second = self.store.request_lease(OTHER, "other-app", "other-app", 60)
        self.runtime = Runtime()
        self.scheduler = Scheduler(self.store, self.runtime)
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def row(self, lease):
        with self.store.connect() as db:
            return db.execute("SELECT * FROM leases WHERE id=?", (lease,)).fetchone()

    def tick(self, delta=0):
        self.scheduler.tick(self.now + timedelta(minutes=delta))

    def test_builtin_uses_same_fifo_and_waits_until_drain_is_idle(self):
        self.store.cancel(MEMBER, self.first)
        self.store.cancel(OTHER, self.second)
        self.runtime.builtins = {"llamacpp": "llama.cpp"}
        self.runtime.start = lambda lease: {"targets": {lease["builtin"]: ["id", "image", "start"]}}
        queue = GpuQueue(self.store, available=True, builtins=self.runtime.builtins)
        lease = queue.request(MEMBER, "builtin:llamacpp", 60)
        self.assertEqual(queue.snapshot(MEMBER)["waiting"][0]["service_name"], "llama.cpp")
        self.tick()
        self.runtime.ready = "ready"
        self.tick(1)
        self.tick(62)
        self.tick(63)
        self.assertEqual(self.row(lease)["status"], "draining")
        self.runtime.drain_result = "idle"
        self.tick(64)
        self.tick(65)
        self.assertEqual(self.row(lease)["status"], "completed")

    def test_fifo_ready_time_and_safe_drain(self):
        self.tick()
        self.assertEqual(self.row(self.first)["status"], "starting")
        self.tick(30)
        self.assertIsNone(self.row(self.first)["started_at"])
        self.runtime.ready = "ready"
        self.tick(45)
        self.assertEqual(self.row(self.first)["expires_at"], "2026-01-01T01:45:00.000000+00:00")
        self.tick(105)
        self.tick(106)
        self.assertEqual(self.row(self.first)["status"], "draining")
        self.assertNotIn("stop", [call[0] for call in self.runtime.calls])
        self.runtime.drain_result = "idle"
        self.tick(107)
        self.tick(108)
        self.assertEqual(self.row(self.first)["status"], "completed")
        self.tick(109)
        self.assertEqual(self.row(self.second)["status"], "starting")

    def test_overdue_drain_logs_once_without_stopping_busy_workload(self):
        self.tick()
        self.runtime.ready = "ready"
        self.tick(1)
        self.tick(61)
        with self.assertNoLogs("gnuvil.controller", level="WARNING"):
            self.tick(75)
        with self.assertLogs("gnuvil.controller", level="WARNING") as alerts:
            self.tick(76)
            self.tick(77)
        self.assertEqual(len(alerts.output), 1)
        self.assertIn("requires operator attention", alerts.output[0])
        self.assertEqual(self.row(self.first)["status"], "draining")
        self.assertEqual(self.row(self.second)["status"], "queued")
        self.assertNotIn("stop", [call[0] for call in self.runtime.calls])

    def test_unknown_gpu_or_failed_return_blocks_next_job(self):
        self.runtime.idle = None
        self.tick()
        self.assertEqual(self.row(self.first)["status"], "queued")
        self.runtime.idle = True
        self.tick()
        self.runtime.ready = "ready"
        self.tick()
        self.tick(61)
        self.runtime.drain_result = "idle"
        self.tick(62)
        self.runtime.idle = False
        self.tick(63)
        self.tick(64)
        self.assertEqual(self.row(self.first)["status"], "recovery_required")
        self.assertEqual(self.row(self.second)["status"], "queued")

    def test_restart_resumes_verified_start_without_dispatching_next(self):
        self.tick()
        self.scheduler.recover_after_restart()
        self.assertEqual(self.row(self.first)["status"], "recovery_required")
        self.tick()
        self.assertEqual(self.row(self.first)["status"], "starting")
        self.assertEqual(self.row(self.second)["status"], "queued")
        self.assertEqual(len([call for call in self.runtime.calls if call[0] == "start"]), 1)

    def test_restart_requires_manual_recovery_for_mismatched_workload(self):
        self.runtime.matches = False
        self.tick()
        self.scheduler.recover_after_restart()
        self.runtime.ready = "ready"
        self.tick()
        self.assertEqual(self.row(self.first)["status"], "recovery_required")
        self.assertEqual(self.row(self.second)["status"], "queued")

    def test_start_failure_blocks_following_work(self):
        with patch.object(self.runtime, "start", side_effect=RuntimeError("failed")):
            self.tick()
        self.tick()
        self.assertEqual(self.row(self.first)["status"], "recovery_required")
        self.assertEqual(self.row(self.second)["status"], "queued")

    def test_graceful_stop_failure_blocks_following_work(self):
        self.tick()
        self.runtime.ready = "ready"
        self.tick()
        self.tick(61)
        self.runtime.drain_result = "idle"
        self.tick(62)
        self.runtime.stop_result = False
        self.tick(63)
        self.tick(64)
        self.assertEqual(self.row(self.first)["status"], "recovery_required")
        self.assertEqual(self.row(self.second)["status"], "queued")

    def test_extension_moves_expiry_before_drain(self):
        self.tick()
        self.runtime.ready = "ready"
        self.tick()
        with self.assertRaisesRegex(ValueError, "대기 중이어서"):
            self.store.extend(MEMBER, self.first, expected_extensions=0, now=self.now + timedelta(minutes=59))
        self.store.cancel(OTHER, self.second)  # Nobody is waiting any more.
        self.store.extend(MEMBER, self.first, expected_extensions=0, now=self.now + timedelta(minutes=59))
        self.tick(60)
        self.assertEqual(self.row(self.first)["status"], "ready")
        self.tick(90)
        self.assertEqual(self.row(self.first)["status"], "draining")

    def test_unverifiable_drain_never_stops(self):
        self.tick()
        self.runtime.ready = "ready"
        self.tick()
        self.tick(61)
        self.runtime.drain_result = "unknown"
        self.tick(62)
        self.assertEqual(self.row(self.first)["status"], "recovery_required")
        self.assertNotIn("stop", [call[0] for call in self.runtime.calls])

    def test_cli_override_or_unknown_workload_blocks_drain_and_next_job(self):
        for phase in ("ready", "draining", "stopping"):
            for observed in (False, None):
                with self.subTest(phase=phase, observed=observed):
                    with self.store.transaction() as db:
                        db.execute("UPDATE leases SET status=?, reason=NULL, started_at=?, expires_at=? WHERE id=?",
                                   (phase, '2026-01-01T00:00:00.000000+00:00', '2026-01-01T01:00:00.000000+00:00', self.first))
                    self.runtime.matches = observed
                    self.runtime.calls.clear()
                    self.tick(61)
                    self.assertEqual(self.row(self.first)["status"], "recovery_required")
                    self.assertEqual(self.row(self.second)["status"], "queued")
                    self.assertFalse(any(call[0] in {"start", "drain", "stop"} for call in self.runtime.calls))

    def test_ready_observation_does_not_accept_a_replacement_workload(self):
        self.tick()
        self.runtime.ready = "ready"
        self.runtime.matches = False
        self.tick()
        self.assertEqual(self.row(self.first)["status"], "recovery_required")
        self.assertIsNone(self.row(self.first)["started_at"])
        self.assertEqual(self.row(self.second)["status"], "queued")

    def test_removed_compatibility_evidence_prevents_start(self):
        with self.store.transaction() as db:
            db.execute("DELETE FROM gpu_compatibility_checks WHERE revision_id=(SELECT revision_id FROM gpu_lease_bindings WHERE lease_id=?)", (self.first,))
        self.tick()
        self.assertEqual(self.row(self.first)["status"], "failed")
        self.assertNotIn("start", [call[0] for call in self.runtime.calls])

    def test_v11_migration_does_not_invent_gpu_evidence(self):
        with self.store.transaction() as db:
            db.execute('DROP TRIGGER IF EXISTS discord_lease_event')
            db.execute('DROP TRIGGER IF EXISTS discord_cpu_event')
            db.execute("DROP TRIGGER IF EXISTS discord_lease_queued")
            db.execute("DROP TRIGGER IF EXISTS discord_lease_progress")
            db.execute("DROP TABLE IF EXISTS discord_lease_reminders")
            db.execute('DROP TABLE IF EXISTS discord_outbox')
            db.execute("DROP TABLE gpu_compatibility_checks")
            db.execute("DROP TABLE gpu_lease_recovery_events")
            db.execute("DROP TABLE gpu_lease_workloads")
            db.execute('DROP TRIGGER IF EXISTS discord_lease_event')
            db.execute('DROP TRIGGER IF EXISTS discord_cpu_event')
            db.execute('DROP TABLE IF EXISTS discord_outbox')
            db.execute('DROP TABLE IF EXISTS image_downloads')
            db.execute('DROP TABLE IF EXISTS builtin_gpu_leases')
            db.execute('DROP TABLE IF EXISTS member_web_operations')
            db.execute('DROP TABLE IF EXISTS gpu_lease_cleanup')
            db.execute('DROP TABLE IF EXISTS gpu_idle_recovery_events')
            db.execute('DROP TABLE IF EXISTS cpu_run_cleanup')
            db.execute("PRAGMA user_version=11")
        store = Store(self.store.path, POLICY)
        scheduler = Scheduler(store, self.runtime)
        scheduler.tick(self.now)
        self.assertEqual(self.row(self.first)["status"], "failed")
        self.assertNotIn("start", [call[0] for call in self.runtime.calls])

    def test_early_return_is_authorized_and_waits_for_safe_drain(self):
        self.tick()
        self.runtime.ready = "ready"
        self.tick()
        with self.assertRaises(PermissionError):
            self.store.release(OTHER, self.first)
        self.store.release(MEMBER, self.first)
        self.tick()
        self.assertEqual(self.row(self.first)["status"], "draining")
        self.assertNotIn("stop", [call[0] for call in self.runtime.calls])
        self.runtime.drain_result = "idle"
        self.tick()
        self.tick()
        self.assertEqual((self.row(self.first)["status"], self.row(self.first)["reason"]), ("completed", "released early"))
        with self.store.connect() as db:
            event = db.execute("SELECT actor_uid, event FROM gpu_lease_events WHERE lease_id=?", (self.first,)).fetchone()
            self.assertEqual(tuple(event), (MEMBER.uid, "release_requested"))

    def test_revoked_membership_or_failed_preflight_never_starts(self):
        for method in ("is_current_member", "preflight"):
            with self.subTest(method=method):
                with patch.object(self.runtime, method, return_value=False):
                    self.tick()
                self.assertEqual(self.row(self.first)["status"], "failed")
                self.assertNotIn("start", [call[0] for call in self.runtime.calls])
                with self.store.transaction() as db:
                    db.execute("UPDATE leases SET status='queued', reason=NULL, ended_at=NULL WHERE id=?", (self.first,))

    def test_approval_change_before_or_during_preflight_never_starts(self):
        def changed(_):
            revision = self.store.request_image_update(MEMBER, SPEC["id"], "sha256:" + "b" * 64)
            self.store.decide_image_update(ADMIN, revision, True)
            return True
        with patch.object(self.runtime, "preflight", side_effect=changed):
            self.tick()
        self.assertEqual(self.row(self.first)["status"], "failed")
        self.assertEqual(self.row(self.first)["reason"], "approval_changed")
        self.assertNotIn("start", [call[0] for call in self.runtime.calls])

    def test_migration_never_assigns_current_spec_to_old_requests(self):
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready' WHERE id=?", (self.second,))
            db.execute("DROP TABLE gpu_lease_bindings")
            db.execute("DROP TABLE gpu_lease_events")
            db.execute("DROP TABLE notification_preferences")
            db.execute("DROP TABLE discord_oauth_states")
            db.execute("DROP TABLE discord_links")
            db.execute("DROP TABLE discord_interaction_receipts")
            db.execute("DROP TABLE gpu_compatibility_checks")
            db.execute("DROP TABLE gpu_lease_recovery_events")
            db.execute("DROP TABLE gpu_lease_workloads")
            db.execute('DROP TRIGGER IF EXISTS discord_lease_event')
            db.execute('DROP TRIGGER IF EXISTS discord_cpu_event')
            db.execute("DROP TRIGGER IF EXISTS discord_lease_queued")
            db.execute("DROP TRIGGER IF EXISTS discord_lease_progress")
            db.execute("DROP TABLE IF EXISTS discord_lease_reminders")
            db.execute('DROP TABLE IF EXISTS discord_outbox')
            db.execute('DROP TABLE IF EXISTS image_downloads')
            db.execute('DROP TABLE IF EXISTS builtin_gpu_leases')
            db.execute('DROP TABLE IF EXISTS member_web_operations')
            db.execute('DROP TABLE IF EXISTS gpu_lease_cleanup')
            db.execute('DROP TABLE IF EXISTS gpu_idle_recovery_events')
            db.execute('DROP TABLE IF EXISTS cpu_run_cleanup')
            db.execute("PRAGMA user_version=7")
        reopened = Store(self.store.path, POLICY)
        with reopened.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 30)
            row = db.execute("SELECT status, reason FROM leases WHERE id=?", (self.first,)).fetchone()
            self.assertEqual(tuple(row), ("failed", "legacy_approval_unverified"))
            active = db.execute("SELECT status, reason FROM leases WHERE id=?", (self.second,)).fetchone()
            self.assertEqual(tuple(active), ("recovery_required", "legacy_workload_unverified"))
            self.assertEqual(db.execute("SELECT count(*) FROM gpu_lease_bindings").fetchone()[0], 0)

    def test_release_audit_failure_rolls_back_return(self):
        self.tick()
        self.runtime.ready = "ready"
        self.tick()
        with self.store.transaction() as db:
            db.execute("DROP TABLE gpu_lease_events")
        with self.assertRaises(sqlite3.OperationalError):
            self.store.release(MEMBER, self.first)
        self.assertEqual(self.row(self.first)["status"], "ready")

    def test_naive_scheduler_time_is_rejected(self):
        with self.assertRaises(ValueError):
            self.scheduler.tick(datetime(2026, 1, 1))

    def test_heal_logged_prunes_stale_lease_ids_on_tick(self):
        self.scheduler.heal_logged.add(999999)
        self.tick()
        self.assertNotIn(999999, self.scheduler.heal_logged)


if __name__ == "__main__":
    unittest.main()
