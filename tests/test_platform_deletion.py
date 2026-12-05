"""Service deletion requests preserve work and enforce ownership across races."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import unittest

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC, attest_gpu
from test_platform_compose import JOB
from platform_cpu_jobs import CpuJobs
from platform_state import DeletionBlocked, Store


class DeletionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.db'
        self.store = Store(self.path, POLICY)
        self.store.register(MEMBER, JOB)
        self.store.decide(ADMIN, JOB['id'], True)
        self.store.attest_cpu_compatibility(ADMIN, 1, 'Ivy Bridge AVX dependencies checked')
        self.jobs = CpuJobs(self.store)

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
        with self.assertRaises(ValueError): self.jobs.submit(MEMBER, JOB['id'], 'request-token-0000001')
        with self.assertRaises(ValueError): self.store.request_image_update(MEMBER, JOB['id'], 'ghcr.io/gnuvil/example:2@sha256:' + 'b'*64)
        with self.assertRaises(sqlite3.IntegrityError): self.store.register(MEMBER, JOB)  # IDs are reserved for retained history.

    def test_rejection_keeps_service_and_allows_new_request(self):
        request = self.store.request_service_deletion(MEMBER, JOB['id'], 'reason')
        self.store.decide_service_deletion(ADMIN, request, False)
        self.assertGreater(self.jobs.submit(MEMBER, JOB['id'], 'request-token-0000001'), 0)
        self.assertGreater(self.store.request_service_deletion(MEMBER, JOB['id'], ''), request)

    def test_pending_or_running_work_blocks_approval_without_changing_request(self):
        run = self.jobs.submit(MEMBER, JOB['id'], 'request-token-0000001')
        request = self.store.request_service_deletion(MEMBER, JOB['id'], '')
        for status in ('queued', 'blocked', 'starting', 'running', 'recovery_required'):
            with self.store.transaction() as db:
                db.execute('UPDATE cpu_runs SET status=? WHERE id=?', (status, run))
            with self.subTest(status=status), self.assertRaises(DeletionBlocked):
                self.store.decide_service_deletion(ADMIN, request, True)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM service_deletion_requests').fetchone()[0], 'pending')
            self.assertIsNone(db.execute('SELECT deleted_at FROM services').fetchone()[0])
        with self.store.transaction() as db: db.execute("UPDATE cpu_runs SET status='completed' WHERE id=?", (run,))
        self.store.decide_service_deletion(ADMIN, request, True)
        with self.store.connect() as db: self.assertEqual(db.execute('SELECT count(*) FROM cpu_runs').fetchone()[0], 1)

    def test_gpu_lease_blocks_approval(self):
        spec = {**JOB, 'id':'gpu-job', 'gpu':True}
        self.store.register(OTHER, spec)
        self.store.decide(ADMIN, 'gpu-job', True)
        attest_gpu(self.store, 'gpu-job')
        self.store.request_lease(OTHER, 'gpu-job', 'gpu-job', 60)
        request = self.store.request_service_deletion(OTHER, 'gpu-job', '')
        with self.assertRaises(DeletionBlocked): self.store.decide_service_deletion(ADMIN, request, True)

    def test_web_archive_requires_stopped_container_and_preserves_pending_on_failure(self):
        service = {**SPEC, "id": "cpu-web", "gpu": False}
        self.store.register(MEMBER, service)
        self.store.decide(ADMIN, service["id"], True)
        request = self.store.request_service_deletion(MEMBER, service["id"], "")
        with self.assertRaises(DeletionBlocked):
            self.store.decide_service_deletion(ADMIN, request, True, verify_web_stopped=lambda _: False)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM service_deletion_requests WHERE id=?", (request,)).fetchone()[0], "pending")
        self.store.decide_service_deletion(ADMIN, request, True, verify_web_stopped=lambda key: key == service["id"])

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

    def test_simultaneous_submit_and_approval_cannot_archive_active_job(self):
        request = self.store.request_service_deletion(MEMBER, JOB['id'], '')
        def approve():
            try: self.store.decide_service_deletion(ADMIN, request, True)
            except DeletionBlocked: pass
        def submit():
            try: self.jobs.submit(MEMBER, JOB['id'], 'request-token-0000001')
            except ValueError: pass
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(approve), pool.submit(submit)]
            for future in futures: future.result()
        with self.store.connect() as db:
            deleted = db.execute('SELECT deleted_at FROM services').fetchone()[0]
            active = db.execute("SELECT count(*) FROM cpu_runs WHERE status IN ('queued','starting','running','blocked','recovery_required')").fetchone()[0]
            self.assertFalse(deleted and active)

    def test_v5_migration_keeps_services_and_runs(self):
        run = self.jobs.submit(MEMBER, JOB['id'], 'request-token-0000001')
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
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 22)
            self.assertIsNone(db.execute('SELECT deleted_at FROM services').fetchone()[0])
            self.assertEqual(db.execute('SELECT status FROM cpu_runs WHERE id=?', (run,)).fetchone()[0], 'queued')


if __name__ == '__main__': unittest.main()
