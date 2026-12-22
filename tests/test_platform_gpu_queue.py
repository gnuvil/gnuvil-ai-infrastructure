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
from service_runtime import ControlRefused


class GpuQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'state.db', POLICY)
        self.store.register(MEMBER, {**SPEC, 'mode': 'job', 'port': None, 'environment': {'PRIVATE': 'dont-share'}})
        self.store.decide(ADMIN, SPEC['id'], True)
        attest_gpu(self.store, SPEC['id'])
        self.request = req('platform-gpu-request', {'id': SPEC['id'], 'minutes': 60}, uid=MEMBER.uid)

    def test_new_requests_fail_closed_when_runtime_not_available(self):
        with self.assertRaises(GpuQueueUnavailable):
            handle(self.store, self.request, SECRET)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM leases').fetchone()[0], 0)

    def test_web_service_is_not_accepted_by_job_only_runtime(self):
        web = {**SPEC, 'id': 'gpu-web'}
        self.store.register(OTHER, web)
        self.store.decide(ADMIN, web['id'], True)
        attest_gpu(self.store, web['id'])
        with self.assertRaises(ValueError):
            handle(self.store, req('platform-gpu-request', {'id': web['id'], 'minutes': 60}, uid=OTHER.uid), SECRET, gpu_enabled=True)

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

    def test_scope_defaults_to_private_and_any_service_can_change_it(self):
        lease = handle(self.store, self.request, SECRET, gpu_enabled=True)['lease_id']
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT visibility FROM leases WHERE id=?', (lease,)).fetchone()[0], 'private')
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', expires_at=? WHERE id=?",
                       (timestamp(utcnow() + timedelta(minutes=60)), lease))
        sharing = req('platform-gpu-sharing', {'lease_id': lease, 'visibility': 'members', 'accounts': ''}, uid=MEMBER.uid)
        self.assertTrue(handle(self.store, sharing, SECRET, gpu_enabled=True)['ok'])
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT visibility FROM leases WHERE id=?', (lease,)).fetchone()[0], 'members')

    def test_active_actions_require_owner_and_running_scheduler(self):
        lease = handle(self.store, self.request, SECRET, gpu_enabled=True)['lease_id']
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', expires_at=? WHERE id=?", (timestamp(utcnow() + timedelta(minutes=60)), lease))
        extend = req('platform-gpu-extend', {'lease_id': lease, 'expected_extensions': 0}, uid=MEMBER.uid)
        with self.assertRaises(GpuQueueUnavailable): handle(self.store, extend, SECRET)
        with self.assertRaises(PermissionError):
            handle(self.store, req('platform-gpu-release', {'lease_id': lease}, uid=OTHER.uid), SECRET, gpu_enabled=True)
        self.assertTrue(handle(self.store, extend, SECRET, gpu_enabled=True)['ok'])
        with self.assertRaisesRegex(ValueError, '이미 사용권이 연장'):
            handle(self.store, extend, SECRET, gpu_enabled=True)
        fresh = req('platform-gpu-extend', {'lease_id': lease, 'expected_extensions': 1}, uid=MEMBER.uid)
        self.assertTrue(handle(self.store, fresh, SECRET, gpu_enabled=True)['ok'])
        self.assertTrue(handle(self.store, req('platform-gpu-release', {'lease_id': lease}, uid=MEMBER.uid), SECRET, gpu_enabled=True)['ok'])
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM leases WHERE id=?', (lease,)).fetchone()[0], 'draining')
        with self.assertRaises(ValueError):
            handle(self.store, req('platform-gpu-cancel', {'lease_id': True}, uid=MEMBER.uid), SECRET)

    def test_estimate_requires_a_ready_lease_with_known_expiry(self):
        active = handle(self.store, self.request, SECRET, gpu_enabled=True)["lease_id"]
        now = utcnow()
        expiry = timestamp(now + timedelta(minutes=10))
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', expires_at=? WHERE id=?", (expiry, active))
            for owner in (OTHER.uid, ADMIN.uid):
                db.execute("""INSERT INTO leases(owner_uid,service_id,gpu_group,requested_minutes,purpose,status,created_at)
                    VALUES (?,?,?,30,'','queued',?)""", (owner, SPEC["id"], SPEC["id"], timestamp(now)))
        request = req("platform-gpu-queue", {}, uid=MEMBER.uid)
        waiting = handle(self.store, request, SECRET, gpu_enabled=True)["waiting"]
        self.assertEqual([item["estimated_start_at"] for item in waiting], [expiry, timestamp(now + timedelta(minutes=40))])
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='draining' WHERE id=?", (active,))
        waiting = handle(self.store, request, SECRET, gpu_enabled=True)["waiting"]
        self.assertEqual([item["estimated_start_at"] for item in waiting], [None, None])

    def test_dispatcher_defaults_to_disabled(self):
        dispatcher = Dispatcher(Path(self.tmp.name) / 'other.db', POLICY, SECRET)
        self.assertFalse(dispatcher.dispatch(req('platform-gpu-queue', {}))['available'])
        self.assertEqual(dispatcher.dispatch(self.request)['code'], 'gpu_unavailable')

    def test_history_paginates_and_never_exposes_other_members(self):
        with self.store.transaction() as db:
            for uid in [MEMBER.uid] * 21 + [OTHER.uid]:
                db.execute("""INSERT INTO leases(owner_uid, service_id, gpu_group, requested_minutes, purpose, status, created_at)
                              VALUES (?, ?, ?, 60, '', 'completed', ?)""", (uid, SPEC['id'], SPEC['id'], timestamp(utcnow())))
        first = handle(self.store, req('platform-gpu-history', {'page': 1}, uid=MEMBER.uid), SECRET)
        second = handle(self.store, req('platform-gpu-history', {'page': 2}, uid=MEMBER.uid), SECRET)
        self.assertTrue(first['has_next'])
        self.assertEqual((len(first['items']), len(second['items'])), (20, 1))
        self.assertNotIn(OTHER.uid, str(first))
        admin = handle(self.store, req('platform-gpu-history', {'page': 1}, uid=ADMIN.uid, groups='gnuvil-admins'), SECRET)
        self.assertIn(OTHER.uid, str(admin))
        with self.assertRaises(ValueError):
            handle(self.store, req('platform-gpu-history', {'page': True}, uid=MEMBER.uid), SECRET)

    def test_history_filters_builtin_name_status_and_utc_date(self):
        with self.store.transaction() as db:
            for owner, status, day in [(MEMBER.uid, "completed", "01"), (OTHER.uid, "completed", "01"),
                                        (MEMBER.uid, "failed", "01"), (MEMBER.uid, "completed", "02")]:
                lease = db.execute("""INSERT INTO leases(owner_uid,service_id,gpu_group,requested_minutes,purpose,status,created_at)
                    VALUES (?,'builtin:llamacpp','builtin:llamacpp',60,'',?,?)""",
                    (owner, status, f"2026-01-{day}T12:00:00+00:00")).lastrowid
                db.execute("INSERT INTO builtin_gpu_leases(lease_id,service,name) VALUES (?,'llamacpp','llama.cpp')", (lease,))
        filters = {"page": 1, "service": "LLAMA.CPP", "status": "completed", "from": "2026-01-01", "to": "2026-01-01"}
        result = handle(self.store, req("platform-gpu-history", filters, uid=MEMBER.uid), SECRET)
        self.assertEqual([(row["service_name"], row["status"]) for row in result["items"]], [("llama.cpp", "completed")])
        self.assertNotIn("owner_uid", result["items"][0])
        with self.assertRaises(ValueError):
            handle(self.store, req("platform-gpu-history", {**filters, "from": "2026-01-02"}, uid=MEMBER.uid), SECRET)

    def test_history_shows_owner_names_with_uid_fallback(self):
        handle(self.store, req('platform-gpu-request', {'id': SPEC['id'], 'minutes': 60, 'name': '홍길동'}, uid=MEMBER.uid),
               SECRET, gpu_enabled=True)
        with self.store.transaction() as db:
            db.execute("""INSERT INTO leases(owner_uid, service_id, gpu_group, requested_minutes, purpose, status, created_at)
                          VALUES (?, ?, ?, 60, '', 'completed', ?)""", (OTHER.uid, SPEC['id'], SPEC['id'], timestamp(utcnow())))
        admin = handle(self.store, req('platform-gpu-history', {'page': 1}, uid=ADMIN.uid, groups='gnuvil-admins'), SECRET)
        self.assertEqual({item['owner_uid']: item['owner_name'] for item in admin['items']},
                         {MEMBER.uid: '홍길동', OTHER.uid: None})
        member = handle(self.store, req('platform-gpu-history', {'page': 1}, uid=MEMBER.uid), SECRET)
        self.assertNotIn('owner_uid', member['items'][0])

    def test_idle_shutdown_is_fenced_from_active_lease(self):
        dispatcher = Dispatcher(self.store.path, POLICY, SECRET)
        dispatcher.guard_idle_stop()
        lease = handle(self.store, self.request, SECRET, gpu_enabled=True)['lease_id']
        dispatcher.guard_idle_stop()  # Waiting members do not pin an unleased service.
        for status in ('starting', 'ready', 'draining', 'stopping', 'blocked', 'recovery_required'):
            with self.store.transaction() as db:
                db.execute("UPDATE leases SET status=? WHERE id=?", (status, lease))
            with self.subTest(status=status), self.assertRaises(ControlRefused):
                dispatcher.guard_idle_stop()

    def test_no_direct_builtin_start_guard_remains(self):
        # The scheduler is the only start path, whether or not it is enabled.
        self.assertFalse(hasattr(Dispatcher, 'guard_builtin_gpu'))

    def test_members_see_holder_names_not_account_ids(self):
        named = req('platform-gpu-request', {'id': SPEC['id'], 'minutes': 60, 'name': '홍길동'}, uid=MEMBER.uid)
        handle(self.store, named, SECRET, gpu_enabled=True)
        view = handle(self.store, req('platform-gpu-queue', {}, uid=OTHER.uid), SECRET)
        self.assertEqual(view['waiting'][0]['holder_name'], '홍길동')
        self.assertNotIn(MEMBER.uid, str(view))

    def test_unusable_holder_names_are_ignored_not_stored(self):
        for index, name in enumerate(('', ' ', 'x' * 49, 'bad\nname', 7)):
            with self.subTest(name=name):
                request = req('platform-gpu-request', {'id': SPEC['id'], 'minutes': 60, 'name': name}, uid=MEMBER.uid)
                lease = handle(self.store, request, SECRET, gpu_enabled=True)['lease_id']
                view = handle(self.store, req('platform-gpu-queue', {}, uid=MEMBER.uid), SECRET)
                self.assertIsNone(view['waiting'][0]['holder_name'])
                handle(self.store, req('platform-gpu-cancel', {'lease_id': lease}, uid=MEMBER.uid), SECRET)

    def test_snapshot_explains_why_extension_is_unavailable(self):
        lease = handle(self.store, self.request, SECRET, gpu_enabled=True)['lease_id']
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', expires_at=? WHERE id=?",
                       (timestamp(utcnow() + timedelta(minutes=60)), lease))
        view = lambda: handle(self.store, req('platform-gpu-queue', {}, uid=MEMBER.uid), SECRET)['active']['extend_block']
        self.assertIsNone(view())
        self.store.register(OTHER, {**SPEC, 'id': 'other-job', 'mode': 'job', 'port': None})
        self.store.decide(ADMIN, 'other-job', True)
        attest_gpu(self.store, 'other-job')
        handle(self.store, req('platform-gpu-request', {'id': 'other-job', 'minutes': 60}, uid=OTHER.uid), SECRET, gpu_enabled=True)
        self.assertEqual(view(), 'waiting')
        with self.assertRaisesRegex(ValueError, '대기 중이어서'):
            handle(self.store, req('platform-gpu-extend', {'lease_id': lease, 'expected_extensions': 0}, uid=MEMBER.uid),
                   SECRET, gpu_enabled=True)

if __name__ == '__main__': unittest.main()
