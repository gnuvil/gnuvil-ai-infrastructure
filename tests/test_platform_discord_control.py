"""Lease button verification with simulated live membership; no Discord connection."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from platform_discord_control import ButtonRefused, DiscordLeaseControls
from platform_state import Store, timestamp
from test_platform_state import POLICY, SPEC, MEMBER, OTHER, ADMIN, attest_gpu


class Membership:
    def __init__(self): self.allowed = True
    def is_current_member(self, uid): return self.allowed


class ButtonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'state.db', POLICY)
        self.store.register(MEMBER, SPEC)
        self.store.decide(ADMIN, SPEC['id'], True)
        attest_gpu(self.store, SPEC['id'])
        self.lease = self.store.request_lease(MEMBER, SPEC['id'], SPEC['id'], 60)
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.discord = '123456789012345678'
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', started_at=?, expires_at=? WHERE id=?",
                       (timestamp(self.now), timestamp(self.now + timedelta(minutes=60)), self.lease))
            db.execute("INSERT INTO discord_links VALUES (?, ?, ?, ?)", (MEMBER.uid, self.discord, 'sample', timestamp(self.now)))
        self.membership = Membership()
        self.buttons = DiscordLeaseControls(self.store, self.membership, 's' * 48)

    def test_duplicate_interaction_extends_exactly_once(self):
        button = self.buttons.issue(self.lease, self.discord, 'extend', self.now)
        def act(): return self.buttons.execute(self.discord, '555555555555555555', button, self.now)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: act(), range(2)))
        self.assertEqual(results[0], results[1])
        with self.store.connect() as db:
            row = db.execute('SELECT extensions, expires_at FROM leases WHERE id=?', (self.lease,)).fetchone()
            self.assertEqual((row['extensions'], row['expires_at']), (1, timestamp(self.now + timedelta(minutes=90))))
            self.assertEqual(db.execute('SELECT count(*) FROM discord_interaction_receipts').fetchone()[0], 1)

    def test_existing_button_rechecks_new_queue_before_extending(self):
        self.store.policy["leases"]["extend_while_others_wait"] = True
        button = self.buttons.issue(self.lease, self.discord, 'extend', self.now)
        self.store.register(OTHER, {**SPEC, "id": "other-app"})
        self.store.decide(ADMIN, "other-app", True)
        attest_gpu(self.store, "other-app")
        self.store.request_lease(OTHER, "other-app", "other-app", 60)
        with self.assertRaisesRegex(ButtonRefused, "예상 시작이 늦어져"):
            self.buttons.execute(self.discord, "555555555555555555", button, self.now)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT extensions FROM leases WHERE id=?", (self.lease,)).fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT 1 FROM discord_interaction_receipts").fetchone())

    def test_forged_expired_unlinked_or_nonmember_denied(self):
        button = self.buttons.issue(self.lease, self.discord, 'extend', self.now)
        for uid, value, when in [(self.discord, button[:-1] + ('A' if button[-1] != 'A' else 'B'), self.now),
                                 ('999999999999999999', button, self.now),
                                 (self.discord, button, self.now + timedelta(hours=1))]:
            with self.subTest(uid=uid, when=when), self.assertRaises(ButtonRefused):
                self.buttons.execute(uid, '555555555555555555', value, when)
        self.membership.allowed = False
        with self.assertRaises(ButtonRefused): self.buttons.execute(self.discord, '555555555555555555', button, self.now)
        self.membership.allowed = True
        with self.store.transaction() as db: db.execute('DELETE FROM discord_links')
        with self.assertRaises(ButtonRefused): self.buttons.execute(self.discord, '555555555555555555', button, self.now)

    def test_release_is_audited_and_does_not_stop_work(self):
        button = self.buttons.issue(self.lease, self.discord, 'release', self.now)
        result = self.buttons.execute(self.discord, '555555555555555555', button, self.now)
        self.assertEqual(result['status'], 'draining')
        self.assertEqual(self.buttons.execute(self.discord, '555555555555555555', button, self.now), result)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM gpu_lease_events').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT status FROM leases').fetchone()[0], 'draining')

    def test_simultaneous_web_and_discord_extend_same_version_once(self):
        buttons = [self.buttons.issue(self.lease, self.discord, 'extend', self.now) for _ in range(2)]
        def web():
            try: self.store.extend(MEMBER, self.lease, expected_extensions=0, now=self.now)
            except ValueError: pass
        def discord(index):
            try: self.buttons.execute(self.discord, str(555555555555555550 + index), buttons[index], self.now)
            except ButtonRefused: pass
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(web), pool.submit(discord, 0), pool.submit(discord, 1)]
            for future in futures: future.result()
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT extensions FROM leases').fetchone()[0], 1)

    def test_v10_migration_preserves_account_and_active_lease(self):
        with self.store.transaction() as db:
            db.execute('DROP TRIGGER IF EXISTS discord_lease_event')
            db.execute('DROP TRIGGER IF EXISTS discord_cpu_event')
            db.execute("DROP TRIGGER IF EXISTS discord_lease_queued")
            db.execute("DROP TRIGGER IF EXISTS discord_lease_progress")
            db.execute("DROP TABLE IF EXISTS discord_lease_reminders")
            db.execute('DROP TABLE IF EXISTS discord_outbox')
            db.execute('DROP TABLE discord_interaction_receipts')
            db.execute('DROP TABLE gpu_compatibility_checks')
            db.execute('DROP TABLE gpu_lease_recovery_events')
            db.execute('DROP TABLE gpu_lease_workloads')
            db.execute('DROP TRIGGER IF EXISTS discord_lease_event')
            db.execute('DROP TRIGGER IF EXISTS discord_cpu_event')
            db.execute('DROP TABLE IF EXISTS discord_outbox')
            db.execute('DROP TABLE IF EXISTS image_downloads')
            db.execute('DROP TABLE IF EXISTS builtin_gpu_leases')
            db.execute('DROP TABLE IF EXISTS member_web_operations')
            db.execute('DROP TABLE IF EXISTS gpu_lease_cleanup')
            db.execute('DROP TABLE IF EXISTS gpu_idle_recovery_events')
            db.execute('DROP TABLE IF EXISTS cpu_run_cleanup')
            db.execute('PRAGMA user_version=10')
        reopened = Store(self.store.path, POLICY)
        with reopened.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 27)
            self.assertEqual(db.execute('SELECT discord_id FROM discord_links').fetchone()[0], self.discord)
            self.assertEqual(db.execute('SELECT status FROM leases').fetchone()[0], 'ready')
            self.assertEqual(db.execute('SELECT count(*) FROM discord_interaction_receipts').fetchone()[0], 0)

if __name__ == '__main__': unittest.main()
