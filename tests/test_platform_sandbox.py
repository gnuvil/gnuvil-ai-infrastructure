"""Shared sandbox checks for GPU workloads; no real Docker daemon or containers."""
import json
import os
import sys
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch
import unittest

from test_platform_state import POLICY, SPEC
import platform_sandbox
from platform_sandbox import (RuntimeRefused, SandboxRuntime, LEGACY_JOB_LABEL, LEGACY_WEB_LABEL,
                              legacy_cpu_stopped)
from platform_state import validate_spec

JOB = validate_spec({**SPEC, 'mode': 'job', 'port': None, 'environment': {}}, POLICY)
IMAGE_ID = 'sha256:' + 'f' * 64
CONTAINER_ID = 'a' * 64
LABEL = 'org.gnuvil.test.lease'
LEASE = {'id': 12, 'spec': JOB}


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


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = SandboxRuntime(POLICY, Mock(), command=Mock())

    def validate(self, obj):
        self.runtime._validate_created(obj, LEASE, IMAGE_ID, LABEL)

    def test_expected_container_profile_is_accepted(self):
        self.validate(container())

    def test_unconfined_security_and_host_access_are_refused(self):
        for changes in ({'SecurityOpt': ['no-new-privileges:true', 'seccomp=builtin', 'seccomp=unconfined']},
                        {'Binds': ['/var/run/docker.sock:/host.sock']}, {'DeviceCgroupRules': ['c 195:* rwm']},
                        {'DeviceRequests': [{'Driver': 'nvidia'}]}, {'PublishAllPorts': True}, {'UTSMode': 'host'},
                        {'Privileged': True}, {'NetworkMode': 'bridge'}, {'ReadonlyRootfs': False},
                        {'CapAdd': ['SYS_ADMIN']}, {'Memory': 0}, {'RestartPolicy': {'Name': 'always'}}):
            obj = container()
            obj['HostConfig'].update(changes)
            with self.subTest(changes=changes), self.assertRaises(RuntimeRefused):
                self.validate(obj)

    def test_wrong_owner_user_image_or_mounts_are_refused(self):
        for change in (lambda obj: obj['Config']['Labels'].update({LABEL: '13'}),
                       lambda obj: obj['Config'].update(User='0:0'),
                       lambda obj: obj.update(Image='sha256:' + 'e' * 64),
                       lambda obj: obj['State'].update(Status='running'),
                       lambda obj: obj.update(Mounts=[{'Type': 'bind', 'Source': '/', 'Destination': '/tmp'}])):
            obj = container()
            change(obj)
            with self.subTest(obj=obj), self.assertRaises(RuntimeRefused):
                self.validate(obj)

    def test_docker_without_isolation_features_is_refused(self):
        self.runtime.command = Mock(return_value=json.dumps({
            'DockerRootDir': '/tmp', 'SecurityOptions': [], 'MemoryLimit': True, 'SwapLimit': True,
            'CPUCfsQuota': True, 'PidsLimit': True}))
        with self.assertRaises(RuntimeRefused):
            self.runtime._info()

    def test_docker_29_isolation_names_and_missing_features(self):
        base = {'DockerRootDir': '/tmp', 'SecurityOptions': ['name=seccomp,profile=builtin'],
                'MemoryLimit': True, 'SwapLimit': True, 'CpuCfsQuota': True, 'PidsLimit': True}
        self.runtime.command = Mock(side_effect=lambda *args, **kwargs: json.dumps(base))
        self.assertEqual(self.runtime._info(), '/tmp')
        for field in ('MemoryLimit', 'SwapLimit', 'CpuCfsQuota', 'PidsLimit'):
            with self.subTest(field=field):
                base[field] = False
                with self.assertRaises(RuntimeRefused): self.runtime._info()
                base[field] = True
        base['SecurityOptions'] = ['name=seccomp,profile=unconfined']
        with self.assertRaises(RuntimeRefused): self.runtime._info()
        base['SecurityOptions'] = ['name=seccomp,profile=default']
        base['CPUCfsQuota'] = False
        with self.assertRaises(RuntimeRefused): self.runtime._info()

    def test_inspect_requires_the_same_full_container_id(self):
        self.runtime.command = Mock(return_value=json.dumps({'Id': 'b' * 64}))
        for value in ('a' * 12, CONTAINER_ID):
            with self.subTest(value=value), self.assertRaises(RuntimeRefused):
                self.runtime._inspect(value)

    def test_cli_input_output_timeout_and_environment_are_bounded(self):
        script = Path(self.tmp.name) / 'fake.py'
        script.write_text("import os,sys\nsys.stdout.write(os.getenv('SHOULD_NOT_LEAK','missing')+':'+sys.stdin.read())\n")
        with patch.object(platform_sandbox, 'DOCKER', (sys.executable, str(script))), \
             patch.object(platform_sandbox, 'WORKDIR', self.tmp.name), \
             patch.dict(os.environ, {'SHOULD_NOT_LEAK': 'secret'}):
            self.assertEqual(platform_sandbox.docker_command((), input_text='hello'), 'missing:hello')
            script.write_text('import sys\nsys.stdout.write("x"*300000)\n')
            with self.assertRaises(RuntimeRefused): platform_sandbox.docker_command(())
            script.write_text('import time\ntime.sleep(5)\n')
            with self.assertRaises(RuntimeRefused): platform_sandbox.docker_command((), timeout=0.1)

    def test_leftover_cpu_containers_are_looked_up_by_their_old_labels(self):
        command = Mock(return_value='')
        self.assertTrue(legacy_cpu_stopped('member-app', [3, 4], command=command))
        queried = [call.args[0] for call in command.call_args_list]
        self.assertEqual([args[-1] for args in queried],
                         [f'label={LEGACY_WEB_LABEL}=member-app', f'label={LEGACY_JOB_LABEL}=3',
                          f'label={LEGACY_JOB_LABEL}=4'])
        for args in queried:
            self.assertNotIn('--all', args)  # Only running containers matter.
        command.return_value = CONTAINER_ID + '\n'
        self.assertFalse(legacy_cpu_stopped('member-app', [], command=command))
        command.side_effect = RuntimeRefused('engine unavailable')
        with self.assertRaises(RuntimeRefused):
            legacy_cpu_stopped('member-app', [], command=command)


if __name__ == '__main__': unittest.main()
