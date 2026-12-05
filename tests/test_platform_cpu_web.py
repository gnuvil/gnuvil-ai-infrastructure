"""CPU request, status, log and permission UI using a simulated runtime."""
from pathlib import Path
from contextlib import nullcontext
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from test_portal import web
from test_platform_state import POLICY, SPEC
import platform_ui
from platform_api import Dispatcher
from platform_cpu_jobs import CpuJobs

TOKEN = 't' * 48


class Runtime:
    def logs(self, run): return '<script>unsafe</script>\nfinished'
    def exclusive(self): return nullcontext()
    def observe(self, run): return {'id': run['container_id'], 'state': 'exited', 'exit_code': 0}


class CpuWebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dispatcher = Dispatcher(Path(self.tmp.name) / 'state.db', POLICY, TOKEN, cpu_runtime=Runtime(), cpu_enabled=True)
        self.client = TestClient(web.app, base_url=web.SETTINGS['public_origin'])
        self.addCleanup(self.client.close)
        self.secret = patch.object(platform_ui, 'SECRET', TOKEN)
        self.secret.start(); self.addCleanup(self.secret.stop)
        async def request(payload): return self.dispatcher.dispatch(payload)
        self.sock = patch.object(web, 'controller_request', side_effect=request)
        self.sock.start(); self.addCleanup(self.sock.stop)
        self.member = {'X-Portal-Token': 'a' * 48, 'X-Platform-Identity-Token': TOKEN,
                       'X-Authentik-Uid': 'member', 'X-Authentik-Groups': 'gnuvil-members'}
        self.client.get('/platform', headers=self.member)
        self.member.update({'Origin': web.SETTINGS['public_origin'], 'X-CSRF-Token': self.client.cookies.get(web.COOKIE)})
        self.admin = {**self.member, 'X-Authentik-Uid': 'admin', 'X-Authentik-Groups': 'gnuvil-admins'}
        form = {'id': 'cpu-job', 'name': 'CPU 작업', 'image': SPEC['image'], 'mode': 'job', 'gpu': 'no', 'port': ''}
        self.client.post('/platform/register', headers=self.member, data=form)
        self.client.post('/platform/decision', headers=self.admin, data={'id': 'cpu-job', 'decision': 'approve'})

    def test_admin_attests_then_member_submits_and_cancels(self):
        self.assertNotIn('CPU 작업 요청</button>', self.client.get('/platform', headers=self.member).text)
        evidence = {'revision': '1', 'evidence': 'Ivy Bridge AVX compatibility checked'}
        self.assertEqual(self.client.post('/platform/cpu-attest', headers=self.member, data=evidence).status_code, 403)
        self.assertEqual(self.client.post('/platform/cpu-attest', headers=self.admin, data=evidence).status_code, 200)
        self.assertIn('CPU 작업 요청</button>', self.client.get('/platform', headers=self.member).text)
        request = {'id': 'cpu-job', 'request_key': 'test-request-0000001'}
        response = self.client.post('/platform/cpu-submit', headers=self.member, data=request)
        self.assertIn('대기 중', response.text)
        self.client.post('/platform/cpu-submit', headers=self.member, data=request)
        with self.dispatcher._store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM cpu_runs').fetchone()[0], 1)
        other = {**self.member, 'X-Authentik-Uid': 'other'}
        self.assertEqual(self.client.post('/platform/cpu-cancel', headers=other, data={'run_id': '1'}).status_code, 403)
        response = self.client.post('/platform/cpu-cancel', headers=self.member, data={'run_id': '1'})
        self.assertIn('취소됨', response.text)

    def test_logs_are_owner_only_and_escaped(self):
        self.client.post('/platform/cpu-attest', headers=self.admin, data={'revision': '1', 'evidence': 'Ivy Bridge AVX compatibility checked'})
        self.client.post('/platform/cpu-submit', headers=self.member, data={'id': 'cpu-job', 'request_key': 'test-request-0000001'})
        jobs = CpuJobs(self.dispatcher._store)
        jobs.reserve_next()
        jobs.mark_running(1, 'a' * 64)
        other = {**self.member, 'X-Authentik-Uid': 'other'}
        self.assertEqual(self.client.post('/platform/cpu-logs', headers=other, data={'run_id': '1'}).status_code, 403)
        response = self.client.post('/platform/cpu-logs', headers=self.member, data={'run_id': '1'})
        self.assertIn('&lt;script&gt;unsafe&lt;/script&gt;', response.text)
        self.assertNotIn('<script>unsafe</script>', response.text)

    def test_only_admin_can_recover_verified_exit(self):
        self.client.post('/platform/cpu-attest', headers=self.admin, data={'revision': '1', 'evidence': 'Ivy Bridge AVX compatibility checked'})
        self.client.post('/platform/cpu-submit', headers=self.member, data={'id': 'cpu-job', 'request_key': 'test-request-0000001'})
        jobs = CpuJobs(self.dispatcher._store)
        jobs.reserve_next()
        jobs.mark_running(1, 'a' * 64)
        jobs.recover_after_restart()
        self.assertNotIn('종료 확인 후 복구</button>', self.client.get('/platform', headers=self.member).text)
        self.assertIn('종료 확인 후 복구</button>', self.client.get('/platform/admin', headers=self.admin).text)
        self.assertEqual(self.client.post('/platform/cpu-recover', headers=self.member, data={'run_id': '1'}).status_code, 403)
        response = self.client.post('/platform/cpu-recover', headers=self.admin, data={'run_id': '1'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('종료 확인 후 복구됨', response.text)
        self.assertIn('운영진 admin', response.text)
        self.assertIn('종료 코드 0', response.text)

    def test_retry_is_owner_only_and_requeues_blocked_job(self):
        self.client.post('/platform/cpu-attest', headers=self.admin, data={'revision': '1', 'evidence': 'Ivy Bridge AVX compatibility checked'})
        self.client.post('/platform/cpu-submit', headers=self.member, data={'id': 'cpu-job', 'request_key': 'test-request-0000001'})
        jobs = CpuJobs(self.dispatcher._store)
        jobs.reserve_next()
        jobs.block_before_start(1, 'preflight_failed')
        self.assertIn('실행 재시도', self.client.get('/platform/jobs', headers=self.member).text)
        other = {**self.member, 'X-Authentik-Uid': 'other'}
        self.assertEqual(self.client.post('/platform/cpu-retry', headers=other, data={'run_id':'1'}).status_code, 403)
        response = self.client.post('/platform/cpu-retry', headers=self.member, data={'run_id':'1'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('재시도 요청됨', response.text)
        self.assertIn('재시도 1회', response.text)


if __name__ == '__main__': unittest.main()
