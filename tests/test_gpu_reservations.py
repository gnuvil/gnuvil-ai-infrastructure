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

    def test_active_extension_cannot_consume_reserved_turnaround(self):
        current = self.queue.request(MEMBER, "builtin:studio", 30)
        self.scheduler.tick(self.now)
        self.runtime.ready = "ready"
        self.scheduler.tick(self.now + timedelta(minutes=5))
        self.reserve(OTHER)
        with self.assertRaisesRegex(ValueError, "시간 지정 예약"):
            self.store.extend(MEMBER, current, expected_extensions=0, now=self.now + timedelta(minutes=10))
        self.assertIn("예약", self.queue.snapshot(MEMBER)["active"]["extend_block_reason"])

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

    def test_outbox_uses_preferences_and_records_reservation_lifecycle_once(self):
        with self.store.transaction() as db:
            db.execute("INSERT INTO discord_links(owner_uid, discord_id, username, linked_at) VALUES (?, ?, 'member', ?)",
                       (MEMBER.uid, "123456789012345678", timestamp(self.now)))
        self.store.set_notification_preferences(MEMBER, {"lease_events": True, "service_events": False})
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
