"""Shared recurrences against a temporary SQLite store and a simulated GPU."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC, attest_gpu
from test_gpu_reservations import Builtins
from platform_gpu_queue import GpuQueue
from platform_scheduler import Scheduler
from platform_shared import SharedSchedules
from platform_state import ExtensionRefused, KST, ORGANIZATION, ReservationRefused, Store, timestamp
from platform_ui import lease_view

NOW = datetime(2027, 3, 1, 0, 0, tzinfo=KST)  # Monday
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
FIELDS = dict(action="create", name="새벽 작업", service_id="builtin:studio", cron="0 1 * * *",
              start_day="2027-03-01", end_day="2027-03-01", exclusions="", mode="window",
              end_clock="08:00", minutes="60", minimum="15", marker="0", retries="0")


class SharedTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "test.sqlite3", POLICY)
        self.runtime = Builtins()
        self.scheduler = Scheduler(self.store, self.runtime)
        self.shared = self.scheduler.shared
        self.queue = GpuQueue(self.store, available=True, builtins=self.runtime.builtins)
        mocked = patch("platform_gpu_queue.utcnow", return_value=NOW)
        mocked.start()
        self.addCleanup(mocked.stop)

    def create(self, **changes):
        return self.shared.change(ADMIN, FIELDS | changes, NOW)

    def action(self, action, number=1, **more):
        return self.shared.change(ADMIN, dict(action=action, id=str(number), **more), NOW)

    def rows(self, table="leases"):
        with closing(self.store.connect()) as db:
            return db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()

    def register(self, job=False):
        self.store.register(MEMBER, SPEC | (dict(mode="job", port=None) if job else {}))
        self.store.decide(ADMIN, SPEC["id"], True)
        attest_gpu(self.store, SPEC["id"])

    def test_admin_only_and_strict_fields(self):
        with self.assertRaises(PermissionError):
            self.shared.change(MEMBER, FIELDS, NOW)
        with self.assertRaises(PermissionError):
            self.shared.snapshot(MEMBER)
        for invalid in [dict(owner_uid="override"), dict(command="true"), dict(cron="* * * * *"),
                        dict(minutes="121"), dict(minimum="60"), dict(mode="admin"), dict(retries="3"),
                        dict(start_day="2027-03-05"), dict(cron="0 0 * * 8"), dict(service_id="builtin:unknown"),
                        dict(cron="0 0 */0 * *"), dict(marker="1"), dict(end_clock="01:45")]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.create(**invalid)
        self.assertFalse(self.rows("shared_schedules"))

    def test_preview_repeat_horizon_exclusion_and_restart(self):
        config = dict(mode="fixed", cron="0 1 * * 1-5", end_day="2027-05-31", exclusions="2027-03-02")
        preview = self.create(action="preview", **config)["preview"]
        self.assertEqual(preview[1]["start"], "2027-03-03 01:00")
        self.assertFalse(self.rows("shared_runs"))
        self.create(**config)
        self.assertEqual(len(self.rows()), 9)
        self.scheduler.tick(NOW)
        new_worker = Scheduler(Store(self.store.path, POLICY), self.runtime)
        new_worker.recover_after_restart()
        new_worker.tick(NOW + 2 * HOUR)
        self.assertEqual(len(self.rows()), 10)
        self.assertFalse(self.runtime.calls)
        self.assertEqual(self.rows("shared_runs")[0]["state"], "missed")

    def test_member_conflict_rolls_back_whole_series(self):
        self.queue.request(MEMBER, "builtin:studio", 60, scheduled_at="2027-03-02T01:00")
        with self.assertRaisesRegex(ReservationRefused, "03-02"):
            self.create(mode="fixed", end_day="2027-03-03")
        self.assertFalse(self.rows("shared_schedules"))
        self.assertEqual(len(self.rows()), 1)

    def test_two_admins_cannot_double_book(self):
        def attempt(_):
            try:
                return self.create(mode="fixed")
            except ReservationRefused:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(bool(r) for r in pool.map(attempt, range(2))), 1)

    def test_fixed_shared_access_membership_and_extension(self):
        self.create(mode="fixed")
        self.runtime.is_current_member = Mock(return_value=False)
        view = self.queue.snapshot(MEMBER)
        booking = view["reservations"][0]
        self.assertTrue(booking["organization"])
        self.assertFalse(booking["can_manage"])
        self.assertNotIn("owner_uid", booking)
        self.assertTrue(booking["can_access"])
        self.assertIn("shared", [s["kind"] for s in lease_view(dict(view, ok=True), NOW)["slots"]])
        with self.assertRaises(PermissionError):
            self.queue.cancel(MEMBER, booking["id"])
        with self.assertRaises(ReservationRefused):
            self.queue.request(MEMBER, "builtin:studio", 30, scheduled_at="2027-03-01T01:00")
        self.scheduler.tick(NOW + HOUR)
        self.runtime.is_current_member.assert_not_called()
        self.runtime.ready = "ready"
        self.scheduler.tick(NOW + HOUR + MINUTE)
        lease = self.rows()[0]
        self.assertEqual((lease["owner_uid"], lease["status"]), (ORGANIZATION, "ready"))
        self.assertEqual(lease["expires_at"], timestamp(NOW + 2 * HOUR))
        with self.assertRaises(ExtensionRefused):
            self.store.extend(ADMIN, lease["id"], expected_extensions=0, now=NOW + HOUR + MINUTE)
        self.action("pause")
        self.assertEqual(self.rows()[0]["status"], "ready")

    def test_window_yields_to_members_and_fits_gap(self):
        self.create()
        self.assertFalse(self.rows())
        self.queue.request(MEMBER, "builtin:studio", 30, scheduled_at="2027-03-01T02:00")
        self.queue.request(OTHER, "builtin:studio", 15)
        self.scheduler.tick(NOW + HOUR)
        self.assertEqual(self.rows()[1]["status"], "starting")
        self.runtime.ready = "completed"
        self.scheduler.tick(NOW + HOUR + MINUTE)
        self.scheduler.tick(NOW + HOUR + 2 * MINUTE)
        lease = self.rows()[-1]
        self.assertEqual(lease["requested_minutes"], 48)
        self.assertEqual(lease["status"], "starting")
        self.scheduler.tick(NOW + HOUR + 5 * MINUTE)
        self.scheduler.tick(NOW + HOUR + 6 * MINUTE)
        self.assertEqual(self.rows("shared_runs")[0]["state"], "completed")
        self.assertEqual(self.shared.snapshot(ADMIN, NOW + 2 * HOUR)["daily"], 3)
        self.assertEqual(len(self.runtime.calls), 4)

    def test_overnight_and_deadline_move_once(self):
        self.create(mode="deadline", cron="0 23 * * *", end_clock="06:00")
        self.assertEqual(self.rows()[0]["scheduled_at"], timestamp(NOW + 28 * HOUR + 50 * MINUTE))
        self.scheduler.tick(NOW + 22 * HOUR)
        self.assertFalse(self.runtime.calls)
        self.scheduler.tick(NOW + 25 * HOUR)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]["scheduled_at"], timestamp(NOW + 25 * HOUR))
        self.assertFalse(self.queue.snapshot(MEMBER)["reservations"])

    def test_deadline_hold_protected_when_whole_job_does_not_fit(self):
        self.create(mode="deadline")
        self.queue.request(MEMBER, "builtin:studio", 30, scheduled_at="2027-03-01T01:30")
        self.scheduler.tick(NOW + HOUR)
        self.assertFalse(self.runtime.calls)
        self.assertEqual(self.rows()[0]["scheduled_at"], timestamp(NOW + 410 * MINUTE))
        self.scheduler.tick(NOW + 410 * MINUTE)
        self.assertEqual(self.rows()[0]["status"], "starting")

    def test_budget_counts_reserved_and_actual_weekly(self):
        self.shared.limits["max_weekly_gpu_minutes"] = 90
        self.create(mode="fixed")
        with self.assertRaisesRegex(ReservationRefused, "주간"):
            self.create(mode="fixed", cron="0 5 * * *")
        self.scheduler.tick(NOW + HOUR)
        self.runtime.ready = "completed"
        self.scheduler.tick(NOW + HOUR + 10 * MINUTE)
        self.create(mode="fixed", cron="0 5 * * *")
        self.assertEqual(self.shared.snapshot(ADMIN, NOW + 2 * HOUR)["weekly"], 10)

    def test_pause_resume_skip_and_extend(self):
        self.create(mode="fixed")
        self.action("extend", end_day="2027-03-02")
        self.action("skip")
        self.action("pause")
        self.assertFalse(self.queue.snapshot(MEMBER)["reservations"])
        self.action("resume")
        self.assertEqual(len(self.queue.snapshot(MEMBER)["reservations"]), 1)
        self.assertEqual(self.rows("shared_runs")[0]["state"], "skipped")
        self.assertEqual(len(self.rows("shared_audit")), 5)

    def test_single_manual_run_and_no_duplicate(self):
        self.create()
        self.action("run")
        with self.assertRaises(ReservationRefused):
            self.action("run")
        self.scheduler.tick(NOW)
        self.assertEqual(self.rows()[0]["status"], "starting")

    def test_registered_job_marker_and_approval_change(self):
        self.register(job=True)
        self.runtime.storage = Mock(limits={SPEC["id"]: 256})
        self.runtime.storage.pending.return_value = False
        self.create(service_id=SPEC["id"], marker="1", end_day="2027-03-02")
        self.scheduler.tick(NOW + HOUR)
        self.assertEqual(self.rows("shared_runs")[0]["state"], "skipped")
        self.runtime.storage.pending.return_value = True
        with self.store.transaction() as db:
            db.execute("DELETE FROM gpu_compatibility_checks")
        self.scheduler.tick(NOW + 25 * HOUR)
        self.assertEqual(self.rows("shared_runs")[1]["state"], "cancelled")
        self.assertFalse(self.runtime.calls)

    def test_web_service_requires_allowlist_and_current_approval(self):
        self.register()
        with self.assertRaises(ValueError):
            self.create(service_id=SPEC["id"])
        self.runtime.web_services = {SPEC["id"]}
        self.shared = SharedSchedules(self.store, self.runtime)
        self.create(service_id=SPEC["id"])
        self.scheduler = Scheduler(self.store, self.runtime)
        self.scheduler.tick(NOW + HOUR)
        self.assertEqual(self.rows()[0]["status"], "starting")
        self.assertEqual(self.runtime.calls[0][1], SPEC["id"])

    def test_retries_only_confirmed_failures_and_records_outbox(self):
        self.shared.limits["notify_uids"] = [ADMIN.uid]
        with self.store.transaction() as db:
            db.execute("INSERT INTO discord_links(owner_uid,discord_id,username,linked_at) VALUES (?, '123456789', 'admin', ?)",
                       (ADMIN.uid, timestamp(NOW)))
        self.store.set_notification_preferences(ADMIN, dict(lease_events=False, service_events=True))
        self.create(retries="1")
        self.runtime.ready = "failed"
        for minute in (60, 61, 62, 63, 64, 65):
            self.scheduler.tick(NOW + minute * MINUTE)
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.rows()[-1]["requested_minutes"], 59)
        self.assertEqual(self.rows("shared_runs")[0]["state"], "failed")
        self.assertEqual([r["event"] for r in self.rows("discord_outbox")], ["shared_failed"])

    def test_unknown_launch_stays_in_recovery(self):
        self.create(retries="2")
        self.runtime.start = Mock(side_effect=RuntimeError)
        for hour in (1, 2, 9):
            self.scheduler.tick(NOW + hour * HOUR)
        self.runtime.start.assert_called_once()
        self.assertEqual(self.rows()[0]["status"], "recovery_required")

    def test_predecessor_must_complete_on_the_same_local_date(self):
        self.create(cron="0 2 * * *")
        self.create(cron="0 1 * * *", after_id="1")
        self.scheduler.tick(NOW + HOUR)
        self.assertFalse(self.runtime.calls)
        self.scheduler.tick(NOW + 2 * HOUR)
        self.runtime.ready = "completed"
        self.scheduler.tick(NOW + 2 * HOUR + MINUTE)
        self.scheduler.tick(NOW + 2 * HOUR + 2 * MINUTE)
        self.assertEqual([r["shared_run_id"] for r in self.rows()], [1, 2])

    def test_deferred_early_start_restores_deadline_and_protects_hold(self):
        from platform_sandbox import StartDeferred
        self.create(mode="deadline")
        hold = self.rows()[0]["scheduled_at"]

        def defer(lease):
            with self.assertRaises(ReservationRefused):
                self.queue.request(MEMBER, "builtin:studio", 30, scheduled_at="2027-03-01T07:00")
            return True
        self.runtime.preflight = defer
        self.runtime.start = Mock(side_effect=StartDeferred("temporary"))
        self.scheduler.tick(NOW + HOUR)
        self.runtime.start.assert_called_once()
        self.assertEqual(self.rows()[0]["status"], "queued")
        self.assertEqual(self.rows()[0]["scheduled_at"], hold)
        self.assertIsNone(self.rows()[0]["shared_claimed_at"])

    def test_pause_resume_window_reuses_id_after_defer(self):
        from platform_sandbox import StartDeferred
        self.create()
        with patch.object(self.runtime, "start", side_effect=StartDeferred("temporary")):
            self.scheduler.tick(NOW + HOUR)
        self.assertEqual(self.rows("shared_runs")[0]["state"], "waiting")
        self.shared.change(ADMIN, dict(action="pause", id="1"), NOW + HOUR + MINUTE)
        self.shared.change(ADMIN, dict(action="resume", id="1"), NOW + HOUR + 2 * MINUTE)
        self.scheduler.tick(NOW + HOUR + 3 * MINUTE)
        self.assertEqual([r["shared_run_id"] for r in self.rows()], [1, 1])
        self.assertEqual(self.rows()[-1]["status"], "starting")

    def test_overnight_budget_splits_by_kst_day(self):
        self.shared.limits["max_daily_gpu_minutes"] = 60
        self.create(cron="30 23 * * *", mode="fixed")
        self.create(cron="0 19 * * *", mode="fixed", minutes="30")
        self.create(cron="0 2 * * *", mode="fixed", minutes="30", start_day="2027-03-02", end_day="2027-03-02")
        with self.assertRaisesRegex(ReservationRefused, "일일"):
            self.create(cron="0 4 * * *", mode="fixed", minutes="30")

    def test_disabled_policy_never_starts_old_booking(self):
        self.create(mode="fixed")
        self.shared.limits["enabled"] = False
        self.scheduler.tick(NOW + HOUR)
        self.assertFalse(self.runtime.calls)
        self.assertEqual(self.rows()[0]["status"], "cancelled")

    def test_pending_marker_does_not_follow_links(self):
        from platform_member_storage import MemberStorage, RuntimeRefused
        storage = MemberStorage("/tmp", {}, 123, 123)
        with TemporaryDirectory() as directory, patch.object(storage, "source", return_value=directory):
            marker = Path(directory) / ".gnuvil-ready"
            self.assertFalse(storage.pending("service"))
            marker.touch()
            self.assertTrue(storage.pending("service"))
            marker.rename(marker.with_name("other"))
            marker.symlink_to(marker.with_name("other"))
            with self.assertRaises(RuntimeRefused):
                storage.pending("service")

    def test_does_not_bypass_member_checks_or_accept_forged_binding(self):
        self.create(mode="fixed")
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET owner_uid=?", (MEMBER.uid,))
        self.scheduler.tick(NOW + HOUR)
        self.assertFalse(self.runtime.calls)
        self.assertEqual(self.rows()[0]["status"], "failed")
        self.runtime.is_current_member = Mock(return_value=False)
        self.queue.request(OTHER, "builtin:studio", 30)
        self.scheduler.tick(NOW + 2 * HOUR)
        self.runtime.is_current_member.assert_called_once_with(OTHER.uid)
        self.assertFalse(self.runtime.calls)

    def test_window_is_informational_and_hides_admin_metadata(self):
        self.create()
        view = self.queue.snapshot(MEMBER)
        self.assertNotIn(FIELDS["name"], str(view))
        self.assertNotIn(ADMIN.uid, str(view))
        self.assertEqual(view["shared_windows"], [{"service": "Studio", "start": timestamp(NOW + HOUR),
                                                   "end": timestamp(NOW + 470 * MINUTE)}])
        self.queue.request(MEMBER, "builtin:studio", 30, scheduled_at="2027-03-01T01:00")
        self.assertEqual(len(self.queue.snapshot(MEMBER)["reservations"]), 1)

    def test_late_deadline_never_force_stops_busy_service(self):
        self.create(mode="deadline")
        self.scheduler.tick(NOW + HOUR)
        self.runtime.ready = "ready"
        self.scheduler.tick(NOW + HOUR + MINUTE)
        self.scheduler.tick(NOW + 2 * HOUR)
        self.scheduler.tick(NOW + 9 * HOUR)
        self.assertEqual(self.rows()[0]["status"], "draining")
        self.assertEqual(self.rows("shared_runs")[0]["late"], 1)
        self.assertNotIn("stop", [call[0] for call in self.runtime.calls])

    def test_legacy_policy_is_off_and_bad_limits_fail_closed(self):
        from platform_state import validate_policy
        old = {k: v for k, v in POLICY.items() if k != "shared_schedules"}
        self.assertFalse(validate_policy(old)["shared_schedules"]["enabled"])
        for invalid in [{"enabled": 1}, {"enabled": True, "max_runtime_minutes": 0},
                        {"enabled": True, "notify_uids": ["x\ny"]}, {"enabled": True, "allow_shell": True}]:
            with self.assertRaises(ValueError):
                validate_policy(old | {"shared_schedules": invalid})

    def test_schedule_limit_also_applies_to_preview(self):
        self.shared.limits["max_active_schedules"] = 1
        self.create()
        for action in ("preview", "create"):
            with self.assertRaises(ReservationRefused):
                self.create(action=action, cron="0 3 * * *")
        self.assertEqual(len(self.rows("shared_schedules")), 1)

    def test_no_work_can_be_claimed_while_update_blocks_admission(self):
        from platform_update import UpdateRefused
        self.create()
        self.scheduler.updater = Mock()
        self.scheduler.updater.reservation_admission.side_effect = UpdateRefused()
        self.scheduler.tick(NOW + HOUR)
        self.assertFalse(self.rows())
        self.scheduler.updater = None
        self.scheduler.tick(NOW + HOUR + MINUTE)
        self.assertEqual(self.rows()[0]["status"], "starting")
