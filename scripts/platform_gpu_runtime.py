"""Opt-in GPU job runtime; uses the administrator CLI's shared GPU lock.

The runtime runs only verified one-shot jobs. It never pulls, force-stops, or
removes containers. All commands are injectable for offline tests.
"""
from contextlib import closing
from copy import deepcopy
from datetime import datetime
import json
import os
import re
import shutil

import yaml

from platform_compose import preview_cpu_job
from platform_cpu_jobs import CONTAINER_ID
from platform_cpu_runtime import CpuDockerRuntime, RuntimeRefused, LABEL as CPU_LABEL
from platform_image import assess_image
from platform_state import timestamp, utcnow

GPU_LABEL = 'org.gnuvil.gpu.lease'
GPU_UUID = re.compile(r'GPU-[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}\Z')


class GpuDockerRuntime(CpuDockerRuntime):
    requires_persisted_proof = True

    def __init__(self, policy, membership, store, gpu, gpu_policy, **kwargs):
        super().__init__(policy, membership, **kwargs)
        self.store, self.gpu, self.gpu_policy = store, gpu, gpu_policy

    def exclusive(self):
        return self.gpu.gpu_lock()

    def _uuid(self):
        result = self.gpu.run(('nvidia-smi', '--query-gpu=uuid,compute_cap', '--format=csv,noheader,nounits'), timeout=3)
        lines = result.strip().splitlines()
        if len(lines) != 1:
            raise RuntimeRefused('one V100 GPU is required')
        values = [item.strip() for item in lines[0].split(',')]
        if len(values) != 2 or not GPU_UUID.fullmatch(values[0]) or values[1] != '7.0':
            raise RuntimeRefused('GPU identity or compute capability is unavailable')
        return values[0]

    def _running_gpu_containers(self):
        found = set()
        ids = self.command(('ps', '--quiet', '--no-trunc'), timeout=3).splitlines()
        if len(ids) > 256 or len(ids) != len(set(ids)) or any(not CONTAINER_ID.fullmatch(item) for item in ids):
            raise RuntimeRefused('running container inventory unavailable')
        for container_id in ids:
            obj = self._inspect(container_id)
            host, state = obj.get('HostConfig'), obj.get('State')
            if not isinstance(host, dict) or not isinstance(state, dict) or state.get('Status') != 'running':
                raise RuntimeRefused('container state unavailable')
            if host.get('Privileged') is not False or host.get('Runtime') not in {'runc', 'nvidia'}:
                found.add(container_id)
                continue
            if host.get('Runtime') == 'nvidia':
                found.add(container_id)
                continue
            if host.get('DeviceCgroupRules'):
                found.add(container_id)
                continue
            mounts = obj.get('Mounts')
            if not isinstance(mounts, list):
                raise RuntimeRefused('container mount inventory unavailable')
            for mount in mounts:
                if not isinstance(mount, dict) or not isinstance(mount.get('Type'), str):
                    raise RuntimeRefused('invalid container mount')
                if mount['Type'] == 'bind':
                    source = mount.get('Source')
                    if not isinstance(source, str) or not source.startswith('/'):
                        raise RuntimeRefused('invalid bind mount')
                    source = os.path.realpath(source)
                    if source in {'/', '/dev'} or source.startswith('/dev/nvidia'):
                        found.add(container_id)
            devices = host.get('Devices') or []
            requests = host.get('DeviceRequests') or []
            if not isinstance(devices, list) or not isinstance(requests, list):
                raise RuntimeRefused('container device inventory unavailable')
            for device in devices:
                if not isinstance(device, dict): raise RuntimeRefused('invalid device')
                paths = (device.get('PathOnHost'), device.get('PathInContainer'))
                if any(not isinstance(path, str) for path in paths): raise RuntimeRefused('invalid device')
                if any(path.startswith('/dev/nvidia') for path in paths): found.add(container_id)
            for request in requests:
                if (not isinstance(request, dict) or not isinstance(request.get('Capabilities'), list)
                        or any(not isinstance(group, list) or any(not isinstance(item, str) for item in group)
                               for group in request['Capabilities'])):
                    raise RuntimeRefused('invalid device request')
                if request.get('Driver') == 'nvidia' or any(isinstance(group, list) and 'gpu' in group for group in request['Capabilities']):
                    found.add(container_id)
        return found

    def gpu_idle(self):
        self._uuid()
        return (self.gpu.gpu_idle(self.gpu_policy['idle_memory_mib']) is True
                and not self._running_gpu_containers())

    def preflight(self, lease):
        spec, limits = lease['spec'], self.policy['gpu_jobs']
        if spec['mode'] != 'job' or not spec['gpu']:
            return False
        self._uuid()
        image = self.inspector(spec['image'])
        assessment = assess_image(spec, self.policy, image)
        if assessment['declared_volume_count']:
            return False
        # Reuse the CPU sandbox validation with the GPU flag removed; no job is run.
        preview_cpu_job({**spec, 'gpu': False}, self.policy, image)
        flags = [line.split(':', 1)[1].split() for line in self.cpuinfo.read_text().splitlines()
                 if ':' in line and line.split(':', 1)[0].strip() == 'flags']
        if not flags or any('avx' not in item for item in flags): return False
        available = 0
        for line in self.meminfo.read_text().splitlines():
            fields = line.split()
            if len(fields) == 3 and fields[0] == 'MemAvailable:' and fields[2] == 'kB':
                available = int(fields[1]) // 1024
        if available < spec['memory_mib'] + limits['min_free_memory_mib']: return False
        root = self._info()
        if shutil.disk_usage(root).free // 1048576 < limits['min_free_disk_mib']: return False
        ids = self.command(('ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=' + GPU_LABEL), timeout=3).splitlines()
        if any(not CONTAINER_ID.fullmatch(item) for item in ids): return False
        return len(ids) < limits['max_retained_containers']

    def _validate_gpu_created(self, obj, lease, image_id, gpu_uuid, project):
        cfg, host = obj.get('Config'), obj.get('HostConfig')
        if not isinstance(cfg, dict) or not isinstance(host, dict): raise RuntimeRefused('container configuration unavailable')
        labels = cfg.get('Labels') or {}
        if (not isinstance(labels, dict) or labels.get(GPU_LABEL) != str(lease['id'])
                or labels.get('com.docker.compose.project') != project):
            raise RuntimeRefused('GPU lease ownership mismatch')
        requests = host.get('DeviceRequests')
        if not isinstance(requests, list) or len(requests) != 1 or not isinstance(requests[0], dict):
            raise RuntimeRefused('GPU device request unavailable')
        device = requests[0]
        if (device.get('Driver') != 'nvidia' or device.get('Count') != 0 or device.get('DeviceIDs') != [gpu_uuid]
                or device.get('Capabilities') != [['gpu']] or device.get('Options') not in ({}, None)):
            raise RuntimeRefused('GPU device request mismatch')
        # The CPU sandbox already checks non-root, seccomp, mounts, network,
        # resource limits and image ID. Only its CPU label/device prohibition
        # is adapted here after verifying the real GPU-specific values above.
        normalized = deepcopy(obj)
        normalized['Config']['Labels'][CPU_LABEL] = str(lease['id'])
        normalized['HostConfig']['DeviceRequests'] = None
        super()._validate_created(normalized, lease, image_id)

    def start(self, lease):
        if not self.preflight(lease) or self.gpu_idle() is not True:
            raise RuntimeRefused('GPU or host resources are unavailable')
        spec, lease_id = lease['spec'], lease['id']
        uuid = self._uuid()
        image = self.inspector(spec['image'])
        assessment = assess_image(spec, self.policy, image)
        preview = preview_cpu_job({**spec, 'gpu': False}, self.policy, image)
        project = 'gnuvil-gpu-lease-' + str(lease_id)
        for label in ('com.docker.compose.project=' + project, GPU_LABEL + '=' + str(lease_id)):
            existing = self.command(('ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=' + label), timeout=3).splitlines()
            if existing: raise RuntimeRefused('lease container already exists')
        compose = yaml.safe_load(preview['compose'])
        compose.pop('x-gnuvil-preview-only', None)
        compose['name'] = project
        definition = compose['services'][spec['id']]
        definition.update(image=assessment['image_id'], runtime='runc', labels={GPU_LABEL: str(lease_id)})
        definition['security_opt'].append('seccomp=builtin')
        definition['deploy'] = {'resources': {'reservations': {'devices': [{'driver': 'nvidia', 'device_ids': [uuid], 'capabilities': ['gpu']}]}}}
        document = yaml.safe_dump(compose, sort_keys=True)
        self.command(('compose', '--project-directory', '/run/gnuvil-ai', '--project-name', project,
                      '--file', '-', '--profile', 'member-' + spec['id'], 'create', '--no-build', '--pull', 'never',
                      '--no-recreate', spec['id']), input_text=document, timeout=15)
        ids = self.command(('ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=' + GPU_LABEL + '=' + str(lease_id),
                            '--filter', 'label=com.docker.compose.project=' + project), timeout=3).splitlines()
        if len(ids) != 1 or not CONTAINER_ID.fullmatch(ids[0]): raise RuntimeRefused('lease container is not unique')
        self._validate_gpu_created(self._inspect(ids[0]), lease, assessment['image_id'], uuid, project)
        if self._uuid() != uuid: raise RuntimeRefused('GPU identity changed')
        if self.command(('start', '--', ids[0]), timeout=5).strip() != ids[0]:
            raise RuntimeRefused('container start is uncertain')
        obj = self._inspect(ids[0])
        state = obj.get('State') or {}
        started = state.get('StartedAt')
        if state.get('Status') not in {'running', 'exited'} or not isinstance(started, str):
            raise RuntimeRefused('container start state unavailable')
        parsed = datetime.fromisoformat(started.replace('Z', '+00:00'))
        if parsed.tzinfo is None or parsed.utcoffset() is None or parsed.year < 2020:
            raise RuntimeRefused('container start time unavailable')
        return {'container_id': ids[0], 'started_at': started, 'image_id': assessment['image_id'], 'gpu_uuid': uuid}

    def _owned(self, service_id, lease_id):
        with closing(self.store.connect()) as db:
            row = db.execute('''SELECT w.*, l.service_id FROM gpu_lease_workloads w JOIN leases l ON l.id=w.lease_id
                                WHERE w.lease_id=?''', (lease_id,)).fetchone()
        if not row or row['service_id'] != service_id or self._uuid() != row['gpu_uuid']:
            raise RuntimeRefused('lease identity unavailable')
        obj = self._inspect(row['container_id'])
        cfg, state = obj.get('Config') or {}, obj.get('State') or {}
        labels = cfg.get('Labels') or {}
        if (not isinstance(labels, dict) or labels.get(GPU_LABEL) != str(lease_id)
                or labels.get('com.docker.compose.project') != 'gnuvil-gpu-lease-' + str(lease_id)
                or obj.get('Image') != row['image_id'] or state.get('StartedAt') != row['started_at']
                or state.get('Status') not in {'running', 'exited'}):
            raise RuntimeRefused('lease workload changed')
        return obj

    def lease_workload_matches(self, service_id, lease_id):
        obj = self._owned(service_id, lease_id)
        return self._running_gpu_containers() <= {obj['Id']}

    def work_result(self, service_id, lease_id):
        state = self._owned(service_id, lease_id)['State']
        if state['Status'] == 'running':
            result, code = 'running', None
        else:
            code = state.get('ExitCode')
            if type(code) is not int or not 0 <= code <= 255: raise RuntimeRefused('exit code unavailable')
            result = 'completed' if code == 0 else 'failed'
        with self.store.transaction() as db:
            changed = db.execute('UPDATE gpu_lease_workloads SET work_status=?, checked_at=?, exit_code=? WHERE lease_id=?',
                                 (result, timestamp(utcnow()), code, lease_id))
            if changed.rowcount != 1: raise RuntimeRefused('lease workload record unavailable')
        return result

    def readiness(self, service_id, lease_id):
        result = self.work_result(service_id, lease_id)
        return 'ready' if result == 'running' else result

    def drain(self, service_id, lease_id):
        if self.work_result(service_id, lease_id) == 'running': return 'busy'
        return 'idle' if self.gpu_idle() is True else 'busy'

    def stop(self, service_id, lease_id):
        return self.work_result(service_id, lease_id) in {'completed', 'failed'}

    def logs(self, service_id, lease_id):
        obj = self._owned(service_id, lease_id)
        text = self.command(('logs', '--tail', '200', '--', obj['Id']), timeout=3, max_output=65536, combine_stderr=True)
        return ''.join(c for c in text if c in '\n\t' or ord(c) >= 32 and ord(c) != 127)

    def recovery_observation(self, lease):
        """Find the same exited workload, including a lost start acknowledgement."""
        lease_id = lease['id']
        if lease.get('container_id'):
            obj = self._owned(lease['service_id'], lease_id)
            gpu_uuid = self._uuid()
        else:
            project = 'gnuvil-gpu-lease-' + str(lease_id)
            def find(label):
                return self.command(('ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=' + label), timeout=3).splitlines()
            by_lease = find(GPU_LABEL + '=' + str(lease_id))
            by_project = find('com.docker.compose.project=' + project)
            if len(by_lease) != 1 or by_lease != by_project or not CONTAINER_ID.fullmatch(by_lease[0]):
                raise RuntimeRefused('lease workload cannot be uniquely identified')
            obj = self._inspect(by_lease[0])
            labels = (obj.get('Config') or {}).get('Labels') or {}
            if not isinstance(labels, dict) or labels.get(GPU_LABEL) != str(lease_id) or labels.get('com.docker.compose.project') != project:
                raise RuntimeRefused('lease ownership mismatch')
            gpu_uuid = self._uuid()
            devices = (obj.get('HostConfig') or {}).get('DeviceRequests')
            if (not isinstance(devices, list) or len(devices) != 1 or not isinstance(devices[0], dict)
                    or devices[0].get('Driver') != 'nvidia' or devices[0].get('Count') != 0
                    or devices[0].get('DeviceIDs') != [gpu_uuid] or devices[0].get('Capabilities') != [['gpu']]):
                raise RuntimeRefused('lease GPU identity mismatch')
            assessment = assess_image(lease['spec'], self.policy, self.inspector(lease['spec']['image']))
            if obj.get('Image') != assessment['image_id']:
                raise RuntimeRefused('lease image identity mismatch')
        state = obj.get('State') or {}
        code, started = state.get('ExitCode'), state.get('StartedAt')
        if state.get('Status') != 'exited' or type(code) is not int or not 0 <= code <= 255 or not isinstance(started, str):
            raise RuntimeRefused('lease workload has not been verified as exited')
        parsed = datetime.fromisoformat(started.replace('Z', '+00:00'))
        if parsed.tzinfo is None or parsed.utcoffset() is None or parsed.year < 2020:
            raise RuntimeRefused('lease start identity unavailable')
        return {'container_id': obj['Id'], 'started_at': started, 'image_id': obj['Image'], 'gpu_uuid': gpu_uuid, 'exit_code': code}
