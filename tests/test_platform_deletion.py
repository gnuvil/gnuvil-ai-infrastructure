"""Service deletion requests preserve work and enforce ownership across races."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import unittest

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, attest_gpu
from test_platform_compose import JOB
from legacy_cpu import CPU_SPEC, insert_cpu_run, insert_cpu_service
from platform_state import DeletionBlocked, Store


class DeletionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.db'
        self.store = Store(self.path, POLICY)
        self.store.register(MEMBER, JOB)
        self.store.decide(ADMIN, JOB['id'], True)
        attest_gpu(self.store, JOB['id'])

    def lease(self):
        return self.store.request_lease(MEMBER, JOB['id'], JOB['id'], 60)

    def request_status(self, request):
        with self.store.connect() as db:
            return db.execute("SELECT status FROM service_deletion_requests WHERE id=?", (request,)).fetchone()[0]

    def test_request_permission_cancel_and_approval_preserve_history(self):
        with self.assertRaises(PermissionError):
            self.store.request_service_deletion(OTHER, JOB['id'], '')
        request = self.store.request_service_deletion(MEMBER, JOB['id'], '작업 완료')
        with self.assertRaises(ValueError):
            self.store.request_service_deletion(MEMBER, JOB['id'], '')
        with self.assertRaises(PermissionError):
            self.store.decide_service_deletion(MEMBER, request, True)
        with self.assertRaises(PermissionError):
            self.store.cancel_service_deletion(OTHER, request)
        self.store.cancel_service_deletion(MEMBER, request)
        request = self.store.request_service_deletion(MEMBER, JOB['id'], '')
        self.store.decide_service_deletion(ADMIN, request, True)
        with self.store.connect() as db:
            service = db.execute('SELECT status, deleted_at FROM services').fetchone()
            self.assertEqual(service['status'], 'approved')
            self.assertIsNotNone(service['deleted_at'])
            self.assertEqual(db.execute('SELECT count(*) FROM service_revisions').fetchone()[0], 1)
            self.assertEqual([row[0] for row in db.execute('SELECT status FROM service_deletion_requests ORDER BY id')], ['cancelled', 'approved'])
        with self.assertRaises(ValueError): self.lease()
        with self.assertRaises(ValueError): self.store.request_image_update(MEMBER, JOB['id'], 'ghcr.io/gnuvil/example:2@sha256:' + 'b'*64)
        with self.assertRaises(sqlite3.IntegrityError): self.store.register(MEMBER, JOB)  # IDs are reserved for retained history.

    def test_rejection_keeps_service_and_allows_new_request(self):
        request = self.store.request_service_deletion(MEMBER, JOB['id'], 'reason')
        self.store.decide_service_deletion(ADMIN, request, False)
        self.assertGreater(self.lease(), 0)
        self.assertGreater(self.store.request_service_deletion(MEMBER, JOB['id'], ''), request)

    def test_pending_or_running_lease_blocks_approval_without_changing_request(self):
        lease = self.lease()
        request = self.store.request_service_deletion(MEMBER, JOB['id'], '')
        for status in ('queued', 'starting', 'ready', 'draining', 'stopping', 'blocked', 'recovery_required'):
            with self.store.transaction() as db:
                db.execute('UPDATE leases SET status=? WHERE id=?', (status, lease))
            with self.subTest(status=status), self.assertRaises(DeletionBlocked):
                self.store.decide_service_deletion(ADMIN, request, True)
        self.assertEqual(self.request_status(request), 'pending')
        with self.store.connect() as db:
            self.assertIsNone(db.execute('SELECT deleted_at FROM services').fetchone()[0])
        with self.store.transaction() as db: db.execute("UPDATE leases SET status='completed' WHERE id=?", (lease,))
        self.store.decide_service_deletion(ADMIN, request, True)
        with self.store.connect() as db: self.assertEqual(db.execute('SELECT count(*) FROM leases').fetchone()[0], 1)

    def test_retired_cpu_service_with_only_unstarted_work_can_be_archived(self):
        revision = insert_cpu_service(self.store)
        run = insert_cpu_run(self.store, revision)
        request = self.store.request_service_deletion(MEMBER, CPU_SPEC["id"], "")
        self.store.decide_service_deletion(ADMIN, request, True)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM cpu_runs WHERE id=?", (run,)).fetchone()[0], "queued")
            self.assertIsNotNone(db.execute("SELECT deleted_at FROM services WHERE id=?", (CPU_SPEC["id"],)).fetchone()[0])

    def test_retired_cpu_containers_must_be_verified_stopped(self):
        revision = insert_cpu_service(self.store)
        run = insert_cpu_run(self.store, revision, status="running")
        with self.store.transaction() as db:
            db.execute("""INSERT INTO member_web_operations(service_id, revision_id, actor_uid, action, status, requested_at)
                          VALUES (?, ?, ?, 'start', 'started', '2026-01-01T00:00:00Z')""",
                       (CPU_SPEC["id"], revision, MEMBER.uid))
        request = self.store.request_service_deletion(MEMBER, CPU_SPEC["id"], "")

        def unavailable(*_):
            raise OSError("engine unavailable")

        for check in (None, lambda *_: False, unavailable):
            with self.subTest(check=check), self.assertRaises(DeletionBlocked):
                self.store.decide_service_deletion(ADMIN, request, True, verify_legacy_stopped=check)
        self.assertEqual(self.request_status(request), "pending")
        seen = []
        self.store.decide_service_deletion(ADMIN, request, True,
                                           verify_legacy_stopped=lambda service, runs: seen.append((service, runs)) or True)
        self.assertEqual(seen, [(CPU_SPEC["id"], [run])])

    def test_archive_retires_queued_pulls_but_refuses_active_pull(self):
        from platform_image_download import ImageDownloads
        download = ImageDownloads(self.store).request(MEMBER, 1)
        request = self.store.request_service_deletion(MEMBER, JOB["id"], "")
        with self.store.transaction() as db:
            db.execute("UPDATE image_downloads SET status='downloading' WHERE id=?", (download,))
        with self.assertRaises(DeletionBlocked):
            self.store.decide_service_deletion(ADMIN, request, True)
        with self.store.transaction() as db:
            db.execute("UPDATE image_downloads SET status='queued' WHERE id=?", (download,))
        self.store.decide_service_deletion(ADMIN, request, True)
        with self.store.connect() as db:
            event = db.execute("SELECT status, reason FROM image_downloads WHERE id=?", (download,)).fetchone()
            self.assertEqual(tuple(event), ("failed", "service archived"))

    def test_simultaneous_request_and_approval_cannot_archive_a_queued_lease(self):
        request = self.store.request_service_deletion(MEMBER, JOB['id'], '')
        def approve():
            try: self.store.decide_service_deletion(ADMIN, request, True)
            except DeletionBlocked: pass
        def submit():
            try: self.lease()
            except ValueError: pass
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(approve), pool.submit(submit)]
            for future in futures: future.result()
        with self.store.connect() as db:
            deleted = db.execute('SELECT deleted_at FROM services').fetchone()[0]
            active = db.execute("SELECT count(*) FROM leases WHERE status='queued'").fetchone()[0]
            self.assertFalse(deleted and active)

    def test_v5_migration_keeps_services_and_runs(self):
        revision = insert_cpu_service(self.store)
        run = insert_cpu_run(self.store, revision)
        with self.store.transaction() as db:
            db.execute('DROP TRIGGER IF EXISTS discord_lease_event')
            db.execute('DROP TRIGGER IF EXISTS discord_cpu_event')
            db.execute("DROP TRIGGER IF EXISTS discord_lease_queued")
            db.execute("DROP TRIGGER IF EXISTS discord_lease_progress")
            db.execute("DROP TABLE IF EXISTS discord_lease_reminders")
            db.execute('DROP TABLE IF EXISTS discord_outbox')
            db.execute('DROP TABLE cpu_retry_events')
            db.execute('DROP TABLE service_deletion_requests')
            db.execute('ALTER TABLE services DROP COLUMN deleted_at')
            db.execute('DROP TABLE gpu_lease_bindings')
            db.execute('DROP TABLE gpu_lease_events')
            db.execute('DROP TABLE notification_preferences')
            db.execute('DROP TABLE discord_oauth_states')
            db.execute('DROP TABLE discord_links')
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
            db.execute('PRAGMA user_version=5')
        store = Store(self.path, POLICY)
        with store.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 26)
            self.assertEqual([row[0] for row in db.execute('SELECT deleted_at FROM services')], [None, None])
            self.assertEqual(db.execute('SELECT status FROM cpu_runs WHERE id=?', (run,)).fetchone()[0], 'queued')


if __name__ == '__main__': unittest.main()
