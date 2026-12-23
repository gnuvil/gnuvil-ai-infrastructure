"""GPU job runtime using mocked Docker and nvidia-smi; never launches containers."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from unittest.mock import Mock, patch
import unittest

from test_platform_state import POLICY, SPEC, MEMBER, OTHER, ADMIN, attest_gpu
from test_platform_api import SECRET, req
from platform_api import handle
from test_platform_image import metadata
from test_platform_sandbox import container, IMAGE_ID, CONTAINER_ID
from platform_sandbox import RuntimeRefused
from platform_gpu_runtime import GpuDockerRuntime, GPU_LABEL
from platform_gpu_queue import GpuQueue, GpuQueueUnavailable
from platform_scheduler import Scheduler
from platform_state import Principal, Store, validate_spec, utcnow

GPU = 'GPU-12345678-1234-1234-1234-123456789abc'
STARTED = '2026-01-01T00:00:00.000000000Z'
NETWORK_ID = 'c' * 64
JOB = validate_spec({**SPEC, 'id': 'gpu-job', 'mode': 'job', 'gpu': True, 'port': None, 'environment': {}}, POLICY)


class FakeGpu:
    def __init__(self): self.capability, self.idle = '7.0', True
    def gpu_lock(self): return nullcontext()
    def gpu_idle(self, limit): return self.idle
    def run(self, args, **kwargs): return f'{GPU}, {self.capability}\n'


class FakeCommand:
    def __init__(self):
        self.calls, self.created = [], False
        self.network_exists, self.network_attachments = True, {}
        self.obj = container()
        self.obj['Config']['Labels'] = {GPU_LABEL: '1', 'com.docker.compose.project': 'gnuvil-gpu-lease-1'}
        self.obj['HostConfig']['DeviceRequests'] = [{'Driver': 'nvidia', 'Count': 0, 'DeviceIDs': [GPU], 'Capabilities': [['gpu']], 'Options': {}}]
    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if args[0] == 'info':
            return json.dumps({'DockerRootDir': '/tmp', 'SecurityOptions': ['name=seccomp,profile=default'],
                               'MemoryLimit': True, 'SwapLimit': True, 'CPUCfsQuota': True, 'PidsLimit': True})
        if args[0] == 'ps':
            query = ' '.join(args)
            if '--all' in args:
                if GPU_LABEL in query and 'com.docker.compose.project=' in query:
                    return CONTAINER_ID if self.created else ''
                if 'label=' in query:
                    return CONTAINER_ID if self.created else ''
            return CONTAINER_ID if self.created and self.obj['State'].get('Status') == 'running' else ''
        if args[0] == 'compose': self.created = True; return ''
        if args[:2] == ('container', 'inspect'): return json.dumps(self.obj)
        if args[0] == 'start':
            self.obj['State'] = {'Status': 'running', 'StartedAt': STARTED, 'ExitCode': 0}
            return CONTAINER_ID
        if args[:2] == ('network', 'ls'):
            return NETWORK_ID if self.network_exists else ''
        if args[:2] == ('network', 'inspect'):
            project = self.obj['Config']['Labels']['com.docker.compose.project']
            return json.dumps({'Id': NETWORK_ID, 'Name': project + '_isolated', 'Internal': True, 'Driver': 'bridge',
                               'Labels': {'com.docker.compose.project': project}, 'Containers': self.network_attachments,
                               'IPAM': {'Config': [{'Subnet': '172.20.0.0/24', 'Gateway': '172.20.0.1'}]}})
        if args[:2] == ('container', 'rm'):
            self.created = False
            return CONTAINER_ID
        if args[:2] == ('network', 'rm'):
            self.network_exists = False
            return NETWORK_ID
        if args[0] == 'kill' and args[1] == '--signal=TERM':
            self.obj['State']['Status'] = 'exited'
            self.obj['State']['ExitCode'] = 143
            return CONTAINER_ID
        if args[0] == 'logs':
            if '--timestamps' in args:
                return ('2026-01-01T00:00:01.000000001Z result\n'
                        '2026-01-01T00:00:02.000000002Z <script>text</script>\x1b\n')
            return 'result\n<script>text</script>\x1b'
        raise AssertionError(args)


class GpuRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'state.db', POLICY)
        self.store.register(MEMBER, JOB)
        self.store.decide(ADMIN, JOB['id'], True)
        attest_gpu(self.store, JOB['id'])
        self.lease = self.store.request_lease(MEMBER, JOB['id'], JOB['id'], 60)
        mem = Path(self.tmp.name) / 'meminfo'
        mem.write_text('MemAvailable: 16777216 kB\n')
        cpu = Path(self.tmp.name) / 'cpuinfo'
        cpu.write_text('processor: 0\nflags: fpu avx sse\n')
        self.command, self.gpu = FakeCommand(), FakeGpu()
        self.runtime = GpuDockerRuntime(POLICY, Mock(is_current_member=lambda uid: True), self.store, self.gpu,
                                        {'idle_memory_mib': 64}, command=self.command, inspector=lambda _: metadata(JOB),
                                        meminfo=mem, cpuinfo=cpu)
        self.disk = patch('platform_gpu_runtime.shutil.disk_usage', return_value=Mock(free=30 * 1024**3))
        self.disk.start()
        self.addCleanup(self.disk.stop)
        self.scheduler = Scheduler(self.store, self.runtime)
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def row(self):
        with self.store.connect() as db:
            return dict(db.execute('SELECT * FROM leases WHERE id=?', (self.lease,)).fetchone())

    def test_scheduler_starts_attested_job_and_observes_exit(self):
        self.scheduler.tick(self.now)
        self.assertEqual(self.row()['status'], 'starting')
        with self.store.connect() as db:
            proof = db.execute('SELECT * FROM gpu_lease_workloads').fetchone()
            self.assertEqual((proof['container_id'], proof['image_id'], proof['gpu_uuid']), (CONTAINER_ID, IMAGE_ID, GPU))
        create = next((args, kw) for args, kw in self.command.calls if args[0] == 'compose')
        import yaml
        spec = yaml.safe_load(create[1]['input_text'])['services'][JOB['id']]
        self.assertEqual(spec['image'], IMAGE_ID)
        self.assertEqual(spec['network_mode'], 'none')
        self.assertEqual(spec['deploy']['resources']['reservations']['devices'][0]['device_ids'], [GPU])
        self.assertNotIn('ports', spec)
        self.scheduler.tick(self.now + timedelta(seconds=1))
        self.assertEqual(self.row()['status'], 'ready')
        snapshot = GpuQueue(self.store, available=True).snapshot(MEMBER)
        self.assertEqual(snapshot['active']['work_status'], 'running')
        self.assertTrue(snapshot['active']['work_checked_at'])
        self.command.obj['State']['Status'] = 'exited'
        self.command.obj['State']['ExitCode'] = 0
        self.scheduler.tick(self.now + timedelta(seconds=2))
        self.assertEqual(self.row()['status'], 'completed')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT exit_code FROM gpu_lease_workloads').fetchone()[0], 0)
        self.assertFalse(any(args[0] in {'kill', 'stop', 'rm', 'pull'} for args, _ in self.command.calls))

    def test_gpu_web_sharing_and_drain_before_signalling(self):
        self.store.cancel(MEMBER, self.lease)
        service_id = "web-gpu"
        spec = validate_spec({**SPEC, "id": service_id, "mode": "service", "gpu": True}, POLICY)
        self.store.register(MEMBER, spec)
        self.store.decide(ADMIN, service_id, True)
        attest_gpu(self.store, service_id)
        self.runtime.web_services = {service_id}
        self.runtime.inspector = lambda _: metadata(spec)
        queue = GpuQueue(self.store, available=True, web_services=self.runtime.web_services)
        self.lease = queue.request(MEMBER, service_id, 60, visibility="members")
        project = f"gnuvil-gpu-lease-{self.lease}"
        network = project + "_isolated"
        self.command.obj['Config']['Labels'] = {GPU_LABEL: str(self.lease), 'com.docker.compose.project': project}
        self.command.obj['NetworkSettings'] = {'Networks': {network: {'NetworkID': NETWORK_ID, 'IPAddress': '172.20.0.2'}}}
        self.command.obj['HostConfig']['NetworkMode'] = network
        source = "/srv/ai-data/member-services/web-gpu/data"
        self.runtime.storage = Mock(source=lambda service: source if service == service_id else None)
        self.command.obj['HostConfig']['Mounts'] = [{"Target": "/data", "Source": source, "Type": "bind",
                                                   "BindOptions": {"Propagation": "rprivate"}}]
        self.command.obj['Mounts'] = [{"Destination": "/data", "Source": source, "Type": "bind",
                                       "RW": True, "Propagation": "rprivate"}]
        self.runtime.gpu_policy['stop_timeout_seconds'] = 20
        self.gpu.wait_until = lambda predicate, *_: self.assertTrue(predicate())
        now = utcnow()
        self.scheduler.tick(now)
        self.assertEqual(self.row()['status'], 'starting')
        import yaml
        create = next(kw for args, kw in self.command.calls if args[0] == "compose")
        bind = yaml.safe_load(create["input_text"])["services"][service_id]["volumes"][0]
        self.assertEqual((bind["source"], bind["target"], bind["bind"]["create_host_path"]), (source, "/data", False))
        with patch("platform_gpu_runtime.probe", return_value={"ready": True, "busy": False, "drained": False}):
            self.scheduler.tick(now + timedelta(seconds=1))
        self.assertEqual(self.row()['status'], 'ready')
        with self.assertRaises(GpuQueueUnavailable):
            queue.cleanup(ADMIN, self.lease, self.runtime)
        address = f"172.20.0.2:{spec['port']}"
        outsider = Principal("outsider", frozenset())
        self.assertEqual(self.row()["visibility"], "members")
        self.assertEqual(self.runtime.web_route(MEMBER, service_id), address)
        self.assertEqual(self.runtime.web_route(OTHER, service_id), address)
        with self.assertRaises(PermissionError):
            self.runtime.web_route(outsider, service_id)
        queue.update_sharing(MEMBER, self.lease, "accounts", outsider.uid)
        self.assertEqual(self.runtime.web_route(outsider, service_id), address)
        with self.assertRaises(PermissionError):
            self.runtime.web_route(OTHER, service_id)
        queue.release(MEMBER, self.lease)
        for principal in (MEMBER, OTHER, outsider):
            with self.assertRaises(PermissionError):
                self.runtime.web_route(principal, service_id)
        with patch("platform_gpu_runtime.hold_drain_services", side_effect=[False, True, True]):
            self.scheduler.tick(now + timedelta(seconds=2))
            self.assertEqual(self.row()['status'], 'draining')
            self.assertFalse(any(args[0] == 'kill' for args, _ in self.command.calls))
            self.scheduler.tick(now + timedelta(seconds=3))
            self.scheduler.tick(now + timedelta(seconds=4))
        self.assertEqual(self.row()['status'], 'completed')
        self.assertIn(('kill', '--signal=TERM', '--', CONTAINER_ID), [args for args, _ in self.command.calls])
        with self.assertRaises(PermissionError):
            queue.cleanup(MEMBER, self.lease, self.runtime)
        self.command.network_attachments = {"other": {"Name": "attached"}}
        with self.assertRaises(GpuQueueUnavailable):
            queue.cleanup(ADMIN, self.lease, self.runtime)
        self.assertFalse(self.command.created)
        self.assertTrue(self.command.network_exists)
        self.assertIsNotNone(queue.history(ADMIN, 1)["items"][0]["cleanup_requested_at"])
        self.command.network_attachments = {}
        queue.cleanup(ADMIN, self.lease, self.runtime)
        queue.cleanup(ADMIN, self.lease, self.runtime)
        self.assertFalse(self.command.network_exists)
        row = queue.history(ADMIN, 1)["items"][0]
        self.assertIsNotNone(row["cleaned_at"])
        self.assertFalse(row["has_workload"])
        self.assertEqual(row["exit_code"], 143)
        self.assertEqual(sum(args[:2] == ("container", "rm") for args, _ in self.command.calls), 1)
        self.assertEqual(sum(args[:2] == ("network", "rm") for args, _ in self.command.calls), 1)


    @unittest.skipUnless(shutil.which('docker'), 'Docker CLI is unavailable')
    def test_compose_config_validates_pinned_gpu_device_without_daemon(self):
        self.scheduler.tick(self.now)
        create = next(kw for args, kw in self.command.calls if args[0] == 'compose')
        result = subprocess.run(['docker', 'compose', '--file', '-', '--profile', 'member-' + JOB['id'], 'config', '--format', 'json'],
                                input=create['input_text'], text=True, capture_output=True, cwd=self.tmp.name,
                                env={**os.environ, 'COMPOSE_DISABLE_ENV_FILE': '1'}, timeout=15, check=True)
        service = json.loads(result.stdout)['services'][JOB['id']]
        self.assertEqual(service['image'], IMAGE_ID)
        self.assertEqual(service['deploy']['resources']['reservations']['devices'][0]['device_ids'], [GPU])
        self.assertEqual(service['network_mode'], 'none')
        self.assertNotIn('ports', service)

    def test_absent_recovery_checks_docker_and_gpu_before_reopening_queue(self):
        queue = GpuQueue(self.store, available=True)
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='recovery_required', reason='start uncertain' WHERE id=?", (self.lease,))
        with self.assertRaises(PermissionError):
            queue.recover_absent(MEMBER, self.lease, self.runtime)
        self.command.created = True
        with self.assertRaises(GpuQueueUnavailable):
            queue.recover_absent(ADMIN, self.lease, self.runtime)
        self.command.created = False
        self.gpu.idle = False
        with self.assertRaises(GpuQueueUnavailable):
            queue.recover_absent(ADMIN, self.lease, self.runtime)
        self.assertEqual(self.row()["status"], "recovery_required")
        self.gpu.idle = True
        queue.recover_absent(ADMIN, self.lease, self.runtime)
        self.assertEqual((self.row()["status"], self.row()["reason"]), ("failed", "recovered_absent"))
        with self.store.connect() as db:
            event = db.execute("SELECT actor_uid, previous_reason, recorded_container_id FROM gpu_idle_recovery_events").fetchone()
            self.assertEqual(tuple(event), (ADMIN.uid, "start uncertain", None))
        self.assertTrue(queue.history(ADMIN, 1)["items"][0]["idle_recovered_at"])
        self.assertFalse(any(args[0] in {"start", "kill", "rm"} for args, _ in self.command.calls))

    def test_absent_recovery_checks_recorded_container_even_without_labels(self):
        def command(args, **kwargs):
            return CONTAINER_ID if args[-1] == "id=" + CONTAINER_ID else ""

        self.runtime.command = Mock(side_effect=command)
        self.assertFalse(self.runtime.verify_absent_lease(self.lease, CONTAINER_ID))
        self.assertEqual(self.runtime.command.call_count, 3)

    def test_wrong_gpu_or_unverified_isolation_cannot_start(self):
        self.gpu.capability = '8.0'
        with self.assertRaises(RuntimeRefused): self.runtime.gpu_idle()
        self.gpu.capability = '7.0'
        self.command.obj['HostConfig']['Privileged'] = True
        self.scheduler.tick(self.now)
        self.assertEqual(self.row()['status'], 'recovery_required')
        self.assertFalse(any(args[0] == 'start' for args, _ in self.command.calls))

    def test_device_or_bind_access_blocks_gpu_idle_even_without_gpu_processes(self):
        self.command.created = True
        self.command.obj['State'] = {'Status': 'running', 'StartedAt': STARTED}
        self.command.obj['HostConfig']['DeviceRequests'] = None
        for change in ({'Mounts': [{'Type': 'bind', 'Source': '/dev', 'Destination': '/hostdev'}]},
                       {'HostConfig.DeviceCgroupRules': ['c 195:* rwm']}):
            self.command.obj['Mounts'] = []
            self.command.obj['HostConfig']['DeviceCgroupRules'] = None
            if 'Mounts' in change:
                self.command.obj['Mounts'] = change['Mounts']
            else:
                self.command.obj['HostConfig']['DeviceCgroupRules'] = change['HostConfig.DeviceCgroupRules']
            with self.subTest(change=change):
                self.assertFalse(self.runtime.gpu_idle())

    def test_another_gpu_reservation_requires_recovery(self):
        self.scheduler.tick(self.now)
        self.scheduler.tick(self.now + timedelta(seconds=1))
        with patch.object(self.runtime, '_running_gpu_containers', return_value={CONTAINER_ID, 'b' * 64}):
            self.scheduler.tick(self.now + timedelta(seconds=2))
        self.assertEqual(self.row()['status'], 'recovery_required')
        self.assertFalse(any(args[0] in {'kill', 'stop', 'rm'} for args, _ in self.command.calls))

    def test_cli_restart_or_gpu_override_requires_recovery(self):
        self.scheduler.tick(self.now)
        self.scheduler.tick(self.now + timedelta(seconds=1))
        self.command.obj['State']['StartedAt'] = '2026-01-01T00:05:00Z'
        self.scheduler.tick(self.now + timedelta(seconds=2))
        self.assertEqual(self.row()['status'], 'recovery_required')
        self.assertFalse(any(args[0] in {'kill', 'stop', 'rm'} for args, _ in self.command.calls))

    def test_early_exit_failure_releases_gpu_without_forcing_stop(self):
        self.scheduler.tick(self.now)
        self.command.obj['State']['Status'] = 'exited'
        self.command.obj['State']['ExitCode'] = 3
        self.scheduler.tick(self.now + timedelta(seconds=1))
        self.assertEqual(self.row()['status'], 'failed')
        self.assertFalse(any(args[0] in {'kill', 'stop', 'rm'} for args, _ in self.command.calls))

    def test_expired_busy_job_is_not_forced_to_stop(self):
        self.scheduler.tick(self.now)
        self.scheduler.tick(self.now + timedelta(seconds=1))
        self.scheduler.tick(self.now + timedelta(minutes=61))
        self.scheduler.tick(self.now + timedelta(minutes=62))
        self.assertEqual(self.row()['status'], 'draining')
        self.assertFalse(any(args[0] in {'kill', 'stop', 'rm'} for args, _ in self.command.calls))

    def test_failed_job_during_drain_is_not_reported_as_completed(self):
        self.scheduler.tick(self.now)
        self.scheduler.tick(self.now + timedelta(seconds=1))
        self.scheduler.tick(self.now + timedelta(minutes=61))
        self.command.obj['State']['Status'] = 'exited'
        self.command.obj['State']['ExitCode'] = 9
        self.scheduler.tick(self.now + timedelta(minutes=62))
        self.scheduler.tick(self.now + timedelta(minutes=63))
        self.assertEqual(self.row()['status'], 'failed')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT exit_code FROM gpu_lease_workloads').fetchone()[0], 9)

    def test_logs_require_lease_owner_and_verified_container(self):
        self.scheduler.tick(self.now)
        payload = req('platform-gpu-logs', {'lease_id': self.lease}, uid=MEMBER.uid)
        result = handle(self.store, payload, SECRET, gpu_runtime=self.runtime)
        self.assertIn('result', result['logs'])
        self.assertNotIn('\x1b', result['logs'])
        with self.assertRaises(PermissionError):
            handle(self.store, req('platform-gpu-logs', {'lease_id': self.lease}, uid='other'), SECRET, gpu_runtime=self.runtime)
        self.command.obj['Config']['Labels'][GPU_LABEL] = '999'
        with self.assertRaises(RuntimeRefused):
            handle(self.store, payload, SECRET, gpu_runtime=self.runtime)

    def test_log_tail_parses_timestamps_and_resume_cursor(self):
        self.scheduler.tick(self.now)
        result = handle(self.store, req('platform-gpu-log-tail', {'lease_id': self.lease}, uid=MEMBER.uid),
                        SECRET, gpu_runtime=self.runtime)
        self.assertTrue(result['ok'])
        self.assertEqual([(item['ts'], item['text']) for item in result['lines']],
                         [(1767225601000000, 'result'), (1767225602000000, '<script>text</script>')])
        self.assertTrue(result['running'])
        self.assertEqual(result['exit_code'], 0)
        logs = [args for args, _ in self.command.calls if args[0] == 'logs']
        self.assertEqual(logs[-1], ('logs', '--tail', '200', '--timestamps', '--', CONTAINER_ID))
        resumed = handle(self.store, req('platform-gpu-log-tail', {'lease_id': self.lease, 'after': 1767225601500000},
                                         uid=MEMBER.uid), SECRET, gpu_runtime=self.runtime)
        self.assertTrue(resumed['ok'])
        logs = [args for args, _ in self.command.calls if args[0] == 'logs']
        self.assertEqual(logs[-1], ('logs', '--since', '1767225601.500000000', '--timestamps', '--', CONTAINER_ID))

    def test_log_tail_reports_exit_state(self):
        self.scheduler.tick(self.now)
        self.command.obj['State'] = {'Status': 'exited', 'StartedAt': STARTED, 'ExitCode': 3}
        result = handle(self.store, req('platform-gpu-log-tail', {'lease_id': self.lease}, uid=MEMBER.uid),
                        SECRET, gpu_runtime=self.runtime)
        self.assertTrue(result['ok'])
        self.assertFalse(result['running'])
        self.assertEqual(result['exit_code'], 3)

    def test_log_tail_requires_owner_and_bounded_cursor(self):
        self.scheduler.tick(self.now)
        with self.assertRaises(PermissionError):
            handle(self.store, req('platform-gpu-log-tail', {'lease_id': self.lease}, uid='other'),
                   SECRET, gpu_runtime=self.runtime)
        for after in (0, -1, 10 ** 17, '1767225601500000', 1.5, True):
            with self.assertRaises(ValueError):
                handle(self.store, req('platform-gpu-log-tail', {'lease_id': self.lease, 'after': after},
                                      uid=MEMBER.uid), SECRET, gpu_runtime=self.runtime)
        self.command.obj['Config']['Labels'][GPU_LABEL] = '999'
        result = handle(self.store, req('platform-gpu-log-tail', {'lease_id': self.lease}, uid=MEMBER.uid),
                        SECRET, gpu_runtime=self.runtime)
        self.assertFalse(result['ok'])
        self.assertEqual(result['code'], 'unavailable')

    def test_v12_migration_does_not_invent_workload_identity(self):
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='starting' WHERE id=?", (self.lease,))
            db.execute('DROP TRIGGER IF EXISTS discord_lease_event')
            db.execute('DROP TRIGGER IF EXISTS discord_cpu_event')
            db.execute("DROP TRIGGER IF EXISTS discord_lease_queued")
            db.execute("DROP TRIGGER IF EXISTS discord_lease_progress")
            db.execute("DROP TABLE IF EXISTS discord_lease_reminders")
            db.execute('DROP TABLE IF EXISTS discord_outbox')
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
            db.execute('PRAGMA user_version=12')
        reopened = Store(self.store.path, POLICY)
        scheduler = Scheduler(reopened, self.runtime)
        scheduler.recover_after_restart()
        with reopened.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM leases').fetchone()[0], 'recovery_required')
            self.assertEqual(db.execute('SELECT count(*) FROM gpu_lease_workloads').fetchone()[0], 0)

    def test_recovery_requires_admin_exited_container_and_idle_gpu(self):
        self.scheduler.tick(self.now)
        self.scheduler.recover_after_restart()
        queue = GpuQueue(self.store)
        with self.assertRaises(PermissionError): queue.recover(MEMBER, self.lease, self.runtime)
        with self.assertRaises(GpuQueueUnavailable): queue.recover(ADMIN, self.lease, self.runtime)
        self.command.obj['State']['Status'] = 'exited'
        self.command.obj['State']['ExitCode'] = 3
        self.gpu.idle = False
        with self.assertRaises(GpuQueueUnavailable): queue.recover(ADMIN, self.lease, self.runtime)
        self.assertEqual(self.row()['status'], 'recovery_required')
        self.gpu.idle = True
        self.assertEqual(queue.recover(ADMIN, self.lease, self.runtime), 3)
        self.assertEqual(self.row()['status'], 'failed')
        with self.store.connect() as db:
            event = db.execute('SELECT actor_uid, exit_code FROM gpu_lease_recovery_events').fetchone()
            self.assertEqual(tuple(event), (ADMIN.uid, 3))
        self.assertFalse(any(args[0] in {'kill', 'stop', 'rm'} for args, _ in self.command.calls))

    def test_recovery_can_identify_unique_lost_exited_container(self):
        self.scheduler.tick(self.now)
        with self.store.transaction() as db:
            db.execute('DELETE FROM gpu_lease_workloads')
            db.execute("UPDATE leases SET status='recovery_required', reason='start uncertain' WHERE id=?", (self.lease,))
        self.command.obj['State']['Status'] = 'exited'
        self.command.obj['State']['ExitCode'] = 0
        self.assertEqual(GpuQueue(self.store).recover(ADMIN, self.lease, self.runtime), 0)
        with self.store.connect() as db:
            row = db.execute('SELECT container_id, exit_code FROM gpu_lease_workloads').fetchone()
            self.assertEqual(tuple(row), (CONTAINER_ID, 0))
        self.assertEqual(self.row()['status'], 'completed')

if __name__ == '__main__': unittest.main()
