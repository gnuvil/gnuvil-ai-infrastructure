"""Outbox integration with a test database and simulated Discord delivery."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from datetime import timedelta
from sqlite3 import OperationalError
from unittest.mock import Mock, patch
import json

from test_platform_discord_control import ButtonTests
from discord_bot_client import DeliveryError, DeliveryRateLimited
from discord_outbox import Outbox
from discord_messages import action_embed
from platform_discord_control import ButtonRefused
from test_discord_bot_client import DiscordBotClient, Opener
from platform_state import timestamp


def text(client):
    """Everything a member can read in the last embed sent."""
    embed = client.send_dm.call_args.kwargs["embeds"][0]
    return "\n".join([embed["title"], embed.get("description", ""), embed["footer"]["text"]]
                      + [f"{item['name']} {item['value']}" for item in embed.get("fields", ())])


def fields(client):
    return {item["name"]: item["value"] for item in client.send_dm.call_args.kwargs["embeds"][0].get("fields", ())}


class OutboxTests(ButtonTests):
    def prepare(self):
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='starting' WHERE id=?", (self.lease,))
        self.store.set_notification_preferences(self.store_principal(), {'lease_events': True, 'service_events': False})
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready' WHERE id=?", (self.lease,))
        self.client = Mock()
        self.outbox = Outbox(self.store, self.client, self.buttons)

    def store_principal(self):
        from test_platform_state import MEMBER
        return MEMBER

    def test_gpu_queue_and_recovery_notifications(self):
        from test_platform_state import ADMIN, MEMBER, SPEC, attest_gpu

        self.store.set_notification_preferences(MEMBER, {"lease_events": True, "service_events": False})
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
            self.assertIn(message, text(client))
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
        self.assertEqual(len(self.client.send_dm.call_args.kwargs['buttons']), 4)
        with self.store.connect() as db:
            self.assertIsNotNone(db.execute('SELECT delivered_at FROM discord_outbox').fetchone()[0])

    def test_retry_reuses_nonce_when_recording_delivery_fails(self):
        self.prepare()
        with patch.object(self.store, "transaction", side_effect=OperationalError("database is locked")):
            with self.assertRaises(OperationalError):
                self.outbox.deliver_one(self.now)
        first_nonce = self.client.send_dm.call_args.kwargs["nonce"]
        self.assertTrue(first_nonce)
        self.assertTrue(self.outbox.deliver_one(self.now + timedelta(seconds=5)))
        self.assertEqual(self.client.send_dm.call_count, 2)
        self.assertEqual(self.client.send_dm.call_args.kwargs["nonce"], first_nonce)
        self.assertFalse(self.outbox.deliver_one(self.now + timedelta(seconds=6)))

    def test_expiry_reminders_are_sent_once_with_controls(self):
        self.prepare()
        self.assertTrue(self.outbox.deliver_one(self.now))
        for elapsed, remaining in ((30, 30), (50, 10), (59, 1)):
            with self.subTest(remaining=remaining):
                now = self.now + timedelta(minutes=elapsed)
                self.assertTrue(self.outbox.deliver_one(now))
                self.assertIn(f"{remaining}분 이내", text(self.client))
                self.assertEqual([b["label"] for b in self.client.send_dm.call_args.kwargs["buttons"]],
                                 ["30분 연장", "1시간 연장", "2시간 연장", "반환"])
                self.assertFalse(self.outbox.deliver_one(now))

    def test_thirty_minute_lease_skips_whole_window_reminder_and_keeps_buttons(self):
        self.prepare()
        with self.store.transaction() as db:
            db.execute("DELETE FROM discord_outbox")
            db.execute("DELETE FROM discord_lease_reminders")
            db.execute("UPDATE leases SET started_at=?, expires_at=? WHERE id=?",
                       (timestamp(self.now), timestamp(self.now + timedelta(minutes=30)), self.lease))
        self.client.reset_mock()
        self.assertFalse(self.outbox.deliver_one(self.now))
        self.client.send_dm.assert_not_called()
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM discord_outbox WHERE event='expiring'").fetchone()[0], 0)
        at_ten = self.now + timedelta(minutes=20)
        self.assertTrue(self.outbox.deliver_one(at_ten))
        self.assertIn("10분 이내", text(self.client))
        self.assertEqual([button["label"] for button in self.client.send_dm.call_args.kwargs["buttons"]],
                         ["30분 연장", "1시간 연장", "2시간 연장", "반환"])

    def test_starting_notice_is_queued_once_when_start_returns_to_queue(self):
        self.store.set_notification_preferences(self.store_principal(), {"lease_events": True, "service_events": False})
        with self.store.transaction() as db:
            db.execute("DELETE FROM discord_outbox")
            db.execute("DELETE FROM discord_lease_reminders")
            db.execute("UPDATE leases SET status='queued', started_at=NULL, expires_at=NULL WHERE id=?", (self.lease,))
        for status in ("starting", "queued", "starting", "ready"):
            with self.store.transaction() as db:
                if status == "ready":
                    db.execute("UPDATE leases SET status=?, started_at=?, expires_at=? WHERE id=?",
                               (status, timestamp(self.now), timestamp(self.now + timedelta(minutes=60)), self.lease))
                else:
                    db.execute("UPDATE leases SET status=? WHERE id=?", (status, self.lease))
        with self.store.connect() as db:
            events = [row["event"] for row in db.execute(
                "SELECT event FROM discord_outbox WHERE object_id=? ORDER BY id", (self.lease,))]
        self.assertEqual(events, ["starting", "ready"])
        client = Mock()
        worker = Outbox(self.store, client, self.buttons)
        now = self.now
        while worker.deliver_one(now):
            now += timedelta(seconds=1)
        titles = [call.kwargs["embeds"][0]["title"] for call in client.send_dm.call_args_list]
        self.assertEqual(sum("작업을 시작" in title for title in titles), 1)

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
        self.assertIn("GPU 사용권이 연장", text(self.client))
        self.assertEqual([b["label"] for b in self.client.send_dm.call_args.kwargs["buttons"]],
                         ["30분 연장", "1시간 연장", "반환"])

    def test_test_message_needs_link_but_not_optional_preferences(self):
        with self.store.transaction() as db:
            db.execute("INSERT INTO discord_outbox(owner_uid,category,object_id,event) VALUES (?, 'test', 0, 'test')", (self.store_principal().uid,))
        client = Mock()
        Outbox(self.store, client, None).deliver_one(self.now)
        self.assertEqual(client.send_dm.call_args.args[0], self.discord)
        self.assertEqual(client.send_dm.call_args.kwargs['buttons'], [])

    def test_service_decision_uses_service_preference(self):
        from test_platform_state import ADMIN, MEMBER, SPEC
        self.store.set_notification_preferences(MEMBER, {"lease_events": False, "service_events": True})
        self.store.register(MEMBER, {**SPEC, "id": "next-service"})
        self.store.decide(ADMIN, "next-service", True)
        client = Mock()
        self.assertTrue(Outbox(self.store, client, None).deliver_one(self.now))
        self.assertIn("서비스 등록이 승인", text(client))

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
        self.store.set_notification_preferences(self.store_principal(), {'lease_events': True, 'service_events': False})
        try:
            with self.store.transaction() as db:
                db.execute("UPDATE leases SET status='completed' WHERE id=?", (self.lease,))
                raise RuntimeError()
        except RuntimeError:
            pass
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM discord_outbox').fetchone()[0], 0)

    def deliver(self, event_sql=None, origin="https://ai.gnuvil.org", when=None):
        client = Mock()
        outbox = Outbox(self.store, client, self.buttons, portal_origin=origin)
        self.assertTrue(outbox.deliver_one(when or self.now))
        return client

    def test_ready_notice_is_an_embed_with_portal_link_then_controls(self):
        self.prepare()
        client = self.deliver()
        embed = client.send_dm.call_args.kwargs["embeds"][0]
        self.assertIn("GPU 사용권이 준비되었습니다", embed["title"])
        self.assertEqual(set(fields(client)), {"서비스", "종료 예정", "추가 사용 한도"})
        self.assertIn(f"사용권 번호 {self.lease}", embed["footer"]["text"])
        self.assertNotIn("content", client.send_dm.call_args.kwargs)
        buttons = client.send_dm.call_args.kwargs["buttons"]
        self.assertEqual(buttons[0], {"label": "ai.gnuvil.org 바로가기", "url": "https://ai.gnuvil.org/"})
        self.assertEqual([b["label"] for b in buttons[1:]], ["30분 연장", "1시간 연장", "2시간 연장", "반환"])
        self.assertTrue(all(b["custom_id"].startswith("g2:") for b in buttons[1:]))

    def test_ready_buttons_fit_one_row_and_apply_selected_time_once(self):
        self.prepare()
        opener = Opener()
        worker = Outbox(self.store, DiscordBotClient("x" * 30, opener=opener), self.buttons,
                        portal_origin="https://ai.gnuvil.org")
        self.assertTrue(worker.deliver_one(self.now))
        buttons = json.loads(opener.calls[-1][0].data)["components"][0]["components"]
        self.assertEqual(len(buttons), 5)
        one, two = buttons[2]["custom_id"], buttons[3]["custom_id"]
        result = self.buttons.execute(self.discord, "555555555555555555", one, self.now)
        self.assertEqual(result["expires_at"], timestamp(self.now + timedelta(hours=2)))
        self.assertIn("1시간", action_embed(result)["title"])
        with self.assertRaises(ButtonRefused):
            self.buttons.execute(self.discord, "555555555555555556", two, self.now)
        self.assertTrue(worker.deliver_one(self.now))
        remaining = json.loads(opener.calls[-1][0].data)["components"][0]["components"]
        self.assertEqual([b["label"] for b in remaining], ["30분 연장", "1시간 연장", "반환"])

    def test_two_hour_button_exhausts_allowance(self):
        self.prepare()
        self.outbox.deliver_one(self.now)
        token = self.client.send_dm.call_args.kwargs["buttons"][2]["custom_id"]
        result = self.buttons.execute(self.discord, "555555555555555555", token, self.now)
        self.assertEqual(result["expires_at"], timestamp(self.now + timedelta(hours=3)))
        self.assertTrue(self.outbox.deliver_one(self.now))
        self.assertEqual([b["label"] for b in self.client.send_dm.call_args.kwargs["buttons"]], ["반환"])

    def test_new_booking_blocks_long_button_but_leaves_short_choices(self):
        self.prepare()
        self.outbox.deliver_one(self.now)
        token = self.client.send_dm.call_args.kwargs["buttons"][2]["custom_id"]
        from test_platform_state import OTHER
        from platform_gpu_queue import GpuQueue
        with patch("platform_gpu_queue.utcnow", return_value=self.now):
            GpuQueue(self.store, available=True, builtins={"studio": "Studio"}).request(
                OTHER, "builtin:studio", 60, scheduled_at="2026-01-01T11:15")
        with self.assertRaisesRegex(ButtonRefused, "예약"):
            self.buttons.execute(self.discord, "555555555555555555", token, self.now)
        self.assertTrue(self.outbox.deliver_one(self.now + timedelta(minutes=50)))
        self.assertEqual([b["label"] for b in self.client.send_dm.call_args.kwargs["buttons"]],
                         ["30분 연장", "1시간 연장", "반환"])

    def test_portal_link_only_on_ready_and_only_for_a_plain_https_origin(self):
        self.prepare()
        for origin in (None, "http://ai.gnuvil.org", "https://ai.gnuvil.org/path", "https://user@ai.gnuvil.org", "javascript:alert(1)"):
            with self.subTest(origin=origin):
                with self.store.transaction() as db:
                    db.execute("UPDATE discord_outbox SET delivered_at=NULL, last_error=NULL")
                client = self.deliver(origin=origin)
                self.assertFalse(any("url" in b for b in client.send_dm.call_args.kwargs["buttons"]))
        with self.store.transaction() as db:
            db.execute("UPDATE discord_outbox SET delivered_at=NULL, last_error=NULL")
            db.execute("UPDATE discord_outbox SET event='extended' WHERE event='ready'")
        self.assertFalse(any("url" in b for b in self.deliver().send_dm.call_args.kwargs["buttons"]))

    def test_expiring_notice_offers_extension_only_when_policy_allows_it(self):
        self.prepare()
        self.assertTrue(self.outbox.deliver_one(self.now))
        client = Mock()
        warning = self.now + timedelta(minutes=30)
        self.assertTrue(Outbox(self.store, client, self.buttons).deliver_one(warning))
        self.assertIn("아래 연장 버튼", text(client))
        self.assertEqual([b["label"] for b in client.send_dm.call_args.kwargs["buttons"]], ["30분 연장", "1시간 연장", "2시간 연장", "반환"])
        # Someone else queues: the same warning must stop offering what the policy would refuse.
        from test_platform_state import ADMIN, OTHER, SPEC, attest_gpu
        self.store.register(OTHER, {**SPEC, "id": "waiting-app", "name": "기다리는 서비스"})
        self.store.decide(ADMIN, "waiting-app", True)
        attest_gpu(self.store, "waiting-app")
        self.store.request_lease(OTHER, "waiting-app", "waiting-app", 60)
        with self.store.transaction() as db:
            db.execute("UPDATE discord_outbox SET delivered_at=NULL, last_error=NULL WHERE event='expiring'")
            db.execute("DELETE FROM discord_outbox WHERE event!='expiring'")
        self.assertTrue(Outbox(self.store, client, self.buttons).deliver_one(warning))
        self.assertIn("다른 사용자가 대기 중", text(client))
        self.assertEqual([b["label"] for b in client.send_dm.call_args.kwargs["buttons"]], ["반환"])

    def test_queue_notice_names_service_and_position_and_escapes_member_text(self):
        from test_platform_state import ADMIN, OTHER, SPEC, attest_gpu
        self.store.set_notification_preferences(self.store_principal(), {"lease_events": True, "service_events": False})
        hostile = "[무료 GPU](https://evil.example) @everyone <@123456789012345678> `x`"
        self.store.register(self.store_principal(), {**SPEC, "id": "queued-app", "name": hostile})
        self.store.decide(ADMIN, "queued-app", True)
        attest_gpu(self.store, "queued-app")
        self.store.request_lease(self.store_principal(), "queued-app", "queued-app", 120)
        with self.store.transaction() as db:
            db.execute("DELETE FROM discord_outbox WHERE event!='queued'")
        client = self.deliver()
        details = fields(client)
        self.assertEqual(details["대기 순서"], "1번째")
        self.assertEqual(details["사용 시간"], "2시간")
        self.assertNotRegex(details["서비스"], r"(?<!\\)\[")
        self.assertNotRegex(details["서비스"], r"(?<!\\)<@")
        self.assertNotRegex(details["서비스"], r"(?<!\\)@everyone")
        self.assertNotRegex(details["서비스"], r"(?<!\\)`")

    def test_extension_blocker_is_the_rule_web_and_discord_share(self):
        from platform_state import extension_blocker
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM leases WHERE id=?", (self.lease,)).fetchone()
            self.assertIsNone(extension_blocker(db, row, self.store.policy, self.now))
            self.assertIn("만료", extension_blocker(db, row, self.store.policy, self.now + timedelta(hours=2)))
            exhausted = dict(row, extensions=self.store.policy["leases"]["max_extensions"])
            self.assertIn("연장 한도", extension_blocker(db, exhausted, self.store.policy, self.now))
            self.assertIn("사용 중인", extension_blocker(db, dict(row, status="draining"), self.store.policy, self.now))

    def test_message_that_can_never_be_valid_does_not_wedge_the_queue(self):
        self.prepare()
        client = Mock()
        client.send_dm.side_effect = ValueError("invalid")
        self.assertTrue(Outbox(self.store, client, self.buttons).deliver_one(self.now))
        with self.store.connect() as db:
            row = db.execute("SELECT delivered_at, last_error FROM discord_outbox").fetchone()
        self.assertEqual(row["last_error"], "delivery_abandoned")
        self.assertIsNotNone(row["delivered_at"])
