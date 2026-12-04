"""Scheduler simulation; no Docker, GPU or host changes."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC
from platform_scheduler import Scheduler
from platform_state import Store


class Runtime:
    def __init__(self):
        self.idle = True
        self.ready = "starting"
        self.drain_result = "busy"
        self.stop_result = True
        self.calls = []

    def exclusive(self):
        return nullcontext()

    def gpu_idle(self):
        return self.idle

    def start(self, service, lease):
        self.calls.append(("start", service, lease))

    def readiness(self, service, lease):
        return self.ready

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
        self.first = self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        self.store.register(OTHER, {**SPEC, "id": "other-app"})
        self.store.decide(ADMIN, "other-app", True)
        self.second = self.store.request_lease(OTHER, "other-app", "other-app", 60)
        self.runtime = Runtime()
        self.scheduler = Scheduler(self.store, self.runtime)
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def row(self, lease):
        with self.store.connect() as db:
            return db.execute("SELECT * FROM leases WHERE id=?", (lease,)).fetchone()

    def tick(self, delta=0):
        self.scheduler.tick(self.now + timedelta(minutes=delta))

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

    def test_restart_requires_manual_recovery(self):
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
        self.store.extend(MEMBER, self.first, self.now + timedelta(minutes=59))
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


if __name__ == "__main__":
    unittest.main()
