"""GPU queue protocol and authorization using an injected runtime availability flag."""
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest

from test_platform_state import POLICY, SPEC, MEMBER, OTHER, ADMIN, attest_gpu
from test_platform_api import SECRET, req
from platform_api import Dispatcher, handle
from platform_gpu_queue import GpuQueueUnavailable
from platform_state import Store, timestamp, utcnow


class GpuQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'state.db', POLICY)
        self.store.register(MEMBER, {**SPEC, 'environment': {'PRIVATE': 'dont-share'}})
        self.store.decide(ADMIN, SPEC['id'], True)
        attest_gpu(self.store, SPEC['id'])
        self.request = req('platform-gpu-request', {'id': SPEC['id'], 'minutes': 60}, uid=MEMBER.uid)

    def test_new_requests_fail_closed_when_runtime_not_available(self):
        with self.assertRaises(GpuQueueUnavailable):
            handle(self.store, self.request, SECRET)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM leases').fetchone()[0], 0)

    def test_request_queue_privacy_and_cancel_while_unavailable(self):
        lease = handle(self.store, self.request, SECRET, gpu_enabled=True)['lease_id']
        snapshot = handle(self.store, req('platform-gpu-queue', {}, uid=OTHER.uid), SECRET)
        self.assertEqual(snapshot['waiting'][0]['service_id'], SPEC['id'])
        self.assertFalse(snapshot['waiting'][0]['can_manage'])
        self.assertNotIn(MEMBER.uid, str(snapshot))
        self.assertNotIn('dont-share', str(snapshot))
        with self.assertRaises(PermissionError):
            handle(self.store, req('platform-gpu-cancel', {'lease_id': lease}, uid=OTHER.uid), SECRET)
        self.assertTrue(handle(self.store, req('platform-gpu-cancel', {'lease_id': lease}, uid=MEMBER.uid), SECRET)['ok'])
        self.assertEqual(handle(self.store, req('platform-gpu-queue', {}, uid=MEMBER.uid), SECRET)['waiting'], [])

    def test_active_actions_require_owner_and_running_scheduler(self):
        lease = handle(self.store, self.request, SECRET, gpu_enabled=True)['lease_id']
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', expires_at=? WHERE id=?", (timestamp(utcnow() + timedelta(minutes=60)), lease))
        extend = req('platform-gpu-extend', {'lease_id': lease}, uid=MEMBER.uid)
        with self.assertRaises(GpuQueueUnavailable): handle(self.store, extend, SECRET)
        with self.assertRaises(PermissionError):
            handle(self.store, req('platform-gpu-release', {'lease_id': lease}, uid=OTHER.uid), SECRET, gpu_enabled=True)
        self.assertTrue(handle(self.store, extend, SECRET, gpu_enabled=True)['ok'])
        self.assertTrue(handle(self.store, req('platform-gpu-release', {'lease_id': lease}, uid=MEMBER.uid), SECRET, gpu_enabled=True)['ok'])
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM leases WHERE id=?', (lease,)).fetchone()[0], 'draining')
        with self.assertRaises(ValueError):
            handle(self.store, req('platform-gpu-cancel', {'lease_id': True}, uid=MEMBER.uid), SECRET)

    def test_dispatcher_defaults_to_disabled(self):
        dispatcher = Dispatcher(Path(self.tmp.name) / 'other.db', POLICY, SECRET)
        self.assertFalse(dispatcher.dispatch(req('platform-gpu-queue', {}))['available'])
        self.assertEqual(dispatcher.dispatch(self.request)['code'], 'gpu_unavailable')

if __name__ == '__main__': unittest.main()
