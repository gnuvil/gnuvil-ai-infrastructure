"""Lease adapter for trusted Compose services and their companion containers."""
from contextlib import closing
from datetime import datetime, timedelta
import json
import ipaddress
import os
from pathlib import Path
import stat
import tempfile
import time

from platform_lease_access import can_access
from platform_sandbox import RuntimeRefused, StartDeferred, WorkloadChanged
from platform_gpu_runtime import GpuDockerRuntime
from platform_state import ApiKeyForbidden, LLM_API_SERVICES, Principal, role, timestamp, utcnow
from service_config import strata_memory_block, START_BLOCKS, MUSE, STRATA, POLYSTRATA, service_spec
from service_runtime import (ControlRefused, TakedownRefused, drain_services, hold_drain_services,
                             http_ready, lifecycle_probes, probe)

NAMES = {"muse": MUSE["card"]["name"], "polystrata": POLYSTRATA["card"]["name"], "strata": STRATA["card"]["name"], "comfyui": "ComfyUI · Image AI Studio", "llamacpp": "llama.cpp", "bitda": "빚다 (2D → 3D)",
         "gpu-smoke": "GPU 진단 (gpu-smoke)", "gpu-heater": "동아리방 난방 (GPU 부하)"}
# A web page fires many requests at once. Re-inspecting the containers for each one
# exceeded the portal's 4 s budget while a model loaded, so a confirmed container
# match is reused briefly; lease scope, owner, state and expiry are read every time.
PROOF_REUSE_SECONDS = 10


class BuiltinRuntime(GpuDockerRuntime):
    def __init__(self, policy, membership, store, gpu, gpu_policy, *, project, compose, **kwargs):
        super().__init__(policy, membership, store, gpu, gpu_policy, **kwargs)
        self.project, self.compose = project, compose
        self.builtins = {key: name for key, name in NAMES.items() if key in gpu_policy["services"] and key not in START_BLOCKS}
        self._verified = {}

    def _q4lp_path(self):
        # Legacy Strata mounts a different /data directory and ignores this switch.
        directory = Path(os.environ.get("GNUVIL_DATA_ROOT", "/srv/ai-data")) / "state/strata-q4lp"
        service = self.compose.get("services", {}).get("strata", {})
        for mount in service.get("volumes", []):
            if (mount.get("type") == "bind" and mount.get("target") == "/data"
                    and mount.get("source") == str(directory)):
                return directory / "q4lp-state"
        return None

    def q4lp_enabled(self):
        path = self._q4lp_path()
        if path is None:
            return None
        try:
            if stat.S_ISREG(path.lstat().st_mode):
                return path.read_text(encoding="ascii").strip() in {"on", "auto"}
        except (OSError, UnicodeError):
            pass
        raise RuntimeRefused("Strata Q4LP 상태를 읽을 수 없습니다.")

    def _write_q4lp(self, enabled):
        path = self._q4lp_path()
        if path is None:
            raise RuntimeRefused("Strata Q4LP가 구성되지 않았습니다.")
        # Strata reopens this file on every request. Publish one complete value.
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                try:
                    tmp.write(b"on\n" if enabled else b"off\n")
                    tmp.flush()
                    if os.geteuid() == 0:
                        os.fchown(tmp.fileno(), 65534, 65534)
                    os.replace(tmp.name, path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        except OSError as error:
            raise RuntimeRefused("Strata Q4LP 설정을 저장할 수 없습니다.") from error

    def set_q4lp(self, principal, lease_id, enabled):
        admin = role(principal, self.policy) == "admin"
        if type(lease_id) is not int or not 0 < lease_id < 2**63 or type(enabled) is not bool:
            raise ValueError("사용권과 한국어 출력 보호 설정을 확인하세요.")
        # Serialize with release and the next lease's start, including the file write.
        with self.store.transaction() as db:
            row = db.execute("""SELECT l.owner_uid FROM leases l
                JOIN builtin_gpu_leases b ON b.lease_id=l.id
                WHERE l.id=? AND l.service_id='builtin:strata' AND b.service='strata'
                AND l.status='ready' AND l.expires_at>? AND b.workload IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM gpu_lease_events WHERE lease_id=l.id AND event='release_requested')
                AND NOT EXISTS (SELECT 1 FROM gpu_admin_takedowns WHERE lease_id=l.id AND finished_at IS NULL)""",
                (lease_id, timestamp(utcnow()))).fetchone()
            if not row or (not admin and row["owner_uid"] != principal.uid):
                raise PermissionError("현재 Strata 사용권 소유자 또는 관리자만 변경할 수 있습니다.")
            self._write_q4lp(enabled)

    def authorize_access(self, principal, target):
        """Authorize each new proxy request against the running lease."""
        if target in START_BLOCKS or target not in ("comfyui", "studio", "llamacpp", "bitda", "strata", "polystrata", "muse"):
            raise PermissionError("내장 GPU 서비스를 확인할 수 없습니다.")
        group = "comfyui" if target == "studio" else target
        # A lease the scheduler could not re-check stays usable within its access scope while
        # the exact workload it started is still the one running (checked below).
        with closing(self.store.connect()) as db:
            binding = db.execute("""SELECT b.*, l.owner_uid, l.visibility, l.shared_uids
                FROM builtin_gpu_leases b JOIN leases l ON l.id=b.lease_id
                WHERE b.service=? AND l.status IN ('ready','recovery_required') AND l.expires_at>?
                AND b.workload IS NOT NULL AND NOT EXISTS (SELECT 1 FROM gpu_admin_takedowns r
                    WHERE r.lease_id=l.id AND r.operation='restart' AND r.started_at IS NOT NULL AND r.finished_at IS NULL)""",
                (group, timestamp(utcnow()))).fetchone()
        if binding is None or not can_access(binding, principal, self.policy):
            raise PermissionError("현재 GPU 사용권이 필요합니다.")
        proof = json.loads(binding["workload"])
        if target not in proof["targets"]:
            raise PermissionError("사용권과 실행 중인 서비스가 일치하지 않습니다.")
        key, clock = (group, binding["lease_id"], binding["workload"]), time.monotonic()
        if self._verified.get(key, 0) <= clock:
            if self._proof(group, local_only=True) != proof:
                self._verified.pop(key, None)
                raise PermissionError("사용권과 실행 중인 서비스가 일치하지 않습니다.")
            self._verified = {item: until for item, until in self._verified.items() if until > clock}
            self._verified[key] = clock + PROOF_REUSE_SECONDS
        # A return or expiry may have occurred while inspecting the containers.
        with closing(self.store.connect()) as db:
            ready = db.execute("""SELECT l.owner_uid, l.visibility, l.shared_uids
                FROM leases l JOIN builtin_gpu_leases b ON b.lease_id=l.id
                WHERE l.id=? AND l.status IN ('ready','recovery_required') AND l.expires_at>? AND b.workload=?
                AND NOT EXISTS (SELECT 1 FROM gpu_admin_takedowns r WHERE r.lease_id=l.id AND r.operation='restart'
                    AND r.started_at IS NOT NULL AND r.finished_at IS NULL)""",
                (binding["lease_id"], timestamp(utcnow()), binding["workload"])).fetchone()
        if not ready or not can_access(ready, principal, self.policy):
            raise PermissionError("현재 GPU 사용권이 필요합니다.")

    def authorize_api_access(self, uid, target):
        """Authorize a personal API key against live membership and a ready LLM lease."""
        if target in START_BLOCKS or target not in LLM_API_SERVICES:
            raise ApiKeyForbidden("현재 사용할 수 없는 언어 모델 서비스입니다.")
        if self.is_current_member(uid) is not True:
            raise ApiKeyForbidden("현재 동아리 회원 자격을 확인할 수 없습니다.")
        principal = Principal(uid, frozenset({self.policy["roles"]["member_group"]}))
        with closing(self.store.connect()) as db:
            row = db.execute("""SELECT l.id, l.owner_uid, l.visibility, l.shared_uids
                FROM builtin_gpu_leases b JOIN leases l ON l.id=b.lease_id
                WHERE b.service=? AND l.status='ready' AND l.expires_at>?
                AND b.workload IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM gpu_lease_events e WHERE e.lease_id=l.id AND e.event='release_requested')
                AND NOT EXISTS (SELECT 1 FROM gpu_admin_takedowns r WHERE r.lease_id=l.id AND r.finished_at IS NULL)""",
                (target, timestamp(utcnow()))).fetchone()
        if row is None or not can_access(row, principal, self.policy):
            raise ApiKeyForbidden("현재 해당 언어 모델 서비스의 GPU 사용권이 없거나 공개 범위에 포함되지 않습니다.")
        try:
            self.authorize_access(principal, target)
        except PermissionError as error:
            raise ApiKeyForbidden(str(error)) from error

    def _spec(self, key):
        if key not in self.builtins:
            raise RuntimeRefused("unknown built-in workload")
        return service_spec(key, self.gpu_policy["services"][key])

    def _binding(self, lease_id):
        with closing(self.store.connect()) as db:
            return db.execute("SELECT * FROM builtin_gpu_leases WHERE lease_id=?", (lease_id,)).fetchone()

    def _proof(self, key, *, running=True, local_only=False):
        spec = self._spec(key)
        result = {}
        for target in spec["targets"]:
            ids = self.gpu.container_ids(self.project, target, running=running)
            if len(ids) != 1:
                raise RuntimeRefused("built-in container not uniquely identified")
            obj = self._inspect(ids[0])
            labels, state = obj["Config"]["Labels"], obj["State"]
            if local_only:
                host = obj["HostConfig"]
                bindings = host.get("PortBindings") or {}
                published = [entry for ports in bindings.values() for entry in (ports or [])]
                if (host.get("NetworkMode") == "host" or host.get("PublishAllPorts") or not published
                        or any(not ipaddress.ip_address(entry.get("HostIp", "")).is_loopback for entry in published)):
                    raise PermissionError("내장 서비스의 직접 접근이 차단되지 않았습니다.")

            if (labels.get("com.docker.compose.project") != self.project
                    or labels.get("com.docker.compose.service") != target
                    or str(labels.get("com.docker.compose.oneoff")).lower() != "false"
                    or state.get("Status") not in ({"running"} if running else {"running", "exited"})):
                raise RuntimeRefused("built-in container identity mismatch")
            started = datetime.fromisoformat(state["StartedAt"].replace("Z", "+00:00"))
            if started.tzinfo is None or started.year < 2020:
                raise RuntimeRefused("invalid built-in start time")
            result[target] = [obj["Id"], obj["Image"], state["StartedAt"]]
        return {"gpu": self._uuid(), "targets": result}

    def _owned_builtin(self, row):
        proof = json.loads(row["workload"])
        if self._proof(row["service"], running=False) != proof:
            raise WorkloadChanged("built-in workload changed")
        if not self._running_gpu_containers() <= {values[0] for values in proof["targets"].values()}:
            raise WorkloadChanged("another GPU workload appeared")
        return proof

    def start_delay(self, service):
        if service in {"strata", "polystrata", "muse"}:
            return strata_memory_block(service)
        return None

    def preflight(self, lease):
        if "builtin" not in lease:
            return super().preflight(lease)
        spec = self._spec(lease["builtin"])
        self.gpu.check_images(self.compose, spec)
        return not self.gpu.active_containers(self.project, spec["targets"])

    def start(self, lease):
        if "builtin" not in lease:
            return super().start(lease)
        spec = self._spec(lease["builtin"])
        if reason := self.start_delay(lease["builtin"]):
            raise StartDeferred(reason)
        if self.gpu_idle() is not True or self.gpu.active_containers(self.project, spec["targets"]):
            raise RuntimeRefused("built-in start would overlap another workload")
        command = (*self.gpu.COMPOSE, "up", "--detach", "--no-deps", "--no-build", "--pull", "never")
        if lease["builtin"] == "strata" and self._q4lp_path() is not None:
            self._write_q4lp(True)
        job = spec["mode"] == "job"
        if job:
            # An exited container from an earlier lease must not be resumed.
            command = (*command, "--force-recreate")
        self.gpu.run((*command, *spec["targets"]))
        # A short job may already have exited by the time it is identified.
        return self._proof(lease["builtin"], running=not job)

    def lease_workload_matches(self, service_id, lease_id):
        row = self._binding(lease_id)
        if row is None:
            return super().lease_workload_matches(service_id, lease_id)
        self._owned_builtin(row)
        return True

    def reconcile_restart(self, lease_id, *, service="llamacpp"):
        """Under the GPU lock, rebind only the same live container."""
        row = self._binding(lease_id)
        if service not in {"llamacpp", "strata"} or row is None or row["service"] != service or not row["workload"]:
            return False
        previous = json.loads(row["workload"])
        observed = self._proof(service, local_only=True)
        if observed["targets"].keys() != {service} or previous["targets"].keys() != {service}:
            return False
        container_id, image, started = observed["targets"][service]
        old_id, old_image, old_started = previous["targets"][service]
        if (observed["gpu"] != previous["gpu"]
                or (container_id, image) != (old_id, old_image)
                or datetime.fromisoformat(started) < datetime.fromisoformat(old_started)
                or self._running_gpu_containers() != {container_id}):
            return False
        spec = self._spec(service)
        try:
            activity = probe(spec)
            if not activity["ready"] or activity["drained"] or not http_ready(spec):
                return False
        except (OSError, ValueError, ControlRefused):
            return False
        if self._proof(service, local_only=True) != observed or self._running_gpu_containers() != {container_id}:
            return False
        with self.store.transaction() as db:
            changed = db.execute("""UPDATE builtin_gpu_leases SET workload=?, work_status=?, checked_at=?, exit_code=NULL
                WHERE lease_id=? AND workload=?""",
                (json.dumps(observed, sort_keys=True), "busy" if activity["busy"] else "idle",
                 timestamp(utcnow()), lease_id, row["workload"])).rowcount
        return changed == 1

    def recent_llamacpp_exit(self, lease_id, now):
        """Keep the lease through the short stopped phase of a Docker restart."""
        row = self._binding(lease_id)
        if row is None or row["service"] != "llamacpp":
            return False
        container_id = self._owned_builtin(row)["targets"]["llamacpp"][0]
        state = self._inspect(container_id)["State"]
        if state["Status"] != "exited":
            return True  # It started again after the exit check.
        finished = datetime.fromisoformat(state["FinishedAt"])
        return now < finished + timedelta(seconds=self.gpu_policy.get("ready_timeout_seconds", 120))

    def restart_llamacpp(self, lease_id, deadline, may_start):
        return self.restart_bound_service("llamacpp", lease_id, deadline, may_start)

    def restart_bound_service(self, service, lease_id, deadline, may_start, *, before_start=None):
        """Caller holds the GPU lock. Never substitute a different container or image."""
        row = self._binding(lease_id)
        if service not in {"llamacpp", "strata"} or row is None or row["service"] != service:
            raise TakedownRefused("GPU 서비스 사용권을 확인할 수 없습니다.")
        ready_seconds = 600 if service == "strata" else self.gpu_policy.get("ready_timeout_seconds", 120)
        if not may_start(ready_seconds):
            raise TakedownRefused("사용권이 반환 중이거나 종료가 가까워 재시작할 수 없습니다.")
        spec = self._spec(service)
        proof = self._owned_builtin(row)
        container_id = proof["targets"][service][0]
        if proof["targets"].keys() != {service} or self._proof(service, local_only=True) != proof:
            raise TakedownRefused("실행 중인 GPU 서비스 컨테이너가 사용권과 일치하지 않습니다.")
        state = probe(spec)
        if not state["ready"] or state["busy"] or state["drained"]:
            raise TakedownRefused("진행 중인 요청이 있거나 새 요청이 차단되어 재시작하지 않았습니다.")
        try:
            drain_services([spec])
        except ControlRefused as error:
            raise TakedownRefused(str(error)) from error
        self._owned_builtin(row)
        remaining = (deadline - utcnow()).total_seconds() - ready_seconds
        stop_policy = {**self.gpu_policy, "stop_timeout_seconds": min(self.gpu_policy["stop_timeout_seconds"], max(0, remaining))}
        self.gpu.stop_targets(self.project, [spec], stop_policy, self.compose, expected={service: container_id})
        self.gpu.wait_until(self.gpu_idle, self.gpu_policy["idle_timeout_seconds"], "GPU return not verified")
        if self._proof(service, running=False) != proof:
            raise WorkloadChanged("재시작 중 GPU 컨테이너가 변경됐습니다.")
        if not may_start(ready_seconds):
            return False  # The same container is stopped and the GPU is idle.
        if before_start is not None:
            before_start()
        self.gpu.run((*self.gpu.DOCKER, "start", "--", container_id))

        def restarted():
            # Strata spends minutes reading weights. Avoid an inventory scan for each
            # poll while it loads, then require the full proof before rebinding.
            if service == "strata" and not http_ready(spec):
                return False
            try:
                return self.reconcile_restart(lease_id, service=service)
            except RuntimeRefused as error:
                # A CPU container may have exited between docker ps and inspect.
                if service == "strata" and str(error) == "container state unavailable":
                    return False
                raise

        self.gpu.wait_until(restarted, ready_seconds, "GPU 서비스의 준비 상태를 확인할 수 없습니다.")
        return True

    def _record(self, lease_id, status, code=None):
        with self.store.transaction() as db:
            db.execute("UPDATE builtin_gpu_leases SET work_status=?, checked_at=?, exit_code=? WHERE lease_id=?",
                       (status, timestamp(utcnow()), code, lease_id))

    def readiness(self, service_id, lease_id):
        row = self._binding(lease_id)
        if row is None:
            return super().readiness(service_id, lease_id)
        proof = self._owned_builtin(row)
        spec = self._spec(row["service"])
        if spec["mode"] == "job":
            result = self.work_result(service_id, lease_id)
            return "ready" if result == "running" else result
        primary = self._inspect(proof["targets"][row["service"]][0])
        if primary["State"]["Status"] == "exited":
            return self.work_result(service_id, lease_id)
        started = datetime.fromisoformat(primary["State"]["StartedAt"].replace("Z", "+00:00"))
        try:
            probes = [(item.get("probe_socket") or item.get("probe_url") or str(i), probe(item))
                      for i, item in enumerate(lifecycle_probes(spec))]
            ready = all(item["ready"] for _, item in probes) and http_ready(spec)
        except (OSError, ValueError, ControlRefused):
            ready = False
            probes = []
        if ready:
            self._activity_samples[lease_id] = self._sample_from_probes(probes)
            self._record(lease_id, "busy" if any(item["busy"] for _, item in probes) else "idle")
            return "ready"
        timeout = 600 if row["service"] in {"strata", "polystrata", "muse"} else self.gpu_policy.get("ready_timeout_seconds", 120)
        if (utcnow() - started).total_seconds() > timeout:
            raise RuntimeRefused("built-in workload failed to become ready")
        return "starting"

    def _update_heater(self, lease_id, container_id):
        # The job starts cold. Only a verified, live lease can permit another short
        # burst. Return, expiry and controller failure all stop renewal.
        with closing(self.store.connect()) as db:
            lease = db.execute("""SELECT status, expires_at FROM leases WHERE id=?
                                  AND service_id='builtin:gpu-heater'""", (lease_id,)).fetchone()
        if not lease:
            return
        if lease["status"] == "draining":
            # Also handles return between readiness and the first permit.
            permit = "stop"
        elif lease["status"] == "ready" and lease["expires_at"]:
            now = utcnow()
            deadline = min(datetime.fromisoformat(lease["expires_at"]), now + timedelta(seconds=20))
            if deadline <= now:
                return
            permit = str(int(deadline.timestamp()))
        else:
            return
        self.command(("exec", "--", container_id, "sh", "-ec",
                      'echo "$1" > /tmp/permit.new && mv /tmp/permit.new /tmp/permit',
                      "heater", permit), timeout=3)

    def work_result(self, service_id, lease_id):
        row = self._binding(lease_id)
        if row is None:
            return super().work_result(service_id, lease_id)
        proof = self._owned_builtin(row)
        job = self._spec(row["service"])["mode"] == "job"
        states = [self._inspect(values[0])["State"] for values in proof["targets"].values()]
        if all(state["Status"] == "running" for state in states):
            if job:
                if row["service"] == "gpu-heater":
                    self._update_heater(lease_id, proof["targets"]["gpu-heater"][0])
                self._activity_samples[lease_id] = {"kind": "job", "busy": True,
                                                    "work_counts": {}, "work_idle_seconds": {}}
                self._record(lease_id, "running")
                return "running"
            probes = [(item.get("probe_socket") or item.get("probe_url") or str(i), probe(item))
                      for i, item in enumerate(lifecycle_probes(self._spec(row["service"])))]
            if any(not item["ready"] for _, item in probes):
                self._activity_samples.pop(lease_id, None)
                raise RuntimeRefused("built-in activity cannot be verified")
            self._activity_samples[lease_id] = self._sample_from_probes(probes)
            self._record(lease_id, "busy" if any(item["busy"] for _, item in probes) else "idle")
            return "running"
        self._activity_samples.pop(lease_id, None)
        if not all(state["Status"] == "exited" and type(state.get("ExitCode")) is int for state in states):
            raise RuntimeRefused("built-in group exited partially")
        # Services exit with a signal code when stopped; a job must report success itself.
        clean = {0} if job else {0, 130, 143}
        code = next((state["ExitCode"] for state in states if state["ExitCode"] not in clean), 0)
        status = "failed" if code else "completed"
        self._record(lease_id, status, code)
        return status

    def observe_activity(self, service_id, lease_id):
        row = self._binding(lease_id)
        if row is None:
            return super().observe_activity(service_id, lease_id)
        sample = self._activity_samples.pop(lease_id, None)
        if sample is not None:
            return sample
        self._owned_builtin(row)
        spec = self._spec(row["service"])
        if spec["mode"] == "job":
            return {"kind": "job", "busy": True, "work_counts": {}, "work_idle_seconds": {}}
        probes = [(item.get("probe_socket") or item.get("probe_url") or str(i), probe(item))
                  for i, item in enumerate(lifecycle_probes(spec))]
        if any(not item["ready"] for _, item in probes):
            raise RuntimeRefused("built-in activity cannot be verified")
        return self._sample_from_probes(probes)

    def begin_idle_return(self, service_id, lease_id):
        row = self._binding(lease_id)
        if row is None:
            return super().begin_idle_return(service_id, lease_id)
        self._owned_builtin(row)
        spec = self._spec(row["service"])
        if spec["mode"] == "job":
            return "exempt", None
        items = lifecycle_probes(spec)
        probes = [(item.get("probe_socket") or item.get("probe_url") or str(i), probe(item))
                  for i, item in enumerate(items)]
        if any(not state["ready"] for _, state in probes):
            raise ControlRefused("built-in activity cannot be verified")
        sample = self._sample_from_probes(probes)
        if sample["busy"]:
            return "busy", sample
        attempted = []
        drained_probes = []
        try:
            for index, item in enumerate(items):
                key = item.get("probe_socket") or item.get("probe_url") or str(index)
                attempted.append(item)
                state = probe(item, "drain")
                if not state["ready"]:
                    raise ControlRefused("built-in drain readiness cannot be verified")
                drained_probes.append((key, state))
                if state["busy"] or not state["drained"]:
                    for prev in attempted:
                        try:
                            probe(prev, "resume")
                        except Exception:
                            pass
                    return "busy", self._sample_from_probes(drained_probes)
        except Exception:
            for prev in attempted:
                try:
                    probe(prev, "resume")
                except Exception:
                    pass
            raise
        return "drained", self._sample_from_probes(drained_probes)

    def cancel_idle_return(self, service_id, lease_id):
        row = self._binding(lease_id)
        if row is None:
            return super().cancel_idle_return(service_id, lease_id)
        spec = self._spec(row["service"])
        if spec["mode"] == "job":
            return
        for item in lifecycle_probes(spec):
            try:
                probe(item, "resume")
            except Exception:
                pass

    def drain(self, service_id, lease_id):
        row = self._binding(lease_id)
        if row is None:
            return super().drain(service_id, lease_id)
        self._owned_builtin(row)
        spec = self._spec(row["service"])
        if spec["mode"] == "job":
            # Jobs are never signalled: wait for the container to finish by itself.
            return "busy" if self.work_result(service_id, lease_id) == "running" else "idle"
        # Close the companion's admission first. Its accepted work can still
        # need to submit to the primary until the companion finishes draining.
        for adapter in lifecycle_probes(spec):
            if not hold_drain_services([adapter]):
                return "busy"
        return "idle"

    def stop(self, service_id, lease_id):
        row = self._binding(lease_id)
        if row is None:
            return super().stop(service_id, lease_id)
        spec = self._spec(row["service"])
        self._owned_builtin(row)
        if spec["mode"] == "job":
            if self.work_result(service_id, lease_id) == "running":
                return False
            self.gpu.wait_until(self.gpu_idle, self.gpu_policy["idle_timeout_seconds"], "GPU return not verified")
            return True
        if self.drain(service_id, lease_id) != "idle":
            return False
        proof = self._owned_builtin(row)
        expected = {target: values[0] for target, values in proof["targets"].items()}
        self.gpu.stop_targets(self.project, [spec], self.gpu_policy, self.compose, expected=expected)
        self.gpu.wait_until(self.gpu_idle, self.gpu_policy["idle_timeout_seconds"], "GPU return not verified")
        return True

    def takedown(self, service_id, lease_id, *, force):
        """Administrator takedown: close admission, stop the group, wait for an idle GPU."""
        row = self._binding(lease_id)
        if row is None:
            return super().takedown(service_id, lease_id, force=force)
        self._spec(row["service"])  # Only a configured built-in group is ever signalled.
        self.gpu.takedown_workload(self.gpu_policy, lease_id=lease_id, force=force, project=self.project,
                                   config=self.compose, service=row["service"])

    def recover_builtin(self, principal, lease_id):
        binding = self._binding(lease_id)
        if binding is None:
            return None
        spec = self._spec(binding["service"])
        if self.gpu.active_containers(self.project, spec["targets"]) or self.gpu_idle() is not True:
            raise RuntimeRefused("built-in service or GPU is still active")
        now = timestamp(utcnow())
        with self.store.transaction() as db:
            changed = db.execute("""UPDATE leases SET status='failed', ended_at=?, reason='recovered_builtin_exit'
                                    WHERE id=? AND status='recovery_required'""", (now, lease_id))
            if changed.rowcount != 1:
                raise RuntimeRefused("built-in lease is not pending recovery")
            db.execute("""UPDATE builtin_gpu_leases SET work_status='failed', checked_at=?, recovered_by=?, recovered_at=?
                          WHERE lease_id=?""", (now, principal.uid, now, lease_id))
        return 0

    def logs(self, service_id, lease_id):
        row = self._binding(lease_id)
        if row is None:
            return super().logs(service_id, lease_id)
        container_id = self._owned_builtin(row)["targets"][row["service"]][0]
        output = self.command(("logs", "--tail", "200", "--", container_id), timeout=3, max_output=65536, combine_stderr=True)
        return "".join(c for c in output if c in "\n\t" or c.isprintable())

    def tail(self, service_id, lease_id, after):
        row = self._binding(lease_id)
        if row is None:
            return super().tail(service_id, lease_id, after)
        container_id = self._owned_builtin(row)["targets"][row["service"]][0]
        state = self._inspect(container_id).get("State") or {}
        return {"lines": self._log_lines(container_id, after), "running": state.get("Status") == "running",
                "exit_code": state.get("ExitCode")}
