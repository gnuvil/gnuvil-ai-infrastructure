"""Outbox integration with a test database and simulated Discord delivery."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from datetime import timedelta
from unittest.mock import Mock

from test_platform_discord_control import ButtonTests
from discord_bot_client import DeliveryError
from discord_outbox import Outbox
from platform_state import timestamp


class OutboxTests(ButtonTests):
    def prepare(self):
        self.store.set_notification_preferences(self.store_principal(), {'job_events': True, 'lease_events': True, 'service_events': False})
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='starting' WHERE id=?", (self.lease,))
            db.execute("UPDATE leases SET status='ready' WHERE id=?", (self.lease,))
        self.client = Mock()
        self.outbox = Outbox(self.store, self.client, self.buttons)

    def store_principal(self):
        from test_platform_state import MEMBER
        return MEMBER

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

    def test_test_message_needs_link_but_not_optional_preferences(self):
        with self.store.transaction() as db:
            db.execute("INSERT INTO discord_outbox(owner_uid,category,object_id,event) VALUES (?, 'test', 0, 'test')", (self.store_principal().uid,))
        client = Mock()
        Outbox(self.store, client, None).deliver_one(self.now)
        self.assertEqual(client.send_dm.call_args.args[0], self.discord)
        self.assertEqual(client.send_dm.call_args.kwargs['buttons'], [])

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
