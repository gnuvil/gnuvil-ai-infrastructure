"""Reservation admission, lifecycle, rendering inputs and Discord events."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC, attest_gpu
from test_platform_scheduler import Runtime
from discord_outbox import Outbox
from platform_gpu_queue import GpuQueue
from platform_scheduler import Scheduler
from platform_state import KST, ReservationRefused, Store, timestamp


class Builtins(Runtime):
    builtins = {"studio": "Studio"}

    def start(self, lease):
        super().start(lease)
        return {"targets": {"studio": ["test-container"]}}


class ReservationTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "platform.sqlite3", POLICY)
        self.runtime = Builtins()
        self.queue = GpuQueue(self.store, available=True, builtins=self.runtime.builtins)
        self.scheduler = Scheduler(self.store, self.runtime)
        self.now = datetime(2026, 12, 6, tzinfo=timezone.utc)
        self.start = self.now + timedelta(hours=1)
        patcher = patch("platform_gpu_queue.utcnow", return_value=self.now)
        patcher.start()
        self.addCleanup(patcher.stop)

    def at(self, instant):
        return instant.astimezone(KST).strftime("%Y-%m-%dT%H:%M")

    def reserve(self, principal=MEMBER, instant=None, minutes=60):
        return self.queue.request(principal, "builtin:studio", minutes,
                                  scheduled_at=self.at(instant or self.start))

    def lease(self, lease_id):
        with closing(self.store.connect()) as db:
            return db.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()

    def opening(self, index=0, minutes=60):
        day = self.at(self.now)[:10]
        option = self.queue.availability(OTHER, day, minutes)["gaps"][index]
        return option["start"] + "|" + option["end"]

    def test_recommendation_preserves_earlier_choices(self):
        self.reserve()
        day = "2026-12-06"
        data = self.queue.availability(OTHER, day, 15)
        self.assertEqual(data["step"], 15)
        self.assertEqual([s["start"][-5:] for s in data["slots"][:3]],
                         ["09:15", "09:30", "11:15"])
        self.assertEqual(data["recommended"], day + "T11:15")
        self.assertIsNone(self.queue.availability(OTHER, day, 480)["recommended"])

    def test_long_bookings_offer_next_day_after_return(self):
        start = self.now + timedelta(hours=7, minutes=15)
        self.reserve(instant=start, minutes=240)
        self.reserve(instant=self.now + timedelta(hours=12), minutes=240)
        with patch("platform_gpu_queue.utcnow", return_value=start - timedelta(minutes=15)):
            today = self.queue.availability(OTHER, "2026-12-06", 120)
            self.assertFalse(today["slots"])
            self.assertEqual(today["next_start"], "2026-12-07T01:15")
            tomorrow = self.queue.availability(OTHER, "2026-12-07", 120)
            self.assertEqual(tomorrow["slots"][0]["start"], today["next_start"])
            self.assertIsNone(tomorrow["next_start"])
            self.assertIsNone(self.queue.availability(OTHER, "2026-12-06", 15)["next_start"])

    def test_quarter_hour_durations_and_start_alignment(self):
        day = "2026-12-06"
        for minutes in range(15, 241, 15):
            with self.subTest(minutes=minutes):
                slots = self.queue.availability(OTHER, day, minutes)["slots"]
                self.assertEqual(slots[0]["start"], day + "T09:15")
        with self.assertRaises(ReservationRefused):
            self.reserve(instant=self.now + timedelta(minutes=10), minutes=45)
        lease_id = self.reserve(instant=self.now + timedelta(minutes=15), minutes=90)
        self.assertEqual(self.lease(lease_id)["requested_minutes"], 90)

    def test_multi_booking_windows_include_turnaround_and_do_not_merge_gaps(self):
        for hour in (1, 3, 6):
            self.reserve(instant=self.now + timedelta(hours=hour))
        day = self.at(self.now)[:10]
        view = self.queue.availability(OTHER, day, 60)
        self.assertEqual([g["minutes"] for g in view["gaps"]], [45, 35, 95, None])
        self.assertEqual([g["fits"] for g in view["gaps"]], [False, False, True, True])
        self.assertEqual([s["start"] for s in view["slots"]][:2], [day + "T13:15", day + "T13:30"])
        self.assertEqual(sum(s["kind"] == "reserved" for s in view["segments"]), 3)
        self.assertIn("buffer", {s["kind"] for s in view["segments"]})
        job = dict(service_id="builtin:studio", minutes=60)
        first = self.queue.snapshot(OTHER, preview=job)["preview"]
        self.assertEqual(first["estimated_start_at"], timestamp(self.now + timedelta(minutes=255)))
        gap = self.opening(1)
        preview = self.queue.snapshot(OTHER, preview=dict(job, duration_mode="gap", gap=gap))["preview"]
        self.assertEqual(preview["estimated_minutes"], 35)
        self.assertEqual(preview["estimated_start_at"], gap.split("|")[0])

    def test_gap_respects_both_boundaries_even_after_cancellations(self):
        earlier = self.reserve()
        later = self.reserve(instant=self.now + timedelta(hours=3))
        slot = self.opening(1)
        job = self.queue.request(OTHER, "builtin:studio", 60, duration_mode="gap", gap=slot)
        self.queue.cancel(MEMBER, earlier)
        self.queue.cancel(MEMBER, later)
        self.scheduler.tick(self.now)
        self.assertEqual(self.lease(job)["status"], "queued")
        self.scheduler.tick(self.now + timedelta(minutes=130))
        self.assertEqual(self.lease(job)["status"], "starting")
        self.runtime.ready = "ready"
        self.scheduler.tick(self.now + timedelta(minutes=131))
        self.assertEqual(self.lease(job)["status"], "starting")
        self.scheduler.tick(self.now + timedelta(minutes=136))
        self.assertEqual(self.lease(job)["allocated_minutes"], 34)
        self.assertEqual(self.lease(job)["expires_at"], slot.split("|")[1])
        with self.assertRaisesRegex(ValueError, "빈 구간"):
            self.store.extend(OTHER, job, expected_extensions=0, now=self.now + timedelta(minutes=137))

    def test_gap_cannot_roll_over_if_gpu_never_frees(self):
        self.reserve()
        job = self.queue.request(OTHER, "builtin:studio", 60, duration_mode="gap", gap=self.opening())
        self.runtime.idle = False
        self.scheduler.tick(self.now + timedelta(minutes=31))
        self.assertEqual(self.lease(job)["status"], "cancelled")
        self.runtime.idle = True
        self.scheduler.tick(self.now + timedelta(hours=3))
        self.assertEqual(self.lease(job)["status"], "cancelled")

    def test_gap_is_rechecked_after_slow_startup(self):
        self.reserve()
        job = self.queue.request(OTHER, "builtin:studio", 60, duration_mode="gap", gap=self.opening())
        self.scheduler.tick(self.now)
        self.runtime.ready = "ready"
        self.scheduler.tick(self.now + timedelta(minutes=36))
        self.assertEqual(self.lease(job)["status"], "draining")
        self.assertIsNone(self.lease(job)["started_at"])

    def test_exact_minimum_and_unfinished_startup(self):
        self.reserve()
        job = self.queue.request(OTHER, "builtin:studio", 60, duration_mode="gap", gap=self.opening())
        self.scheduler.tick(self.now + timedelta(minutes=30))
        self.assertEqual(self.lease(job)["status"], "starting")
        self.scheduler.tick(self.now + timedelta(minutes=36))
        self.assertEqual(self.lease(job)["status"], "draining")
        self.assertIsNone(self.lease(job)["started_at"])

    def test_until_cannot_fall_through_to_later_opening(self):
        self.reserve()
        self.reserve(instant=self.now + timedelta(hours=3))
        with patch("platform_gpu_queue.utcnow", return_value=self.now + timedelta(minutes=42)):
            with self.assertRaises(ReservationRefused):
                self.queue.request(OTHER, "builtin:studio", 60, duration_mode="until")

    def test_stale_gap_rejected_after_queue_change(self):
        self.reserve()
        old = self.opening()
        self.queue.request(MEMBER, "builtin:studio", 15)
        with self.assertRaises(ReservationRefused):
            self.queue.request(OTHER, "builtin:studio", 60, duration_mode="gap", gap=old)
        fresh = self.opening()
        self.assertNotEqual(old, fresh)
        job = self.queue.request(OTHER, "builtin:studio", 60, duration_mode="gap", gap=fresh)
        self.assertEqual(self.lease(job)["gap_end"], fresh.split("|")[1])

    def test_polystrata_reservation_waits_for_ram_without_losing_its_slot(self):
        self.runtime.builtins = {"polystrata": "PolyStrata", "studio": "Studio"}
        self.runtime.start_delay = Mock(return_value="low RAM")
        queue = GpuQueue(self.store, available=True, builtins=self.runtime.builtins)
        self.runtime.idle = False
        booked = queue.request(MEMBER, "builtin:polystrata", 60, scheduled_at=self.at(self.start))
        self.scheduler.tick(self.now)
        self.runtime.start_delay.assert_not_called()
        self.runtime.idle = True
        other = queue.request(OTHER, "builtin:studio", 30)
        for minute in (0, 1):
            self.scheduler.tick(self.start + timedelta(minutes=minute))
            self.assertEqual(self.lease(booked)["status"], "queued")
            self.assertEqual(self.lease(booked)["reservation_delay"], "low RAM")
            self.assertEqual(self.lease(other)["status"], "queued")
        self.runtime.start_delay.return_value = None
        self.scheduler.tick(self.start + timedelta(minutes=2))
        self.assertEqual(self.lease(booked)["status"], "starting")
        self.assertIsNone(self.lease(booked)["reservation_delay"])

    def test_memory_drop_at_launch_returns_request_to_queue(self):
        from platform_sandbox import StartDeferred
        self.runtime.builtins = {"strata": "Strata"}
        queue = GpuQueue(self.store, available=True, builtins=self.runtime.builtins)
        lease_id = queue.request(MEMBER, "builtin:strata", 30)
        with patch.object(self.runtime, "start", side_effect=StartDeferred("low RAM")):
            self.scheduler.tick(self.now)
        self.assertEqual(self.lease(lease_id)["status"], "queued")
        self.scheduler.tick(self.now + timedelta(seconds=10))
        self.assertEqual(self.lease(lease_id)["status"], "starting")

    def test_concurrent_booking_and_turnaround_apply_to_all_users(self):
        def request(person):
            try:
                return self.reserve(person)
            except ReservationRefused:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(bool(value) for value in pool.map(request, (MEMBER, OTHER))), 1)
        with self.assertRaisesRegex(ReservationRefused, "겹칩니다"):
            self.reserve(instant=self.start + timedelta(hours=1))
        second = self.reserve(instant=self.start + timedelta(minutes=90))
        slots = self.queue.availability(OTHER, "2026-12-06", 60)["slots"]
        self.assertNotIn(self.at(self.start), {item["start"] for item in slots})
        with self.assertRaises(PermissionError):
            self.queue.cancel(OTHER, second)
        self.queue.cancel(MEMBER, second)
        self.assertEqual(self.lease(second)["status"], "cancelled")

    def test_eight_hour_reservations_use_overnight_start_times_in_kst(self):
        day = "2026-12-07"
        slots = self.queue.availability(MEMBER, day, 480)["slots"]
        self.assertEqual([slot["start"] for slot in slots],
                         [f"{day}T{hour:02d}:{minute:02d}" for hour in range(5) for minute in (0, 15, 30, 45)])
        candidate = {"service_id": "builtin:studio", "minutes": 480}
        for time in ("05:00", "23:30"):
            with self.subTest(time=time):
                scheduled_at = f"{day}T{time}"
                with self.assertRaisesRegex(ReservationRefused, "8시간 예약"):
                    self.queue.snapshot(MEMBER, preview={**candidate, "scheduled_at": scheduled_at})
                with self.assertRaisesRegex(ReservationRefused, "8시간 예약"):
                    self.queue.request(MEMBER, "builtin:studio", 480, scheduled_at=scheduled_at)
        scheduled_at = f"{day}T04:45"
        preview = self.queue.snapshot(MEMBER, preview={**candidate, "scheduled_at": scheduled_at})["preview"]
        lease_id = self.queue.request(MEMBER, "builtin:studio", 480, scheduled_at=scheduled_at)
        self.assertEqual(preview["estimated_end_at"], timestamp(datetime(2026, 12, 7, 12, 45, tzinfo=KST)))
        self.assertEqual(self.lease(lease_id)["scheduled_at"], preview["estimated_start_at"])

    def test_fifteen_minute_reservation_is_available_after_five(self):
        day = "2026-12-07"
        start = f"{day}T05:00"
        slot = {"start": start, "end": f"{day}T05:15"}
        self.assertIn(slot, self.queue.availability(MEMBER, day, 15)["slots"])
        lease_id = self.queue.request(MEMBER, "builtin:studio", 15, scheduled_at=start)
        self.assertEqual(self.lease(lease_id)["requested_minutes"], 15)

    def test_gap_fills_with_first_fitting_request_and_scheduled_end_is_fixed(self):
        long = self.queue.request(MEMBER, "builtin:studio", 120)
        short = self.queue.request(OTHER, "builtin:studio", 30)
        booked = self.reserve()
        self.scheduler.tick(self.now)
        self.assertEqual(self.lease(long)["status"], "queued")
        self.assertEqual(self.lease(short)["status"], "starting")
        self.runtime.ready = "ready"
        self.scheduler.tick(self.now + timedelta(minutes=2))
        self.queue.release(OTHER, short)
        self.runtime.drain_result = "idle"
        self.scheduler.tick(self.start - timedelta(minutes=2))
        self.scheduler.tick(self.start - timedelta(minutes=1))
        self.scheduler.tick(self.start)
        self.assertEqual(self.lease(booked)["status"], "starting")
        self.scheduler.tick(self.start + timedelta(minutes=3))
        self.assertEqual(self.lease(booked)["expires_at"], timestamp(self.start + timedelta(hours=1)))

    def test_preview_backfills_without_moving_older_request_and_matches_execution(self):
        older = self.queue.request(MEMBER, "builtin:studio", 120)
        self.reserve()
        before = self.queue.snapshot(OTHER)["waiting"][0]["estimated_start_at"]
        candidate = {"service_id": "builtin:studio", "minutes": 60,
                     "duration_mode": "flexible", "minimum_minutes": 30}
        view = self.queue.snapshot(OTHER, preview=candidate)
        self.assertEqual(view["waiting"][0]["estimated_start_at"], before)
        self.assertEqual(len(view["waiting"]), 1)
        self.assertEqual(view["preview"]["estimated_minutes"], 45)
        self.assertEqual(view["preview"]["estimated_start_at"], timestamp(self.now + timedelta(minutes=5)))
        self.assertEqual(view["preview"]["estimated_end_at"], timestamp(self.start - timedelta(minutes=10)))
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM leases").fetchone()[0], 2)
        lease_id = self.queue.request(OTHER, "builtin:studio", 60, duration_mode="flexible", minimum_minutes=30)
        self.scheduler.tick(self.now)
        self.assertEqual(self.lease(older)["status"], "queued")
        self.runtime.ready = "ready"
        self.scheduler.tick(self.now + timedelta(minutes=5))
        self.assertEqual(self.lease(lease_id)["allocated_minutes"], 45)
        self.assertEqual(self.lease(lease_id)["expires_at"], view["preview"]["estimated_end_at"])

    def test_until_uses_gap_and_refuses_without_upcoming_reservation(self):
        args = {"service_id": "builtin:studio", "minutes": 60, "duration_mode": "until"}
        with self.assertRaisesRegex(ReservationRefused, "다가오는 확정 예약"):
            self.queue.snapshot(OTHER, preview=args)
        self.reserve()
        self.assertEqual(self.queue.snapshot(OTHER, preview=args)["preview"]["estimated_minutes"], 45)
        fixed = self.queue.snapshot(OTHER, preview={**args, "duration_mode": "fixed"})["preview"]
        self.assertTrue(fixed["after_reservation"])
        self.assertEqual(fixed["estimated_minutes"], 60)
        minimum = self.queue.snapshot(OTHER, preview={**args, "duration_mode": "flexible", "minimum_minutes": 50})["preview"]
        self.assertTrue(minimum["after_reservation"])
        self.assertEqual(minimum["estimated_minutes"], 60)

    def test_unexpected_startup_delay_does_not_shorten_fixed_lease(self):
        lease_id = self.queue.request(OTHER, "builtin:studio", 30)
        self.reserve()
        self.scheduler.tick(self.now)
        self.runtime.ready = "ready"
        self.scheduler.tick(self.start - timedelta(minutes=20))
        self.assertEqual(self.lease(lease_id)["status"], "draining")
        self.assertIsNone(self.lease(lease_id)["started_at"])

    def test_delayed_and_missed_reservation_never_starts_on_unknown_gpu(self):
        booked = self.reserve()
        with patch.object(self.runtime, "gpu_idle", side_effect=OSError):
            self.scheduler.tick(self.start)
            self.scheduler.tick(self.start + timedelta(minutes=1))
            self.assertEqual(self.lease(booked)["status"], "queued")
            self.assertIn("유휴 상태", self.lease(booked)["reservation_delay"])
            self.scheduler.tick(self.start + timedelta(hours=1))
        self.assertEqual(self.lease(booked)["status"], "failed")
        self.assertEqual(self.runtime.calls, [])

    def test_advance_keeps_one_running_lease_and_spends_extension_budget(self):
        booking = self.reserve(minutes=120)
        offered = self.queue.snapshot(MEMBER)["reservations"][0]
        self.assertEqual(offered["advance_minutes"], 60)
        self.assertNotIn("advance_minutes", self.queue.snapshot(OTHER)["reservations"][0])
        with self.assertRaises(PermissionError):
            self.queue.advance(OTHER, booking)
        self.queue.advance(MEMBER, booking)
        with self.assertRaises(ReservationRefused):
            self.queue.advance(MEMBER, booking)
        self.scheduler.tick(self.now)
        self.runtime.ready = "ready"
        self.scheduler.tick(self.now + timedelta(minutes=1))
        self.assertEqual(self.lease(booking)["expires_at"], timestamp(self.start + timedelta(hours=2)))
        self.assertEqual(self.queue.snapshot(MEMBER)["active"]["extension_options"], [1, 2])
        self.store.extend(MEMBER, booking, expected_extensions=2, now=self.now, units=2)
        self.scheduler.tick(self.start + timedelta(hours=2))
        self.assertEqual(self.lease(booking)["status"], "ready")
        self.assertEqual(self.lease(booking)["expires_at"], timestamp(self.start + timedelta(hours=3)))
        self.assertFalse(any(call[0] in ("stop", "drain") for call in self.runtime.calls))
        with self.assertRaisesRegex(ValueError, "한도"):
            self.store.extend(MEMBER, booking, expected_extensions=4, now=self.now)

    def test_advance_rechecks_competing_request_and_time_limit(self):
        booking = self.reserve(instant=self.now + timedelta(minutes=135))
        with self.assertRaises(ReservationRefused):
            self.queue.advance(MEMBER, booking)
        with patch("platform_gpu_queue.utcnow", return_value=self.now + timedelta(minutes=31, seconds=20)):
            item = self.queue.snapshot(MEMBER)["reservations"][0]
            self.assertEqual((item["advance_minutes"], item["advance_cost"]), (103, 120))
            self.queue.request(OTHER, "builtin:studio", 30)
            with self.assertRaises(ReservationRefused):
                self.queue.advance(MEMBER, booking)
            self.assertEqual(self.lease(booking)["scheduled_at"], timestamp(self.now + timedelta(minutes=135)))

    def test_long_extension_checks_entire_interval_and_rejects_invalid_units(self):
        job = self.queue.request(MEMBER, "builtin:studio", 120)
        self.reserve(OTHER, instant=self.now + timedelta(minutes=195))
        self.scheduler.tick(self.now)
        self.runtime.ready = "ready"
        self.scheduler.tick(self.now + timedelta(minutes=1))
        self.assertEqual(self.queue.snapshot(MEMBER)["active"]["extension_options"], [1, 2])
        for units in (0, True, -1, 3, 5, 4):
            with self.assertRaises(ValueError):
                self.store.extend(MEMBER, job, expected_extensions=0, now=self.now, units=units)
        self.assertEqual(self.lease(job)["extensions"], 0)

    def test_active_extension_cannot_consume_reserved_turnaround(self):
        current = self.queue.request(MEMBER, "builtin:studio", 30)
        self.scheduler.tick(self.now)
        self.runtime.ready = "ready"
        self.scheduler.tick(self.now + timedelta(minutes=5))
        self.reserve(OTHER)
        with self.assertRaisesRegex(ValueError, "시간 지정 예약"):
            self.store.extend(MEMBER, current, expected_extensions=0, now=self.now + timedelta(minutes=10))
        self.assertIn("예약", self.queue.snapshot(MEMBER)["active"]["extend_block_reason"])

    def test_member_service_gap_uses_the_same_deadline(self):
        self.store.register(MEMBER, {**SPEC, "mode": "job", "port": None})
        self.store.decide(ADMIN, SPEC["id"], True)
        attest_gpu(self.store, SPEC["id"])
        self.reserve(OTHER)
        value = self.opening()
        with patch("platform_state.utcnow", return_value=self.now):
            job = self.queue.request(MEMBER, SPEC["id"], 60, duration_mode="gap", gap=value)
        self.assertEqual(self.lease(job)["gap_end"], value.split("|")[1])

    def test_member_service_reservations_share_policy_and_revision_binding(self):
        self.store.register(MEMBER, {**SPEC, "mode": "job", "port": None})
        self.store.decide(ADMIN, SPEC["id"], True)
        attest_gpu(self.store, SPEC["id"])
        with patch("platform_state.utcnow", return_value=self.now):
            with self.assertRaises(PermissionError):
                self.queue.request(OTHER, SPEC["id"], 60, scheduled_at=self.at(self.start))
            ids = [self.queue.request(MEMBER, SPEC["id"], 60, scheduled_at=self.at(self.start + timedelta(hours=2 * offset)))
                   for offset in range(3)]
            with self.assertRaisesRegex(ReservationRefused, "예약 수"):
                self.queue.request(MEMBER, SPEC["id"], 60, scheduled_at=self.at(self.start + timedelta(hours=6)))
        with closing(self.store.connect()) as db:
            bound = db.execute("SELECT lease_id FROM gpu_lease_bindings ORDER BY lease_id").fetchall()
        self.assertEqual([row["lease_id"] for row in bound], ids)

    def enable_notifications(self):
        with self.store.transaction() as db:
            db.execute("INSERT INTO discord_links(owner_uid, discord_id, username, linked_at) VALUES (?, ?, 'member', ?)",
                       (MEMBER.uid, "123456789012345678", timestamp(self.now)))
        self.store.set_notification_preferences(MEMBER, {"lease_events": True, "service_events": False})

    def prepare_return(self):
        self.enable_notifications()
        booked = self.reserve()
        client = Mock()
        outbox = Outbox(self.store, client, None, portal_origin="https://ai.gnuvil.org")
        self.assertTrue(outbox.deliver_one(self.now))
        client.reset_mock()
        job = self.queue.request(OTHER, "builtin:studio", 30)
        self.scheduler.tick(self.now)
        self.runtime.ready = "ready"
        self.scheduler.tick(self.now + timedelta(minutes=1))
        self.queue.release(OTHER, job)
        self.runtime.drain_result = "idle"
        self.scheduler.tick(self.now + timedelta(minutes=2))
        self.assertFalse(outbox.deliver_one(self.now + timedelta(minutes=2)))
        return booked, client, outbox

    def test_early_return_offers_gap_without_moving_booking(self):
        booked, client, outbox = self.prepare_return()
        self.scheduler.tick(self.now + timedelta(minutes=3))
        now = self.now + timedelta(minutes=5)
        self.scheduler.tick(now)
        self.assertTrue(outbox.deliver_one(now))
        self.assertFalse(outbox.deliver_one(now))
        client.send_dm.assert_called_once()
        message = client.send_dm.call_args.kwargs
        embed = message["embeds"][0]
        self.assertIn("일찍 반환", embed["title"])
        self.assertIn("지금부터 이어서 사용", embed["description"])
        self.assertIn("#gpu-reservations", message["buttons"][0]["url"])
        self.assertEqual(self.lease(booked)["scheduled_at"], timestamp(self.start))
        self.assertEqual(self.lease(booked)["status"], "queued")

    def test_early_return_rechecks_queue_before_delivery(self):
        _, client, outbox = self.prepare_return()
        now = self.now + timedelta(minutes=3)
        self.scheduler.tick(now)
        self.queue.request(OTHER, "builtin:studio", 15)
        self.assertTrue(outbox.deliver_one(now))
        client.send_dm.assert_not_called()

    def test_no_early_notice_if_queue_fills_opening(self):
        _, client, outbox = self.prepare_return()
        self.queue.request(ADMIN, "builtin:studio", 15)
        now = self.now + timedelta(minutes=3)
        self.scheduler.tick(now)
        self.assertFalse(outbox.deliver_one(now))
        client.send_dm.assert_not_called()

    def test_early_notice_expires_when_gap_too_short(self):
        _, client, outbox = self.prepare_return()
        self.scheduler.tick(self.now + timedelta(minutes=3))
        self.assertTrue(outbox.deliver_one(self.now + timedelta(minutes=31)))
        client.send_dm.assert_not_called()

    def test_no_early_notice_if_gpu_return_uncertain(self):
        _, client, outbox = self.prepare_return()
        self.runtime.idle = False
        now = self.now + timedelta(minutes=3)
        self.scheduler.tick(now)
        self.assertFalse(outbox.deliver_one(now))
        client.send_dm.assert_not_called()

    def test_outbox_uses_preferences_and_records_reservation_lifecycle_once(self):
        self.enable_notifications()
        booked = self.reserve()
        for offset in (14, 13):
            self.scheduler.tick(self.start - timedelta(minutes=offset))
        client = Mock()
        outbox = Outbox(self.store, client, None, portal_origin="https://ai.gnuvil.org")
        for expected in ("등록", "임박"):
            self.assertTrue(outbox.deliver_one(self.start - timedelta(minutes=12)))
            embed = client.send_dm.call_args.kwargs["embeds"][0]
            self.assertIn(expected, embed["title"])
            self.assertIn("예약 시작", [field["name"] for field in embed["fields"]])
        self.assertFalse(outbox.deliver_one(self.start - timedelta(minutes=12)))
        self.runtime.idle = False
        self.scheduler.tick(self.start)
        self.scheduler.tick(self.start + timedelta(minutes=1))
        self.assertTrue(outbox.deliver_one(self.start + timedelta(minutes=1)))
        self.assertIn("지연", client.send_dm.call_args.kwargs["embeds"][0]["title"])
        self.assertFalse(outbox.deliver_one(self.start + timedelta(minutes=1)))
        self.queue.cancel(MEMBER, booked)
        self.assertTrue(outbox.deliver_one(self.start + timedelta(minutes=2)))
        self.assertIn("취소", client.send_dm.call_args.kwargs["embeds"][0]["title"])
