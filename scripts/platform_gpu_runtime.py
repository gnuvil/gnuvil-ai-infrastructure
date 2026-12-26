"""Opt-in GPU job runtime; uses the administrator CLI's shared GPU lock.

The runtime runs verified jobs and explicitly configured web services. It never pulls, force-stops, or
removes containers. All commands are injectable for offline tests.
"""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import ipaddress
import json
import os
import re
import shutil

import yaml

from member_gpu_lifecycle import LIFECYCLE_PORT

from platform_compose import sandbox_compose
from platform_image import assess_image
from platform_member_storage import MemberStorage
from platform_sandbox import CHECK_TIMEOUT, CONTAINER_ID, RuntimeRefused, SandboxRuntime, WorkloadChanged, private_network
from platform_lease_access import can_access
from platform_state import role, timestamp, utcnow, validate_spec
from service_runtime import hold_drain_services, probe

GPU_LABEL = 'org.gnuvil.gpu.lease'
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
GPU_UUID = re.compile(r'GPU-[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}\Z')


class GpuDockerRuntime(SandboxRuntime):
    requires_persisted_proof = True

    def __init__(self, policy, membership, store, gpu, gpu_policy, *, web_services=(), storage=None, **kwargs):
        super().__init__(policy, membership, **kwargs)
        self.store, self.gpu, self.gpu_policy = store, gpu, gpu_policy
        self.web_services = frozenset(web_services)
        self.storage = storage
        self._activity_samples = {}

    @staticmethod
    def _sample_from_probes(probes):
        busy = any(item["busy"] for _, item in probes)
        counts, idles = {}, {}
        for key, item in probes:
            act = item.get("activity")
            if isinstance(act, dict):
                count = act.get("work_count")
                if type(count) is int and 0 <= count <= 2**53:
                    counts[key] = count
                    idle = act.get("work_idle_seconds")
                    if type(idle) is int and 0 <= idle <= 2**31:
                        idles[key] = idle
        return {"kind": "service", "busy": busy, "work_counts": counts, "work_idle_seconds": idles}

    def exclusive(self):
        return self.gpu.gpu_lock()

    def _uuid(self):
        result = self.gpu.run(('nvidia-smi', '--query-gpu=uuid,compute_cap', '--format=csv,noheader,nounits'), timeout=CHECK_TIMEOUT)
        lines = result.strip().splitlines()
        if len(lines) != 1:
            raise RuntimeRefused('one V100 GPU is required')
        values = [item.strip() for item in lines[0].split(',')]
        if len(values) != 2 or not GPU_UUID.fullmatch(values[0]) or values[1] != '7.0':
            raise RuntimeRefused('GPU identity or compute capability is unavailable')
        return values[0]

    def _running_gpu_containers(self):
        found = set()
        ids = self.command(('ps', '--quiet', '--no-trunc'), timeout=CHECK_TIMEOUT).splitlines()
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

    def _sandbox(self, spec, image):
        if spec["mode"] == "service" and (spec["id"] not in self.web_services or spec["port"] == LIFECYCLE_PORT):
            raise RuntimeRefused("GPU web service has no approved lifecycle adapter")
        return sandbox_compose(spec, self.policy, image)

    def _storage_source(self, spec):
        return self.storage.source(spec["id"]) if self.storage else None

    def preflight(self, lease):
        spec, limits = lease['spec'], self.policy['gpu_jobs']
        if not spec['gpu'] or (spec['mode'] != 'job' and spec['id'] not in self.web_services):
            return False
        self._uuid()
        image = self.inspector(spec['image'])
        assessment = assess_image(spec, self.policy, image)
        if assessment['declared_volume_count']:
            return False
        self._sandbox(spec, image)  # Refuses unsupported specs before anything is created.
        self._storage_source(spec)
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
        ids = self.command(('ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=' + GPU_LABEL), timeout=CHECK_TIMEOUT).splitlines()
        if any(not CONTAINER_ID.fullmatch(item) for item in ids): return False
        return len(ids) < limits['max_retained_containers']

    def _validate_gpu_created(self, obj, lease, image_id, gpu_uuid, project, source=None):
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
        # The shared sandbox check covers non-root, seccomp, mounts, network,
        # resource limits and image ID. The one expected GPU request was
        # verified above and is removed before applying its device prohibition.
        normalized = deepcopy(obj)
        normalized['HostConfig']['DeviceRequests'] = None
        if lease['spec']['mode'] == 'service':
            private_network(self.command, obj, project)
            normalized['HostConfig']['NetworkMode'] = 'none'
        MemberStorage.isolate_for_validation(normalized, source)
        super()._validate_created(normalized, lease, image_id, GPU_LABEL)

    def start(self, lease):
        if not self.preflight(lease) or self.gpu_idle() is not True:
            raise RuntimeRefused('GPU or host resources are unavailable')
        spec, lease_id = lease['spec'], lease['id']
        uuid = self._uuid()
        image = self.inspector(spec['image'])
        assessment = assess_image(spec, self.policy, image)
        compose = self._sandbox(spec, image)
        project = 'gnuvil-gpu-lease-' + str(lease_id)
        for label in ('com.docker.compose.project=' + project, GPU_LABEL + '=' + str(lease_id)):
            existing = self.command(('ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=' + label), timeout=3).splitlines()
            if existing: raise RuntimeRefused('lease container already exists')
        compose['name'] = project
        definition = compose['services'][spec['id']]
        definition.update(image=assessment['image_id'], runtime='runc', labels={GPU_LABEL: str(lease_id)})
        source = self._storage_source(spec)
        if source:
            definition['volumes'] = [MemberStorage.compose_bind(source)]
        definition['security_opt'].append('seccomp=builtin')
        definition['deploy'] = {'resources': {'reservations': {'devices': [{'driver': 'nvidia', 'device_ids': [uuid], 'capabilities': ['gpu']}]}}}
        document = yaml.safe_dump(compose, sort_keys=True)
        self.command(('compose', '--project-directory', '/run/gnuvil-ai', '--project-name', project,
                      '--file', '-', '--profile', 'member-' + spec['id'], 'create', '--no-build', '--pull', 'never',
                      '--no-recreate', spec['id']), input_text=document, timeout=15)
        ids = self.command(('ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=' + GPU_LABEL + '=' + str(lease_id),
                            '--filter', 'label=com.docker.compose.project=' + project), timeout=3).splitlines()
        if len(ids) != 1 or not CONTAINER_ID.fullmatch(ids[0]): raise RuntimeRefused('lease container is not unique')
        self._validate_gpu_created(self._inspect(ids[0]), lease, assessment['image_id'], uuid, project, source)
        if source != self._storage_source(spec):
            raise RuntimeRefused('service storage changed before start')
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
            raise WorkloadChanged('lease workload changed')
        return obj

    def lease_workload_matches(self, service_id, lease_id):
        obj = self._owned(service_id, lease_id)
        return self._running_gpu_containers() <= {obj['Id']}

    def _web_binding(self, service_id, lease_id):
        with closing(self.store.connect()) as db:
            row = db.execute("""SELECT b.spec FROM gpu_lease_bindings b JOIN leases l ON l.id=b.lease_id
                                WHERE l.id=? AND l.service_id=?""", (lease_id, service_id)).fetchone()
        if row is None:
            return None
        spec = validate_spec(json.loads(row["spec"]), self.policy)
        return spec if spec["mode"] == "service" else None

    def _web_address(self, obj, lease_id):
        network, net = private_network(self.command, obj, "gnuvil-gpu-lease-" + str(lease_id))
        address = ipaddress.IPv4Address(obj["NetworkSettings"]["Networks"][network]["IPAddress"])
        for entry in net["IPAM"]["Config"]:
            subnet = ipaddress.ip_network(entry["Subnet"])
            if (subnet.version == 4 and address.is_private and not address.is_loopback and address in subnet
                    and str(address) != entry.get("Gateway") and address not in (subnet.network_address, subnet.broadcast_address)):
                return address
        raise RuntimeRefused("anonymous or unverifiable GPU web address")

    def _lifecycle(self, obj, lease_id):
        return {"probe_url": f"http://{self._web_address(obj, lease_id)}:{LIFECYCLE_PORT}"}

    def web_route(self, principal, service_id):
        if service_id not in self.web_services:
            raise PermissionError("GPU 웹 서비스가 활성화되지 않았습니다.")
        def active():
            with closing(self.store.connect()) as db:
                return db.execute("""SELECT l.id, l.owner_uid, l.visibility, l.shared_uids
                    FROM leases l JOIN gpu_lease_bindings b ON b.lease_id=l.id
                    JOIN services s ON s.id=l.service_id AND s.spec=b.spec
                    WHERE l.service_id=? AND l.status IN ('ready','recovery_required') AND l.expires_at>?
                    AND s.status='approved' AND s.deleted_at IS NULL""",
                    (service_id, timestamp(utcnow()))).fetchone()
        row = active()
        if not row or not can_access(row, principal, self.policy):
            raise PermissionError("현재 GPU 사용권이 필요합니다.")
        spec = self._web_binding(service_id, row["id"])
        if not spec or spec["port"] == LIFECYCLE_PORT:
            raise PermissionError("GPU 웹 서비스의 포트를 확인할 수 없습니다.")
        obj = self._owned(service_id, row["id"])
        if obj["State"]["Status"] != "running":
            raise PermissionError("GPU 웹 서비스가 실행 중이 아닙니다.")
        address = self._web_address(obj, row["id"])
        current = active()
        if not current or current["id"] != row["id"] or not can_access(current, principal, self.policy):
            raise PermissionError("현재 GPU 사용권이 변경되었습니다.")
        return f"{address}:{spec['port']}"

    def takedown(self, service_id, lease_id, *, force):
        """Administrator takedown of a member workload, found by its lease label."""
        self.gpu.takedown_workload(self.gpu_policy, lease_id=lease_id, force=force)

    def work_result(self, service_id, lease_id):
        obj = self._owned(service_id, lease_id)
        state = obj['State']
        if state['Status'] == 'running':
            result, code = 'running', None
            if self._web_binding(service_id, lease_id):
                telemetry = probe(self._lifecycle(obj, lease_id))
                if not telemetry['ready']:
                    raise RuntimeRefused('GPU web activity is unavailable')
                self._activity_samples[lease_id] = self._sample_from_probes([("web", telemetry)])
            else:
                self._activity_samples[lease_id] = {"kind": "job", "busy": True,
                                                    "work_counts": {}, "work_idle_seconds": {}}
        else:
            self._activity_samples.pop(lease_id, None)
            code = state.get('ExitCode')
            if type(code) is not int or not 0 <= code <= 255: raise RuntimeRefused('exit code unavailable')
            graceful_web_stop = False
            if code in {130, 143} and self._web_binding(service_id, lease_id):
                with closing(self.store.connect()) as db:
                    graceful_web_stop = db.execute("SELECT 1 FROM leases WHERE id=? AND status='stopping'", (lease_id,)).fetchone() is not None
            result = 'completed' if code == 0 or graceful_web_stop else 'failed'
        with self.store.transaction() as db:
            changed = db.execute('UPDATE gpu_lease_workloads SET work_status=?, checked_at=?, exit_code=? WHERE lease_id=?',
                                 (result, timestamp(utcnow()), code, lease_id))
            if changed.rowcount != 1: raise RuntimeRefused('lease workload record unavailable')
        return result

    def readiness(self, service_id, lease_id):
        if self._web_binding(service_id, lease_id):
            obj = self._owned(service_id, lease_id)
            if obj['State']['Status'] == 'running':
                try:
                    return 'ready' if self.work_result(service_id, lease_id) == 'running' else 'starting'
                except (OSError, RuntimeError, ValueError, RuntimeRefused):
                    started = datetime.fromisoformat(obj['State']['StartedAt'].replace('Z', '+00:00'))
                    if (utcnow() - started).total_seconds() < self.gpu_policy.get('ready_timeout_seconds', 120):
                        return 'starting'
                    raise
        result = self.work_result(service_id, lease_id)
        return 'ready' if result == 'running' else result

    def observe_activity(self, service_id, lease_id):
        sample = self._activity_samples.pop(lease_id, None)
        if sample is not None:
            return sample
        obj = self._owned(service_id, lease_id)
        if obj["State"]["Status"] != "running":
            return None
        if self._web_binding(service_id, lease_id):
            telemetry = probe(self._lifecycle(obj, lease_id))
            if not telemetry["ready"]:
                raise RuntimeRefused("GPU web activity is unavailable")
            return self._sample_from_probes([("web", telemetry)])
        return {"kind": "job", "busy": True, "work_counts": {}, "work_idle_seconds": {}}

    def begin_idle_return(self, service_id, lease_id):
        from urllib.error import HTTPError

        if self.lease_workload_matches(service_id, lease_id) is not True:
            raise WorkloadChanged("lease workload changed")
        if not self._web_binding(service_id, lease_id):
            return "exempt", None
        obj = self._owned(service_id, lease_id)
        if obj["State"]["Status"] != "running":
            raise RuntimeRefused("GPU web workload is not running")
        target = self._lifecycle(obj, lease_id)
        current = probe(target)
        if not current["ready"]:
            raise RuntimeRefused("GPU web activity is unavailable")
        sample = self._sample_from_probes([("web", current)])
        if current["busy"]:
            return "busy", sample
        try:
            drained = probe(target, "drain")
        except HTTPError as exc:
            if exc.code != 400:
                raise
            # Older member images only implement POST /drain {"hold": true}.
            if not hold_drain_services([target]):
                return "busy", sample
            return "drained", sample
        if not drained["ready"]:
            try:
                probe(target, "resume")
            except Exception:
                pass
            raise RuntimeRefused("GPU web drain state is unavailable")
        drain_sample = self._sample_from_probes([("web", drained)])
        if drained["busy"] or not drained["drained"]:
            try:
                probe(target, "resume")
            except Exception:
                pass
            return "busy", drain_sample
        return "drained", drain_sample

    def cancel_idle_return(self, service_id, lease_id):
        if not self._web_binding(service_id, lease_id):
            return
        obj = self._owned(service_id, lease_id)
        if obj["State"]["Status"] == "running":
            try:
                probe(self._lifecycle(obj, lease_id), "resume")
            except Exception:
                pass

    def drain(self, service_id, lease_id):
        if self._web_binding(service_id, lease_id):
            obj = self._owned(service_id, lease_id)
            if obj['State']['Status'] == 'running':
                return 'idle' if hold_drain_services([self._lifecycle(obj, lease_id)]) else 'busy'
        if self.work_result(service_id, lease_id) == 'running': return 'busy'
        return 'idle' if self.gpu_idle() is True else 'busy'

    def stop(self, service_id, lease_id):
        if self._web_binding(service_id, lease_id):
            obj = self._owned(service_id, lease_id)
            if obj['State']['Status'] == 'running':
                if not hold_drain_services([self._lifecycle(obj, lease_id)]):
                    return False
                self._owned(service_id, lease_id)
                self.command(('kill', '--signal=TERM', '--', obj['Id']), timeout=5)
                self.gpu.wait_until(self.gpu_idle, self.gpu_policy['stop_timeout_seconds'], 'GPU web shutdown not verified')
        return self.work_result(service_id, lease_id) in {'completed', 'failed'}

    def logs(self, service_id, lease_id):
        obj = self._owned(service_id, lease_id)
        text = self.command(('logs', '--tail', '200', '--', obj['Id']), timeout=3, max_output=65536, combine_stderr=True)
        return ''.join(c for c in text if c in '\n\t' or ord(c) >= 32 and ord(c) != 127)

    def _log_lines(self, container_id, after):
        """docker logs --timestamps rows as {ts: microseconds since epoch, text}.

        `after` resumes with --since, which Docker accepts as seconds[.nanoseconds].
        The fractional part is truncated to microseconds so the cursor never runs
        ahead of the source; --since re-includes the boundary row and the portal
        skips the rows a viewer already has.
        """
        args = ('logs', '--tail', '200', '--timestamps', '--', container_id)
        if after is not None:
            seconds, microseconds = divmod(after, 1000000)
            args = ('logs', '--since', f'{seconds}.{microseconds * 1000:09d}', '--timestamps', '--', container_id)
        text = self.command(args, timeout=3, max_output=65536, combine_stderr=True)
        lines = []
        for row in text.split('\n'):
            if not row:
                continue
            stamp, _, body = row.partition(' ')
            base, _, fraction = stamp.partition('.')
            try:
                moment = datetime.fromisoformat(base.replace('Z', '+00:00'))
            except ValueError:
                continue
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            delta = moment - EPOCH
            lines.append({'ts': delta.days * 86400000000 + delta.seconds * 1000000 + moment.microsecond
                          + (int((fraction + '000000')[:6]) if fraction else 0),
                          'text': ''.join(c for c in body if c == '\t' or ord(c) >= 32 and ord(c) != 127)})
        return lines

    def tail(self, service_id, lease_id, after):
        obj = self._owned(service_id, lease_id)
        state = obj.get('State') or {}
        return {'lines': self._log_lines(obj['Id'], after), 'running': state.get('Status') == 'running',
                'exit_code': state.get('ExitCode')}

    def cleanup_plan(self, service_id, lease_id):
        obj = self._owned(service_id, lease_id)
        if obj["State"]["Status"] != "exited":
            raise RuntimeRefused("container exit has not been verified")
        network_id = None
        if self._web_binding(service_id, lease_id):
            _, network = private_network(self.command, obj, "gnuvil-gpu-lease-" + str(lease_id))
            network_id = network["Id"]
            if not CONTAINER_ID.fullmatch(network_id):
                raise RuntimeRefused("invalid lease network identity")
        return obj["Id"], network_id

    def cleanup_exited(self, service_id, lease_id, container_id, network_id):
        project = "gnuvil-gpu-lease-" + str(lease_id)
        ids = set()
        for key in (GPU_LABEL + "=" + str(lease_id), "com.docker.compose.project=" + project):
            ids.update(self.command(("ps", "--all", "--quiet", "--no-trunc", "--filter", "label=" + key),
                                    timeout=2).splitlines())
        if ids:
            if ids != {container_id} or self.cleanup_plan(service_id, lease_id) != (container_id, network_id):
                raise RuntimeRefused("lease resources changed before cleanup")
            if self.command(("container", "rm", "--", container_id), timeout=3).strip() != container_id:
                raise RuntimeRefused("container removal not confirmed")
        if network_id:
            name = project + "_isolated"
            names = self.command(("network", "ls", "--no-trunc", "--quiet", "--filter", "name=^" + name + "$"),
                                 timeout=2).splitlines()
            if names:
                if names != [network_id]:
                    raise RuntimeRefused("lease network was replaced")
                net = json.loads(self.command(("network", "inspect", "--format={{json .}}", "--", network_id), timeout=2))
                if (net.get("Id") != network_id or net.get("Name") != name or net.get("Internal") is not True
                        or (net.get("Labels") or {}).get("com.docker.compose.project") != project
                        or net.get("Containers") not in ({}, None)):
                    raise RuntimeRefused("lease network has attached workloads or changed")
                if self.command(("network", "rm", "--", network_id), timeout=3).strip() not in {name, network_id}:
                    raise RuntimeRefused("network removal not confirmed")

    def verify_absent_lease(self, lease_id, recorded_id):
        """Positively query Docker for the lease, even when no start proof exists."""
        if type(lease_id) is not int or lease_id < 1:
            raise RuntimeRefused("invalid lease ID")
        filters = [f"label={GPU_LABEL}={lease_id}", f"label=com.docker.compose.project=gnuvil-gpu-lease-{lease_id}"]
        if recorded_id is not None:
            if not isinstance(recorded_id, str) or not CONTAINER_ID.fullmatch(recorded_id):
                raise RuntimeRefused("invalid recorded container ID")
            filters.append("id=" + recorded_id)
        for selector in filters:
            ids = self.command(("ps", "--all", "--quiet", "--no-trunc", "--filter", selector), timeout=2)
            if ids.strip():
                return False
        return self.gpu_idle() is True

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
