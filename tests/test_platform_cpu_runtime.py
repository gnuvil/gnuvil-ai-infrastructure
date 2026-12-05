"""CPU Docker runtime safety tests; no real Docker daemon or containers."""
import json
import os
import sys
from pathlib import Path
import tempfile
from unittest.mock import patch
import unittest

import yaml
from test_platform_state import ADMIN, MEMBER, POLICY, SPEC
from test_platform_image import metadata
import platform_cpu_runtime
from platform_cpu_runtime import CpuDockerRuntime, RuntimeRefused, LABEL, STORAGE_LABEL
from platform_state import Store, validate_spec
from platform_cpu_jobs import CpuJobs, CpuScheduler, RecoveryUnavailable

JOB = validate_spec({**SPEC, 'mode': 'job', 'gpu': False, 'port': None, 'environment': {}}, POLICY)
IMAGE_ID = 'sha256:' + 'f' * 64
CONTAINER_ID = 'a' * 64
RUN = {'id': 12, 'owner_uid': 'member', 'service_id': JOB['id'], 'revision_id': 1, 'spec': JOB}


def container():
    return {'Id': CONTAINER_ID, 'Image': IMAGE_ID, 'Mounts': [],
            'Config': {'Labels': {LABEL: '12'}, 'User': '65534:65534'},
            'State': {'Status': 'created'},
            'HostConfig': {'Runtime': 'runc', 'NetworkMode': 'none', 'ReadonlyRootfs': True,
                'Privileged': False, 'Memory': 1024 * 1048576, 'MemorySwap': 1024 * 1048576,
                'NanoCpus': 1000000000, 'PidsLimit': 128, 'PidMode': '', 'IpcMode': 'private',
                'Binds': None, 'Devices': None, 'DeviceRequests': None, 'CapAdd': None,
                'CapDrop': ['ALL'], 'SecurityOpt': ['no-new-privileges:true', 'seccomp=builtin'],
                'RestartPolicy': {'Name': 'no'}, 'LogConfig': {'Type': 'json-file', 'Config': {'max-size': '10m', 'max-file': '3'}}, 'Tmpfs': {'/tmp': 'size=64m,noexec,nosuid,nodev'}}}


class FakeCommand:
    def __init__(self): self.calls, self.obj, self.project_exists = [], container(), False
    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if args[0] == 'info':
            return json.dumps({'DockerRootDir': '/tmp', 'SecurityOptions': ['name=seccomp,profile=default'],
                               'MemoryLimit': True, 'SwapLimit': True, 'CPUCfsQuota': True, 'PidsLimit': True})
        if args[0] == 'ps':
            query = ' '.join(args)
            if 'label=com.docker.compose.project=' in query and LABEL not in query:
                return CONTAINER_ID if self.project_exists else ''
            if LABEL in query and 'com.docker.compose.project=' in query: return CONTAINER_ID
            return ''
        if args[0] == 'compose': return ''
        if args[:2] == ('container', 'inspect'): return json.dumps(self.obj)
        if args[0] == 'start': return CONTAINER_ID
        if args[0] == 'logs': return 'line one\n<script>text</script>\x1b'
        raise AssertionError(args)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        mem = Path(self.tmp.name) / 'meminfo'
        mem.write_text('MemAvailable: 16777216 kB\n')
        cpu = Path(self.tmp.name) / 'cpuinfo'
        cpu.write_text('processor: 0\nflags: fpu avx sse\nprocessor: 1\nflags: fpu avx sse\n')
        self.command = FakeCommand()
        self.runtime = CpuDockerRuntime(POLICY, unittest.mock.Mock(is_current_member=lambda uid: True),
                                       command=self.command, inspector=lambda _: metadata(JOB), meminfo=mem, cpuinfo=cpu,
                                       lock_path=Path(self.tmp.name) / 'cpu.lock')
        self.disk = patch('platform_cpu_runtime.shutil.disk_usage', return_value=unittest.mock.Mock(free=30 * 1024**3))
        self.disk.start()
        self.addCleanup(self.disk.stop)

    def test_job_storage_is_exclusive_and_requires_verified_mount(self):
        source = "/srv/ai-data/member-services/" + JOB["id"] + "/data"
        self.runtime.storage = unittest.mock.Mock(source=lambda _: source)
        command = self.command
        command.obj["Config"]["Labels"][STORAGE_LABEL] = JOB["id"]
        command.obj["HostConfig"]["Mounts"] = [{"Type": "bind", "Source": source, "Target": "/data",
                                               "BindOptions": {"Propagation": "rprivate"}}]
        command.obj["Mounts"] = [{"Type": "bind", "Source": source, "Destination": "/data", "RW": True,
                                  "Propagation": "rprivate"}]
        busy = False

        def docker(args, **kwargs):
            if args[0] == "ps" and any(STORAGE_LABEL in item for item in args):
                return CONTAINER_ID if busy else ""
            return command(args, **kwargs)

        self.runtime.command = docker
        busy = True
        with self.assertRaises(RuntimeRefused):
            self.runtime.start(RUN)
        self.assertFalse(any(args[0] == "compose" for args, _ in command.calls))
        busy = False
        self.assertEqual(self.runtime.start(RUN), CONTAINER_ID)
        create = next(kw for args, kw in command.calls if args[0] == "compose")
        service = yaml.safe_load(create["input_text"])["services"][JOB["id"]]
        self.assertEqual(service["volumes"][0]["source"], source)
        self.assertEqual(service["network_mode"], "none")

    def test_admin_cleanup_preserves_result_and_retries_lost_removal_response(self):
        store = Store(Path(self.tmp.name) / "cleanup.db", POLICY)
        store.register(MEMBER, JOB)
        store.decide(ADMIN, JOB["id"], True)
        store.attest_cpu_compatibility(ADMIN, 1, "Ivy Bridge compatibility verified")
        jobs = CpuJobs(store)
        run_id = jobs.submit(MEMBER, JOB["id"], "cpu-cleanup-test-request")
        with store.transaction() as db:
            db.execute("""UPDATE cpu_runs SET status='completed', ended_at='2026-01-01T00:00:00Z',
                          container_id=?, exit_code=0 WHERE id=?""", (CONTAINER_ID, run_id))
        obj = container()
        obj["Config"]["Labels"] = {LABEL: str(run_id), "com.docker.compose.project": f"gnuvil-cpu-run-{run_id}"}
        obj["State"] = {"Status": "running", "ExitCode": 0}
        exists, removals = True, 0

        def docker(args, **kwargs):
            nonlocal exists, removals
            if args[0] == "ps":
                return CONTAINER_ID if exists else ""
            if args[:2] == ("container", "inspect"):
                return json.dumps(obj)
            if args[:2] == ("container", "rm"):
                self.assertEqual(args, ("container", "rm", "--", CONTAINER_ID))
                exists = False
                removals += 1
                raise RuntimeRefused("response lost")
            self.fail(args)

        self.runtime.command = docker
        with self.assertRaises(PermissionError):
            jobs.cleanup(MEMBER, run_id, self.runtime)
        with self.assertRaises(RecoveryUnavailable):
            jobs.cleanup(ADMIN, run_id, self.runtime)
        self.assertEqual(removals, 0)
        obj["State"]["Status"] = "exited"
        with self.assertRaises(RecoveryUnavailable):
            jobs.cleanup(ADMIN, run_id, self.runtime)
        jobs.cleanup(ADMIN, run_id, self.runtime)
        row = jobs.search_history(MEMBER, {"service": "", "status": "", "from": "", "to": "", "page": 1})["items"][0]
        self.assertEqual((removals, row["status"], row["exit_code"]), (1, "completed", 0))
        self.assertIsNotNone(row["cleaned_at"])

    def test_scheduler_runtime_records_exit_without_real_docker(self):
        from datetime import datetime, timedelta, timezone
        store = Store(Path(self.tmp.name) / 'state.db', POLICY)
        store.register(MEMBER, JOB)
        store.decide(ADMIN, JOB['id'], True)
        store.attest_cpu_compatibility(ADMIN, 1, 'Ivy Bridge AVX dependencies reviewed')
        jobs = CpuJobs(store)
        run_id = jobs.submit(MEMBER, JOB['id'], 'request-token-0000001')
        # The fake uses a deterministic label for run 12.
        self.command.obj['Config']['Labels'][LABEL] = str(run_id)
        scheduler = CpuScheduler(jobs, self.runtime)
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        scheduler.tick(now)
        with store.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM cpu_runs').fetchone()[0], 'running')
        self.command.obj['State'] = {'Status': 'exited', 'ExitCode': 0}
        scheduler.tick(now + timedelta(seconds=1))
        with store.connect() as db:
            result = db.execute('SELECT status, exit_code FROM cpu_runs').fetchone()
            self.assertEqual(tuple(result), ('completed', 0))

    def test_cli_input_output_timeout_and_environment_are_bounded(self):
        script = Path(self.tmp.name) / 'fake.py'
        script.write_text("import os,sys\nsys.stdout.write(os.getenv('SHOULD_NOT_LEAK','missing')+':'+sys.stdin.read())\n")
        with patch.object(platform_cpu_runtime, 'DOCKER', (sys.executable, str(script))), \
             patch.object(platform_cpu_runtime, 'WORKDIR', self.tmp.name), \
             patch.dict(os.environ, {'SHOULD_NOT_LEAK': 'secret'}):
            self.assertEqual(platform_cpu_runtime.docker_command((), input_text='hello'), 'missing:hello')
            script.write_text('import sys\nsys.stdout.write("x"*300000)\n')
            with self.assertRaises(RuntimeRefused): platform_cpu_runtime.docker_command(())
            script.write_text('import time\ntime.sleep(5)\n')
            with self.assertRaises(RuntimeRefused): platform_cpu_runtime.docker_command((), timeout=0.1)

    def test_preflight_checks_host_and_start_pins_local_image(self):
        self.assertTrue(self.runtime.preflight(RUN))
        self.assertEqual(self.runtime.start(RUN), CONTAINER_ID)
        create = next((args, kwargs) for args, kwargs in self.command.calls if args[0] == 'compose')
        definition = yaml.safe_load(create[1]['input_text'])['services'][JOB['id']]
        self.assertEqual(definition['image'], IMAGE_ID)
        self.assertEqual(definition['runtime'], 'runc')
        self.assertIn('seccomp=builtin', definition['security_opt'])
        self.assertEqual(definition['labels'][LABEL], '12')
        self.assertEqual(definition['network_mode'], 'none')
        self.assertNotIn('volumes', definition)
        self.assertIn('--no-recreate', create[0])
        self.assertIn('never', create[0])
        self.assertEqual(sum(args[0] == 'start' for args, _ in self.command.calls), 1)

    def test_existing_or_unsafe_container_is_never_started(self):
        self.command.project_exists = True
        with self.assertRaises(RuntimeRefused): self.runtime.start(RUN)
        self.assertFalse(any(args[0] == 'start' for args, _ in self.command.calls))
        self.command.project_exists = False
        self.command.obj['HostConfig']['Privileged'] = True
        with self.assertRaises(RuntimeRefused): self.runtime.start(RUN)
        self.assertFalse(any(args[0] == 'start' for args, _ in self.command.calls))

    def test_missing_avx_or_insecure_docker_fails_closed(self):
        self.runtime.cpuinfo.write_text('processor: 0\nflags: fpu sse\n')
        self.assertFalse(self.runtime.preflight(RUN))
        self.runtime.cpuinfo.write_text('processor: 0\nflags: fpu avx\n')
        original = self.command
        def insecure(args, **kwargs):
            if args[0] == 'info':
                return json.dumps({'DockerRootDir': '/tmp', 'SecurityOptions': [], 'MemoryLimit': True, 'SwapLimit': True, 'CPUCfsQuota': True, 'PidsLimit': True})
            return original(args, **kwargs)
        self.runtime.command = insecure
        with self.assertRaises(RuntimeRefused): self.runtime.preflight(RUN)
        self.assertFalse(any(args[0] in ('compose', 'start') for args, _ in self.command.calls))

    def test_unconfined_security_and_host_mounts_fail_before_start(self):
        for changes in ({'SecurityOpt': ['no-new-privileges:true', 'seccomp=builtin', 'seccomp=unconfined']},
                        {'Binds': ['/var/run/docker.sock:/host.sock']}, {'DeviceCgroupRules': ['c 195:* rwm']},
                        {'PublishAllPorts': True}, {'UTSMode': 'host'}):
            self.command.obj = container()
            self.command.obj['HostConfig'].update(changes)
            with self.subTest(changes=changes), self.assertRaises(RuntimeRefused): self.runtime.start(RUN)
        self.assertFalse(any(args[0] == 'start' for args, _ in self.command.calls))

    def test_low_memory_or_disk_prevents_start(self):
        self.runtime.meminfo.write_text('MemAvailable: 1024 kB\n')
        self.assertFalse(self.runtime.preflight(RUN))
        self.runtime.meminfo.write_text('MemAvailable: 16777216 kB\n')
        with patch('platform_cpu_runtime.shutil.disk_usage', return_value=unittest.mock.Mock(free=0)):
            self.assertFalse(self.runtime.preflight(RUN))
        self.assertFalse(any(args[0] in ('compose', 'start') for args, _ in self.command.calls))

    def test_logs_and_observation_require_owned_container(self):
        run = {**RUN, 'container_id': CONTAINER_ID}
        self.command.obj['State'] = {'Status': 'exited', 'ExitCode': 4}
        self.assertEqual(self.runtime.observe(run)['exit_code'], 4)
        self.assertNotIn('\x1b', self.runtime.logs(run))
        self.command.obj['Config']['Labels'][LABEL] = 'other'
        with self.assertRaises(RuntimeRefused): self.runtime.logs(run)
        with self.assertRaises(RuntimeRefused): self.runtime.observe(run)

    def test_lost_container_requires_unique_run_and_project_labels(self):
        self.command.obj['Config']['Labels']['com.docker.compose.project'] = 'gnuvil-cpu-run-12'
        original = self.command
        def command(args, **kwargs):
            if args[0] == 'ps': return CONTAINER_ID
            return original(args, **kwargs)
        self.runtime.command = command
        run = {**RUN, 'container_id': None}
        self.assertEqual(self.runtime.find_lost_container(run), CONTAINER_ID)
        self.command.obj['Config']['Labels']['com.docker.compose.project'] = 'wrong-project'
        self.assertIsNone(self.runtime.find_lost_container(run))
        self.command.obj['Config']['Labels']['com.docker.compose.project'] = 'gnuvil-cpu-run-12'
        def ambiguous(args, **kwargs):
            if args[0] == 'ps': return CONTAINER_ID + '\n' + 'b'*64
            return original(args, **kwargs)
        self.runtime.command = ambiguous
        self.assertIsNone(self.runtime.find_lost_container(run))
        def differing(args, **kwargs):
            if args[0] == 'ps': return 'b'*64 if 'com.docker.compose.project=' in ' '.join(args) else CONTAINER_ID
            return original(args, **kwargs)
        self.runtime.command = differing
        self.assertIsNone(self.runtime.find_lost_container(run))
        self.runtime.command = lambda args, **kwargs: ''
        self.assertIsNone(self.runtime.find_lost_container(run))
        self.assertFalse(any(args[0] in ('start', 'stop', 'kill', 'rm') for args, _ in self.command.calls))

    def test_lost_container_recovery_finds_and_verifies_exit(self):
        store = Store(Path(self.tmp.name) / 'lost.db', POLICY)
        store.register(MEMBER, JOB)
        store.decide(ADMIN, JOB['id'], True)
        store.attest_cpu_compatibility(ADMIN, 1, 'Ivy Bridge AVX dependencies reviewed')
        jobs = CpuJobs(store)
        run_id = jobs.submit(MEMBER, JOB['id'], 'request-token-0000001')
        jobs.reserve_next()
        jobs.require_recovery(run_id, 'start_uncertain')
        self.command.obj['Config']['Labels'] = {LABEL: str(run_id), 'com.docker.compose.project': 'gnuvil-cpu-run-' + str(run_id)}
        self.command.obj['State'] = {'Status': 'exited', 'ExitCode': 3}
        original = self.command
        def command(args, **kwargs):
            if args[0] == 'ps': return CONTAINER_ID
            return original(args, **kwargs)
        self.runtime.command = command
        self.assertEqual(jobs.recover_exited(ADMIN, run_id, self.runtime), 3)
        with store.connect() as db:
            row = db.execute('SELECT status, container_id, exit_code FROM cpu_runs').fetchone()
            self.assertEqual(tuple(row), ('failed', CONTAINER_ID, 3))
        self.assertFalse(any(args[0] in ('start', 'stop', 'kill', 'rm') for args, _ in self.command.calls))

    def test_lock_contention_fails_without_waiting(self):
        with self.runtime.exclusive():
            with self.assertRaises(BlockingIOError):
                with self.runtime.exclusive():
                    self.fail('A second owner must not enter')


if __name__ == '__main__': unittest.main()
