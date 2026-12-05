"""CPU job admission, persistence and simulated runtime behavior."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC, attest_gpu
from test_platform_compose import JOB
from platform_cpu_jobs import CpuJobs, CpuScheduler, RecoveryUnavailable, RetryUnavailable
from platform_state import Store

KEY1 = "first-request-0001"
KEY2 = "second-request-002"
CONTAINER = "0" * 63 + "1"


class FakeRuntime:
    def __init__(self):
        self.member = True
        self.ready = True
        self.result = {"id": CONTAINER, "state": "running"}
        self.calls = []

    def exclusive(self):
        return nullcontext()

    def is_current_member(self, uid):
        self.calls.append(("identity", uid))
        return self.member

    def preflight(self, run):
        self.calls.append(("preflight", run["id"]))
        return self.ready

    def start(self, run):
        self.calls.append(("start", run["id"]))
        identity = f"{run['id']:064x}"
        self.result = {"id": identity, "state": "running"}
        return identity

    def observe(self, run):
        self.calls.append(("observe", run["id"]))
        return self.result

    def find_lost_container(self, run):
        return None


class CpuJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.db'
        self.store = Store(self.path, POLICY)
        self.store.register(MEMBER, JOB)
        self.store.decide(ADMIN, JOB['id'], True)
        with self.store.connect() as db:
            revision = db.execute("SELECT id FROM service_revisions WHERE service_id=?", (JOB['id'],)).fetchone()[0]
        self.store.attest_cpu_compatibility(ADMIN, revision, 'Ivy Bridge binary and dependencies reviewed')
        self.jobs = CpuJobs(self.store)
        self.runtime = FakeRuntime()
        self.scheduler = CpuScheduler(self.jobs, self.runtime)
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def row(self, run_id):
        with self.store.connect() as db:
            return db.execute('SELECT * FROM cpu_runs WHERE id=?', (run_id,)).fetchone()

    def test_idempotent_submission_and_permissions(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.assertEqual(self.jobs.submit(MEMBER, JOB['id'], KEY1), first)
        with self.assertRaises(PermissionError):
            self.jobs.submit(OTHER, JOB['id'], KEY2)
        with self.assertRaises(PermissionError):
            self.jobs.cancel(OTHER, first)
        with self.assertRaises(ValueError):
            self.jobs.submit(MEMBER, JOB['id'], 'short')
        self.jobs.cancel(MEMBER, first)
        self.assertEqual(self.row(first)['status'], 'cancelled')

    def test_history_filters_paginates_and_respects_ownership(self):
        for index in range(25):
            run_id = self.jobs.submit(MEMBER, JOB['id'], f'history-request-{index:04}')
            self.jobs.cancel(MEMBER, run_id)
        self.store.register(OTHER, {**JOB, 'id': 'other-job'})
        self.store.decide(ADMIN, 'other-job', True)
        self.store.attest_cpu_compatibility(ADMIN, 2, 'Ivy Bridge dependencies checked')
        other_id = self.jobs.submit(OTHER, 'other-job', 'other-request-00001')
        search = {'service': '', 'status': '', 'from': '', 'to': '', 'page': 1}
        first = self.jobs.search_history(MEMBER, search)
        self.assertEqual(len(first['items']), 20)
        self.assertTrue(first['has_next'])
        self.assertEqual(len(self.jobs.search_history(MEMBER, {**search, 'page': 2})['items']), 5)
        self.assertNotIn(other_id, [item['id'] for item in first['items']])
        self.assertEqual(len(self.jobs.search_history(ADMIN, {**search, 'service': 'other-job'})['items']), 1)
        self.assertEqual(len(self.jobs.search_history(MEMBER, {**search, 'status': 'queued'})['items']), 0)
        self.assertEqual(len(self.jobs.search_history(MEMBER, {**search, 'from': '2999-01-01'})['items']), 0)
        for invalid in ({'page': 0}, {'page': True}, {'status': 'unknown'}, {'from': '2026-02-30'}, {'service': 'x\ny'}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.jobs.search_history(MEMBER, {**search, **invalid})

    def test_concurrent_duplicate_and_queue_limit(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda _: self.jobs.submit(MEMBER, JOB['id'], KEY1), range(2)))
        self.assertEqual(ids[0], ids[1])
        self.jobs.submit(MEMBER, JOB['id'], KEY2)
        with self.assertRaises(ValueError):
            self.jobs.submit(MEMBER, JOB['id'], 'third-request-0003')

    def test_concurrent_reservations_do_not_exceed_limit(self):
        self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.jobs.submit(MEMBER, JOB['id'], KEY2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            reservations = list(pool.map(lambda _: self.jobs.reserve_next(), range(2)))
        self.assertEqual(sum(item is not None for item in reservations), 1)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM cpu_runs WHERE status='starting'").fetchone()[0], 1)

    def test_cpu_recovery_blocks_other_jobs_even_if_policy_allows_more(self):
        policy = deepcopy(POLICY)
        policy['cpu_jobs']['max_active'] = 2
        store = Store(Path(self.tmp.name) / 'uncertain.db', policy)
        store.register(MEMBER, JOB)
        store.decide(ADMIN, JOB['id'], True)
        with store.connect() as db:
            revision = db.execute("SELECT id FROM service_revisions WHERE service_id=?", (JOB['id'],)).fetchone()[0]
        store.attest_cpu_compatibility(ADMIN, revision, 'Ivy Bridge binary and dependencies reviewed')
        jobs = CpuJobs(store)
        first, second = jobs.submit(MEMBER, JOB['id'], KEY1), jobs.submit(MEMBER, JOB['id'], KEY2)
        jobs.reserve_next()
        jobs.require_recovery(first, 'start_uncertain')
        self.assertIsNone(jobs.reserve_next())
        with store.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM cpu_runs WHERE id=?', (second,)).fetchone()[0], 'queued')

    def test_scheduler_fifo_records_exit_and_independent_of_gpu(self):
        # A running GPU lease does not prevent an independent CPU reservation.
        self.store.register(OTHER, {**SPEC, 'id': 'gpu-app'})
        self.store.decide(ADMIN, 'gpu-app', True)
        attest_gpu(self.store, 'gpu-app')
        lease = self.store.request_lease(OTHER, 'gpu-app', 'gpu-app', 60)
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready' WHERE id=?", (lease,))
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        second = self.jobs.submit(MEMBER, JOB['id'], KEY2)
        self.scheduler.tick(self.now)
        self.assertEqual(self.row(first)['status'], 'running')
        self.assertEqual(self.row(second)['status'], 'queued')
        self.runtime.result = {'id': CONTAINER, 'state': 'exited', 'exit_code': 0}
        self.scheduler.tick(self.now + timedelta(seconds=1))
        self.assertEqual((self.row(first)['status'], self.row(first)['exit_code']), ('completed', 0))
        self.assertEqual(self.row(second)['status'], 'running')

    def test_nonzero_exit_and_wrong_container(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.scheduler.tick(self.now)
        self.runtime.result = {'id': CONTAINER, 'state': 'exited', 'exit_code': 42}
        self.scheduler.tick(self.now + timedelta(seconds=1))
        self.assertEqual((self.row(first)['status'], self.row(first)['exit_code']), ('failed', 42))
        second = self.jobs.submit(MEMBER, JOB['id'], KEY2)
        self.scheduler.tick(self.now)
        self.runtime.result = {'id': 'b' * 64, 'state': 'exited', 'exit_code': 0}
        self.scheduler.tick(self.now + timedelta(seconds=1))
        self.assertEqual(self.row(second)['status'], 'recovery_required')

    def test_container_id_cannot_be_reused_by_a_later_run(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.scheduler.tick(self.now)
        self.runtime.result = {'id': CONTAINER, 'state': 'exited', 'exit_code': 0}
        self.scheduler.tick(self.now + timedelta(seconds=1))
        self.assertEqual(self.row(first)['status'], 'completed')
        second = self.jobs.submit(MEMBER, JOB['id'], KEY2)
        self.runtime.start = lambda run: CONTAINER
        self.scheduler.tick(self.now + timedelta(seconds=2))
        self.assertEqual(self.row(second)['status'], 'recovery_required')

    def test_missing_identity_or_preflight_blocks_before_start(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.runtime.member = None
        self.scheduler.tick(self.now)
        self.assertEqual(self.row(first)['reason'], 'identity_unverified')
        self.assertFalse(any(call[0] == 'start' for call in self.runtime.calls))
        second = self.jobs.submit(MEMBER, JOB['id'], KEY2)
        self.runtime.member, self.runtime.ready = True, False
        self.scheduler.tick(self.now)
        self.assertEqual(self.row(second)['reason'], 'preflight_failed')
        self.assertFalse(any(call[0] == 'start' for call in self.runtime.calls))

    def test_start_error_restart_or_timeout_requires_manual_recovery(self):
        self.store.set_notification_preferences(MEMBER, {"job_events": True, "lease_events": False, "service_events": False})
        with self.store.transaction() as db:
            db.execute("INSERT INTO discord_links VALUES (?, ?, ?, ?)",
                       (MEMBER.uid, "123456789012345678", "sample", self.now.isoformat()))
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        second = self.jobs.submit(MEMBER, JOB['id'], KEY2)
        self.scheduler.tick(self.now)
        self.scheduler.tick(self.now + timedelta(seconds=POLICY['cpu_jobs']['max_runtime_seconds']))
        self.assertEqual(self.row(first)['reason'], 'deadline_exceeded')
        self.assertEqual(self.row(second)['status'], 'queued')
        self.assertEqual([c[0] for c in self.runtime.calls].count('start'), 1)
        # Recovery-required workloads still reserve capacity across a restart.
        self.scheduler.recover_after_restart()
        self.scheduler.tick(self.now + timedelta(days=2))
        self.assertEqual(self.row(second)['status'], 'queued')
        with self.store.connect() as db:
            reminders = db.execute("""SELECT object_id FROM discord_outbox WHERE owner_uid=? AND category='cpu'
                                   AND event='cpu_deadline_exceeded'""", (MEMBER.uid,)).fetchall()
        self.assertEqual([item["object_id"] for item in reminders], [first])

    def test_ambiguous_start_does_not_retry_or_advance(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        second = self.jobs.submit(MEMBER, JOB['id'], KEY2)
        def start(_):
            raise TimeoutError('start may have succeeded')
        self.runtime.start = start
        self.scheduler.tick(self.now)
        self.assertEqual(self.row(first)['reason'], 'start_uncertain')
        self.scheduler.tick(self.now + timedelta(seconds=1))
        self.assertEqual(self.row(second)['status'], 'queued')

    def test_status_failure_does_not_mark_work_complete(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.scheduler.tick(self.now)
        def observe(_):
            raise TimeoutError('status unavailable')
        self.runtime.observe = observe
        self.scheduler.tick(self.now + timedelta(seconds=1))
        self.assertEqual(self.row(first)['reason'], 'status_uncertain')
        self.assertIsNone(self.row(first)['ended_at'])

    def test_identity_lookup_failure_blocks_without_runtime_start(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        def identity(_):
            raise OSError('identity unavailable')
        self.runtime.is_current_member = identity
        self.scheduler.tick(self.now)
        self.assertEqual(self.row(first)['reason'], 'identity_unverified')
        self.assertFalse(any(call[0] == 'start' for call in self.runtime.calls))

    def test_restart_blocks_running_work_without_replaying(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.scheduler.tick(self.now)
        self.scheduler.recover_after_restart()
        self.assertEqual(self.row(first)['reason'], 'controller_restarted')
        self.scheduler.tick(self.now)
        self.assertEqual([c[0] for c in self.runtime.calls].count('start'), 1)

    def test_changed_approval_before_and_during_preflight_blocks(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        image = 'ghcr.io/gnuvil/example:2.0@sha256:' + 'b' * 64
        revision = self.store.request_image_update(MEMBER, JOB['id'], image)
        self.store.decide_image_update(ADMIN, revision, True)
        self.scheduler.tick(self.now)
        self.assertEqual(self.row(first)['reason'], 'approval_changed')
        self.store.attest_cpu_compatibility(ADMIN, revision, 'Ivy Bridge binary and dependencies reviewed')
        second = self.jobs.submit(MEMBER, JOB['id'], KEY2)
        image2 = 'ghcr.io/gnuvil/example:3.0@sha256:' + 'c' * 64
        revision2 = self.store.request_image_update(MEMBER, JOB['id'], image2)
        def preflight(run):
            self.store.decide_image_update(ADMIN, revision2, True)
            return True
        self.runtime.preflight = preflight
        self.scheduler.tick(self.now)
        self.assertEqual(self.row(second)['reason'], 'approval_changed')
        self.assertFalse(any(call[0] == 'start' for call in self.runtime.calls))

    def test_budget_prevents_overcommit_even_if_multiple_allowed(self):
        policy = deepcopy(POLICY)
        policy['cpu_jobs']['max_active'] = 2
        policy['cpu_jobs']['max_total_memory_mib'] = 1536
        store = Store(Path(self.tmp.name) / 'budget.db', policy)
        store.register(MEMBER, JOB)
        store.decide(ADMIN, JOB['id'], True)
        with store.connect() as db:
            revision = db.execute("SELECT id FROM service_revisions WHERE service_id=?", (JOB['id'],)).fetchone()[0]
        store.attest_cpu_compatibility(ADMIN, revision, 'Ivy Bridge binary and dependencies reviewed')
        jobs = CpuJobs(store)
        first, second = jobs.submit(MEMBER, JOB['id'], KEY1), jobs.submit(MEMBER, JOB['id'], KEY2)
        scheduler = CpuScheduler(jobs, self.runtime)
        scheduler.tick(self.now)
        scheduler.tick(self.now + timedelta(seconds=1))
        with store.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM cpu_runs WHERE id=?', (first,)).fetchone()[0], 'running')
            self.assertEqual(db.execute('SELECT status FROM cpu_runs WHERE id=?', (second,)).fetchone()[0], 'queued')

    def test_new_revision_requires_fresh_admin_cpu_attestation(self):
        image = 'ghcr.io/gnuvil/example:2.0@sha256:' + 'b' * 64
        revision = self.store.request_image_update(MEMBER, JOB['id'], image)
        self.store.decide_image_update(ADMIN, revision, True)
        with self.assertRaises(ValueError): self.jobs.submit(MEMBER, JOB['id'], KEY1)
        with self.assertRaises(PermissionError):
            self.store.attest_cpu_compatibility(MEMBER, revision, 'untrusted user says it works')
        self.store.attest_cpu_compatibility(ADMIN, revision, 'Ivy Bridge AVX dependencies reviewed')
        self.assertGreater(self.jobs.submit(MEMBER, JOB['id'], KEY1), 0)

    def test_migration_v3_blocks_preexisting_unattested_queue(self):
        run_id = self.jobs.submit(MEMBER, JOB['id'], KEY1)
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
            db.execute('DROP TABLE cpu_recovery_events')
            for field in ('cpu_verified_by', 'cpu_verified_at', 'cpu_verified_note'):
                db.execute(f'ALTER TABLE service_revisions DROP COLUMN {field}')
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
            db.execute('PRAGMA user_version=3')
        reopened = Store(self.path, POLICY)
        self.assertIsNone(CpuJobs(reopened).reserve_next())
        with reopened.connect() as db:
            row = db.execute('SELECT status, reason FROM cpu_runs WHERE id=?', (run_id,)).fetchone()
            self.assertEqual(tuple(row), ('blocked', 'cpu_compatibility_unverified'))

    def test_migrate_v2_preserves_existing_service_data(self):
        with self.store.transaction() as db:
            db.execute('DROP TABLE cpu_retry_events')
            db.execute('DROP TABLE service_deletion_requests')
            db.execute('ALTER TABLE services DROP COLUMN deleted_at')
            db.execute('DROP TABLE cpu_recovery_events')
            db.execute('DROP TABLE cpu_runs')
            for field in ('cpu_verified_by', 'cpu_verified_at', 'cpu_verified_note'):
                db.execute(f'ALTER TABLE service_revisions DROP COLUMN {field}')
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
            db.execute("DROP TRIGGER IF EXISTS discord_lease_queued")
            db.execute("DROP TRIGGER IF EXISTS discord_lease_progress")
            db.execute("DROP TABLE IF EXISTS discord_lease_reminders")
            db.execute('DROP TABLE IF EXISTS discord_outbox')
            db.execute('DROP TABLE IF EXISTS image_downloads')
            db.execute('DROP TABLE IF EXISTS builtin_gpu_leases')
            db.execute('DROP TABLE IF EXISTS member_web_operations')
            db.execute('DROP TABLE IF EXISTS gpu_lease_cleanup')
            db.execute('DROP TABLE IF EXISTS gpu_idle_recovery_events')
            db.execute('DROP TABLE IF EXISTS cpu_run_cleanup')
            db.execute('PRAGMA user_version=2')
        reopened = Store(self.path, POLICY)
        with reopened.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 22)
            self.assertEqual(db.execute('SELECT status FROM services WHERE id=?', (JOB['id'],)).fetchone()[0], 'approved')
            self.assertEqual(db.execute('SELECT count(*) FROM service_revisions').fetchone()[0], 1)

    def test_migrate_v4_preserves_uncertain_job(self):
        run_id = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.scheduler.tick(self.now)
        self.scheduler.recover_after_restart()
        with self.store.transaction() as db:
            db.execute('DROP TABLE cpu_retry_events')
            db.execute('DROP TABLE service_deletion_requests')
            db.execute('ALTER TABLE services DROP COLUMN deleted_at')
            db.execute('DROP TABLE cpu_recovery_events')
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
            db.execute("DROP TRIGGER IF EXISTS discord_lease_queued")
            db.execute("DROP TRIGGER IF EXISTS discord_lease_progress")
            db.execute("DROP TABLE IF EXISTS discord_lease_reminders")
            db.execute('DROP TABLE IF EXISTS discord_outbox')
            db.execute('DROP TABLE IF EXISTS image_downloads')
            db.execute('DROP TABLE IF EXISTS builtin_gpu_leases')
            db.execute('DROP TABLE IF EXISTS member_web_operations')
            db.execute('DROP TABLE IF EXISTS gpu_lease_cleanup')
            db.execute('DROP TABLE IF EXISTS gpu_idle_recovery_events')
            db.execute('DROP TABLE IF EXISTS cpu_run_cleanup')
            db.execute('PRAGMA user_version=4')
        reopened = Store(self.path, POLICY)
        with reopened.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 22)
            self.assertEqual(db.execute('SELECT status FROM cpu_runs WHERE id=?', (run_id,)).fetchone()[0], 'recovery_required')
            self.assertEqual(db.execute('SELECT count(*) FROM cpu_recovery_events').fetchone()[0], 0)

    def test_admin_recovers_verified_exit_and_queue_resumes(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        second = self.jobs.submit(MEMBER, JOB['id'], KEY2)
        self.scheduler.tick(self.now)
        self.scheduler.recover_after_restart()
        self.scheduler.tick(self.now + timedelta(seconds=1))
        self.assertEqual(self.row(second)['status'], 'queued')
        with self.assertRaises(PermissionError):
            self.jobs.recover_exited(MEMBER, first, self.runtime)
        with self.assertRaises(RecoveryUnavailable):
            self.jobs.recover_exited(ADMIN, first, self.runtime)
        self.runtime.result = {'id': CONTAINER, 'state': 'exited', 'exit_code': 3}
        self.assertEqual(self.jobs.recover_exited(ADMIN, first, self.runtime), 3)
        self.assertEqual((self.row(first)['status'], self.row(first)['exit_code']), ('failed', 3))
        with self.store.connect() as db:
            event = db.execute('SELECT actor_uid, previous_reason, container_id, exit_code FROM cpu_recovery_events').fetchone()
            self.assertEqual(tuple(event), (ADMIN.uid, 'controller_restarted', CONTAINER, 3))
        self.assertNotIn('recovered_by', self.jobs.history(MEMBER)[1])
        self.assertEqual(self.jobs.history(ADMIN)[1]['recovered_by'], ADMIN.uid)
        self.scheduler.tick(self.now + timedelta(seconds=2))
        self.assertEqual(self.row(second)['status'], 'running')
        with self.assertRaises(RecoveryUnavailable):
            self.jobs.recover_exited(ADMIN, first, self.runtime)

    def test_recovery_rejects_missing_wrong_or_unverified_container(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.jobs.reserve_next()
        self.jobs.require_recovery(first, 'start_uncertain')
        with self.assertRaises(RecoveryUnavailable):
            self.jobs.recover_exited(ADMIN, first, self.runtime)
        with self.store.transaction() as db:
            db.execute('UPDATE cpu_runs SET container_id=? WHERE id=?', (CONTAINER, first))
        for result in ({'id': 'f' * 64, 'state': 'exited', 'exit_code': 0},
                       {'id': CONTAINER, 'state': 'exited', 'exit_code': True},
                       {'id': CONTAINER, 'state': 'exited', 'exit_code': 256},
                       {'id': CONTAINER, 'state': 'running'}):
            self.runtime.result = result
            with self.subTest(result=result), self.assertRaises(RecoveryUnavailable):
                self.jobs.recover_exited(ADMIN, first, self.runtime)
        self.assertEqual(self.row(first)['status'], 'recovery_required')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM cpu_recovery_events').fetchone()[0], 0)

    def test_recovery_identifies_unique_lost_container_and_records_it(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.jobs.reserve_next()
        self.jobs.require_recovery(first, 'start_uncertain')
        self.runtime.find_lost_container = lambda run: CONTAINER
        self.runtime.result = {'id': CONTAINER, 'state': 'running'}
        with self.assertRaises(RecoveryUnavailable): self.jobs.recover_exited(ADMIN, first, self.runtime)
        self.assertIsNone(self.row(first)['container_id'])
        self.runtime.result = {'id': CONTAINER, 'state': 'exited', 'exit_code': 0}
        self.assertEqual(self.jobs.recover_exited(ADMIN, first, self.runtime), 0)
        self.assertEqual((self.row(first)['status'], self.row(first)['container_id']), ('completed', CONTAINER))
        with self.store.connect() as db:
            event = db.execute('SELECT previous_reason, container_id FROM cpu_recovery_events').fetchone()
            self.assertEqual(tuple(event), ('start_uncertain', CONTAINER))

    def test_recovery_audit_failure_rolls_back_state(self):
        first = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.scheduler.tick(self.now)
        self.scheduler.recover_after_restart()
        self.runtime.result = {'id': CONTAINER, 'state': 'exited', 'exit_code': 0}
        with self.store.transaction() as db:
            db.execute("CREATE TRIGGER reject_audit BEFORE INSERT ON cpu_recovery_events BEGIN SELECT RAISE(ABORT, 'audit failure'); END")
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.jobs.recover_exited(ADMIN, first, self.runtime)
        self.assertEqual(self.row(first)['status'], 'recovery_required')


    def test_retry_blocked_job_rechecks_membership_and_records_audit(self):
        run = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.runtime.member = False
        self.scheduler.tick(self.now)
        self.assertEqual(self.row(run)['status'], 'blocked')
        with self.assertRaises(PermissionError): self.jobs.retry(OTHER, run)
        self.jobs.retry(MEMBER, run)
        self.assertEqual((self.row(run)['status'], self.row(run)['reason']), ('queued', 'retry_requested'))
        self.scheduler.tick(self.now)
        self.assertEqual(self.row(run)['status'], 'blocked')
        self.runtime.member = True
        self.jobs.retry(MEMBER, run)
        self.scheduler.tick(self.now)
        self.assertEqual(self.row(run)['status'], 'running')
        with self.store.connect() as db:
            rows = db.execute('SELECT actor_uid, previous_reason FROM cpu_retry_events ORDER BY id').fetchall()
            self.assertEqual([tuple(row) for row in rows], [(MEMBER.uid, 'identity_unverified'), (MEMBER.uid, 'identity_unverified')])
        self.assertEqual(self.jobs.history(MEMBER)[0]['retry_count'], 2)
        self.assertNotIn('last_retry_by', self.jobs.history(MEMBER)[0])
        self.assertEqual(self.jobs.history(ADMIN)[0]['last_retry_by'], MEMBER.uid)
        with self.assertRaises(RetryUnavailable): self.jobs.retry(MEMBER, run)

    def test_retry_rejects_changed_approval_or_evidence_of_started_container(self):
        run = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.jobs.reserve_next()
        self.jobs.block_before_start(run, 'preflight_failed')
        image = 'ghcr.io/gnuvil/example:2.0@sha256:' + 'b' * 64
        revision = self.store.request_image_update(MEMBER, JOB['id'], image)
        self.store.decide_image_update(ADMIN, revision, True)
        with self.assertRaises(RetryUnavailable): self.jobs.retry(MEMBER, run)
        self.assertEqual(self.row(run)['status'], 'blocked')
        with self.store.transaction() as db:
            db.execute('UPDATE cpu_runs SET container_id=? WHERE id=?', (CONTAINER, run))
        with self.assertRaises(RetryUnavailable): self.jobs.retry(MEMBER, run)
        with self.store.connect() as db: self.assertEqual(db.execute('SELECT count(*) FROM cpu_retry_events').fetchone()[0], 0)

    def test_migrate_v6_preserves_blocked_work(self):
        run = self.jobs.submit(MEMBER, JOB['id'], KEY1)
        self.jobs.reserve_next()
        self.jobs.block_before_start(run, 'preflight_failed')
        with self.store.transaction() as db:
            db.execute('DROP TABLE cpu_retry_events')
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
            db.execute("DROP TRIGGER IF EXISTS discord_lease_queued")
            db.execute("DROP TRIGGER IF EXISTS discord_lease_progress")
            db.execute("DROP TABLE IF EXISTS discord_lease_reminders")
            db.execute('DROP TABLE IF EXISTS discord_outbox')
            db.execute('DROP TABLE IF EXISTS image_downloads')
            db.execute('DROP TABLE IF EXISTS builtin_gpu_leases')
            db.execute('DROP TABLE IF EXISTS member_web_operations')
            db.execute('DROP TABLE IF EXISTS gpu_lease_cleanup')
            db.execute('DROP TABLE IF EXISTS gpu_idle_recovery_events')
            db.execute('DROP TABLE IF EXISTS cpu_run_cleanup')
            db.execute('PRAGMA user_version=6')
        store = Store(self.path, POLICY)
        with store.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 22)
            self.assertEqual(db.execute('SELECT status FROM cpu_runs WHERE id=?', (run,)).fetchone()[0], 'blocked')
        CpuJobs(store).retry(MEMBER, run)


if __name__ == '__main__':
    unittest.main()
