"""Reviewed changes to dynamic service settings; no workload execution."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, attest_gpu
from test_platform_compose import JOB
from legacy_cpu import CPU_SPEC, insert_cpu_service
from platform_state import Store, validate_policy
from platform_api import handle
from test_platform_api import req, SECRET


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'state.db', POLICY)
        self.store.register(MEMBER, JOB)
        self.store.decide(ADMIN, JOB['id'], True)
        attest_gpu(self.store, JOB['id'])

    def test_owner_submits_admin_reviews_and_gpu_check_must_be_repeated(self):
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
        with self.assertRaisesRegex(ValueError, 'V100 호환성'):
            self.store.request_lease(MEMBER, JOB['id'], JOB['id'], 60)
        attest_gpu(self.store, JOB['id'])
        self.assertGreater(self.store.request_lease(MEMBER, JOB['id'], JOB['id'], 60), 0)

    def test_reject_unsafe_or_duplicate_changes(self):
        for invalid in ({'gpu': False}, {'mode': 'service'}, {'privileged': True}, {'cpus': 999},
                        {'web_access': {'scope': 'owner', 'entries': []}},
                        {'environment': {'PATH;bad': 'x'}}, {'environment': {'SAFE': 'x\ny'}}, {}):
            with self.subTest(changes=invalid), self.assertRaises(ValueError):
                self.store.request_spec_update(MEMBER, JOB['id'], invalid)
        with self.assertRaises(ValueError): self.store.request_spec_update(MEMBER, JOB['id'], {'cpus': 1})
        revision = self.store.request_spec_update(MEMBER, JOB['id'], {'memory_mib': 2048})
        with self.assertRaises(ValueError): self.store.request_image_update(MEMBER, JOB['id'], 'ghcr.io/gnuvil/example:2@sha256:' + 'b'*64)
        self.store.decide_image_update(ADMIN, revision, False)
        with self.store.connect() as db:
            self.assertEqual(json.loads(db.execute('SELECT spec FROM services').fetchone()[0])['memory_mib'], POLICY['resources']['default_memory_mib'])

    def test_cpu_only_registration_approval_and_change_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'GPU를 사용하는 서비스만'):
            self.store.register(MEMBER, {**JOB, 'id': 'new-cpu', 'gpu': False})
        waiting = {**CPU_SPEC, 'id': 'old-pending'}
        insert_cpu_service(self.store, status='pending', spec=waiting)
        with self.assertRaisesRegex(ValueError, 'GPU를 사용하는 서비스만'):
            self.store.decide(ADMIN, waiting['id'], True)
        self.store.decide(ADMIN, waiting['id'], False)  # Rejecting stays possible.
        insert_cpu_service(self.store)
        with self.assertRaisesRegex(ValueError, 'GPU를 사용하는 서비스만'):
            self.store.request_spec_update(MEMBER, CPU_SPEC['id'], {'cpus': 2})
        with self.assertRaises(ValueError):
            self.store.request_lease(MEMBER, CPU_SPEC['id'], CPU_SPEC['id'], 60)

    def test_retired_cpu_service_stays_visible_to_its_owner_but_leaves_the_catalog(self):
        insert_cpu_service(self.store)
        mine = handle(self.store, req('platform-list', {}, uid=MEMBER.uid), SECRET)
        self.assertIn(CPU_SPEC['id'], [item['id'] for item in mine['services']])
        catalog = handle(self.store, req('platform-catalog', {}, uid=OTHER.uid), SECRET)
        self.assertEqual([item['id'] for item in catalog['services']], [JOB['id']])
        self.assertFalse(catalog['truncated'])
        detail = handle(self.store, req('platform-catalog', {'id': CPU_SPEC['id']}, uid=MEMBER.uid), SECRET)
        self.assertEqual(detail, {'ok': False, 'code': 'not_found'})

    def test_retired_policy_section_is_ignored_not_required(self):
        legacy = deepcopy(POLICY)
        legacy['cpu_jobs'] = {'enabled': True, 'max_active': 4}
        self.assertNotIn('cpu_jobs', validate_policy(legacy))
        self.assertNotIn('cpu_jobs', POLICY)


if __name__ == '__main__': unittest.main()
