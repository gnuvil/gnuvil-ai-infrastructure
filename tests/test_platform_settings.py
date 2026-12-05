"""Reviewed changes to dynamic service settings; no workload execution."""
from pathlib import Path
import tempfile
import unittest

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY
from test_platform_compose import JOB
from platform_state import Store
from platform_cpu_jobs import CpuJobs
from platform_api import handle
from test_platform_api import req, SECRET


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'state.db', POLICY)
        self.store.register(MEMBER, JOB)
        self.store.decide(ADMIN, JOB['id'], True)
        self.store.attest_cpu_compatibility(ADMIN, 1, 'Ivy Bridge AVX dependencies reviewed')

    def test_owner_submits_admin_reviews_and_cpu_approval_is_fresh(self):
        jobs = CpuJobs(self.store)
        run = jobs.submit(MEMBER, JOB['id'], 'first-request-0001')
        changes = {'cpus': 2, 'memory_mib': 2048, 'environment': {'LOG_LEVEL': 'info'}}
        with self.assertRaises(PermissionError): self.store.request_spec_update(OTHER, JOB['id'], changes)
        revision = self.store.request_spec_update(MEMBER, JOB['id'], changes)
        with self.assertRaises(PermissionError): self.store.decide_image_update(MEMBER, revision, True)
        result = handle(self.store, req('platform-list', {}, uid=ADMIN.uid, groups='gnuvil-admins'), SECRET)
        item = result['services'][0]
        self.assertEqual(item['spec']['cpus'], 1)
        pending = next(rev for rev in item['revisions'] if rev['id'] == revision)
        self.assertEqual(pending['changes']['cpus'], {'before': 1, 'after': 2})
        self.assertEqual(pending['changes']['environment']['after'], {'LOG_LEVEL': 'info'})
        self.store.decide_image_update(ADMIN, revision, True)
        self.assertIsNone(jobs.reserve_next())
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT reason FROM cpu_runs WHERE id=?', (run,)).fetchone()[0], 'approval_changed')
        with self.assertRaisesRegex(ValueError, 'CPU 호환성'): jobs.submit(MEMBER, JOB['id'], 'second-request-002')
        self.store.attest_cpu_compatibility(ADMIN, revision, 'Updated Ivy Bridge dependencies reviewed')
        self.assertGreater(jobs.submit(MEMBER, JOB['id'], 'second-request-002'), run)

    def test_reject_unsafe_or_duplicate_changes(self):
        for invalid in ({'gpu': True}, {'mode': 'service'}, {'privileged': True}, {'cpus': 999},
                        {'environment': {'PATH;bad': 'x'}}, {'environment': {'SAFE': 'x\ny'}}, {}):
            with self.subTest(changes=invalid), self.assertRaises(ValueError):
                self.store.request_spec_update(MEMBER, JOB['id'], invalid)
        with self.assertRaises(ValueError): self.store.request_spec_update(MEMBER, JOB['id'], {'cpus': 1})
        revision = self.store.request_spec_update(MEMBER, JOB['id'], {'memory_mib': 2048})
        with self.assertRaises(ValueError): self.store.request_image_update(MEMBER, JOB['id'], 'ghcr.io/gnuvil/example:2@sha256:' + 'b'*64)
        self.store.decide_image_update(ADMIN, revision, False)
        with self.store.connect() as db:
            import json
            self.assertEqual(json.loads(db.execute('SELECT spec FROM services').fetchone()[0])['memory_mib'], POLICY['resources']['default_memory_mib'])


if __name__ == '__main__': unittest.main()
