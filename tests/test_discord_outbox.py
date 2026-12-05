"""Outbox integration with a test database and simulated Discord delivery."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from datetime import timedelta
from unittest.mock import Mock

from test_platform_discord_control import ButtonTests
from discord_bot_client import DeliveryError, DeliveryRateLimited
from discord_outbox import Outbox
from platform_state import timestamp


class OutboxTests(ButtonTests):
    def prepare(self):
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='starting' WHERE id=?", (self.lease,))
        self.store.set_notification_preferences(self.store_principal(), {'job_events': True, 'lease_events': True, 'service_events': False})
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready' WHERE id=?", (self.lease,))
        self.client = Mock()
        self.outbox = Outbox(self.store, self.client, self.buttons)

    def store_principal(self):
        from test_platform_state import MEMBER
        return MEMBER

    def test_gpu_queue_and_recovery_notifications(self):
        from test_platform_state import ADMIN, MEMBER, SPEC, attest_gpu

        self.store.set_notification_preferences(MEMBER, {"job_events": False, "lease_events": True, "service_events": False})
        self.store.register(MEMBER, {**SPEC, "id": "next-gpu"})
        self.store.decide(ADMIN, "next-gpu", True)
        attest_gpu(self.store, "next-gpu")
        next_lease = self.store.request_lease(MEMBER, "next-gpu", "next-gpu", 60)
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='completed' WHERE id=?", (self.lease,))
            db.execute("UPDATE leases SET status='starting' WHERE id=?", (next_lease,))
            db.execute("UPDATE leases SET status='recovery_required' WHERE id=?", (next_lease,))
            db.execute("UPDATE leases SET status='recovery_required' WHERE id=?", (next_lease,))
        client = Mock()
        worker = Outbox(self.store, client, self.buttons)
        for message in ("대기열에 등록", "작업이 완료", "작업을 시작", "운영진 확인"):
            self.assertTrue(worker.deliver_one(self.now))
            self.assertIn(message, client.send_dm.call_args.args[1])
            self.assertEqual(client.send_dm.call_args.kwargs["buttons"], [])
        self.assertFalse(worker.deliver_one(self.now))

    def test_event_delivery_has_signed_buttons_and_retry(self):
        self.prepare()
        self.client.send_dm.side_effect = [DeliveryError(), '123456789012345678']
        self.assertTrue(self.outbox.deliver_one(self.now))
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM discord_outbox').fetchone()
            self.assertEqual((row['attempts'], row['last_error']), (1, 'delivery_failed'))
        self.assertFalse(self.outbox.deliver_one(self.now))
        self.assertTrue(self.outbox.deliver_one(self.now + timedelta(seconds=31)))
        self.assertEqual(len(self.client.send_dm.call_args.kwargs['buttons']), 2)
        with self.store.connect() as db:
            self.assertIsNotNone(db.execute('SELECT delivered_at FROM discord_outbox').fetchone()[0])

    def test_expiry_reminders_are_sent_once_with_controls(self):
        self.prepare()
        self.assertTrue(self.outbox.deliver_one(self.now))
        for elapsed, remaining in ((30, 30), (50, 10), (59, 1)):
            with self.subTest(remaining=remaining):
                now = self.now + timedelta(minutes=elapsed)
                self.assertTrue(self.outbox.deliver_one(now))
                self.assertIn(f"{remaining}분 이내", self.client.send_dm.call_args.args[1])
                self.assertEqual(len(self.client.send_dm.call_args.kwargs["buttons"]), 2)
                self.assertFalse(self.outbox.deliver_one(now))

    def test_reminder_retry_is_skipped_after_lease_extension(self):
        self.prepare()
        self.assertTrue(self.outbox.deliver_one(self.now))
        self.client.send_dm.side_effect = DeliveryError()
        warning_time = self.now + timedelta(minutes=30)
        self.assertTrue(self.outbox.deliver_one(warning_time))
        self.store.extend(self.store_principal(), self.lease, expected_extensions=0, now=warning_time)
        self.client.send_dm.reset_mock(side_effect=True)
        self.assertTrue(self.outbox.deliver_one(warning_time + timedelta(seconds=31)))
        self.client.send_dm.assert_not_called()
        with self.store.connect() as db:
            row = db.execute("SELECT last_error FROM discord_outbox WHERE event='expiring'").fetchone()
            self.assertEqual(row["last_error"], "stale")
        self.assertTrue(self.outbox.deliver_one(warning_time + timedelta(seconds=31)))
        self.assertIn("GPU 사용권이 연장", self.client.send_dm.call_args.args[1])
        self.assertEqual(len(self.client.send_dm.call_args.kwargs["buttons"]), 2)

    def test_test_message_needs_link_but_not_optional_preferences(self):
        with self.store.transaction() as db:
            db.execute("INSERT INTO discord_outbox(owner_uid,category,object_id,event) VALUES (?, 'test', 0, 'test')", (self.store_principal().uid,))
        client = Mock()
        Outbox(self.store, client, None).deliver_one(self.now)
        self.assertEqual(client.send_dm.call_args.args[0], self.discord)
        self.assertEqual(client.send_dm.call_args.kwargs['buttons'], [])

    def test_service_decision_uses_service_preference(self):
        from test_platform_state import ADMIN, MEMBER, SPEC
        self.store.set_notification_preferences(MEMBER, {"job_events": False, "lease_events": False, "service_events": True})
        self.store.register(MEMBER, {**SPEC, "id": "next-service"})
        self.store.decide(ADMIN, "next-service", True)
        client = Mock()
        self.assertTrue(Outbox(self.store, client, None).deliver_one(self.now))
        self.assertIn("서비스 등록이 승인", client.send_dm.call_args.args[1])

    def test_rate_limit_persists_retry_and_global_cooldown_blocks_other_notices(self):
        self.prepare()
        with self.store.transaction() as db:
            db.execute("INSERT INTO discord_outbox(owner_uid,category,object_id,event) VALUES (?, 'test', 0, 'test')",
                       (self.store_principal().uid,))
        self.client.send_dm.side_effect = [DeliveryRateLimited(70.5, global_limit=True), "test", "ready"]
        self.assertTrue(self.outbox.deliver_one(self.now))
        with self.store.connect() as db:
            notice = db.execute("SELECT next_attempt FROM discord_outbox WHERE event='ready'").fetchone()
        self.assertEqual(notice["next_attempt"], timestamp(self.now + timedelta(seconds=70.5)))
        self.assertFalse(self.outbox.deliver_one(self.now + timedelta(seconds=60)))
        self.assertEqual(self.client.send_dm.call_count, 1)
        self.assertTrue(self.outbox.deliver_one(self.now + timedelta(seconds=71)))

    def test_delivery_exhaustion_stops_retrying(self):
        from discord_outbox import MAX_ATTEMPTS
        self.prepare()
        self.client.send_dm.side_effect = DeliveryError()
        with self.store.transaction() as db:
            db.execute("UPDATE discord_outbox SET attempts=?", (MAX_ATTEMPTS - 1,))
        self.assertTrue(self.outbox.deliver_one(self.now))
        self.assertFalse(self.outbox.deliver_one(self.now + timedelta(days=1)))
        with self.store.connect() as db:
            row = db.execute("SELECT attempts, last_error, delivered_at FROM discord_outbox").fetchone()
            self.assertEqual((row["attempts"], row["last_error"]), (MAX_ATTEMPTS, "delivery_abandoned"))
            self.assertIsNotNone(row["delivered_at"])

    def test_relink_cannot_deliver_previous_account_notices(self):
        from platform_discord import DiscordLinks
        self.prepare()
        principal = self.store_principal()
        DiscordLinks(self.store, None).unlink(principal)
        with self.store.transaction() as db:
            db.execute("INSERT INTO discord_links VALUES (?,?,?,?)",
                       (principal.uid, "987654321098765432", "other", timestamp(self.now)))
        self.assertFalse(self.outbox.deliver_one(self.now))
        self.client.send_dm.assert_not_called()

    def test_unlink_prevents_pending_delivery(self):
        self.prepare()
        with self.store.transaction() as db:
            db.execute('DELETE FROM discord_links')
        self.outbox.deliver_one(self.now)
        self.client.send_dm.assert_not_called()

    def test_transaction_rollback_does_not_create_event(self):
        self.store.set_notification_preferences(self.store_principal(), {'job_events': True, 'lease_events': True, 'service_events': False})
        try:
            with self.store.transaction() as db:
                db.execute("UPDATE leases SET status='completed' WHERE id=?", (self.lease,))
                raise RuntimeError()
        except RuntimeError:
            pass
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM discord_outbox').fetchone()[0], 0)
