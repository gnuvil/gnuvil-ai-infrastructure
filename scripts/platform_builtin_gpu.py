"""Lease adapter for trusted Compose services and their companion containers."""
from contextlib import closing
from datetime import datetime
import json
import ipaddress
import time

from platform_sandbox import RuntimeRefused, WorkloadChanged
from platform_gpu_runtime import GpuDockerRuntime
from platform_state import role, timestamp, utcnow
from service_config import service_spec
from service_runtime import ControlRefused, hold_drain_services, http_ready, lifecycle_probes, probe

NAMES = {"comfyui": "ComfyUI · Image AI Studio", "llamacpp": "llama.cpp", "gpu-smoke": "GPU 진단 (gpu-smoke)"}
# A web page fires many requests at once. Re-inspecting the containers for each one
# exceeded the portal's 4 s budget while a model loaded, so a confirmed container
# match is reused briefly; the lease's owner, state and expiry are read every time.
PROOF_REUSE_SECONDS = 10


class BuiltinRuntime(GpuDockerRuntime):
    def __init__(self, policy, membership, store, gpu, gpu_policy, *, project, compose, **kwargs):
        super().__init__(policy, membership, store, gpu, gpu_policy, **kwargs)
        self.project, self.compose = project, compose
        self.builtins = {key: name for key, name in NAMES.items() if key in gpu_policy["services"]}
        self._verified = {}

    def authorize_access(self, principal, target):
        """Authorize each new proxy request against the running lease owner."""
        role(principal, self.policy)
        if target not in ("comfyui", "studio", "llamacpp"):
            raise PermissionError("내장 GPU 서비스를 확인할 수 없습니다.")
        group = "comfyui" if target == "studio" else target
        # A lease the scheduler could not re-check stays usable by its owner while
        # the exact workload it started is still the one running (checked below).
        with closing(self.store.connect()) as db:
            binding = db.execute("""SELECT b.* FROM builtin_gpu_leases b JOIN leases l ON l.id=b.lease_id
                WHERE b.service=? AND l.owner_uid=? AND l.status IN ('ready','recovery_required') AND l.expires_at>?
                AND b.workload IS NOT NULL""",
                (group, principal.uid, timestamp(utcnow()))).fetchone()
        if binding is None:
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
            ready = db.execute("SELECT 1 FROM leases WHERE id=? AND status IN ('ready','recovery_required') AND expires_at>?",
                               (binding["lease_id"], timestamp(utcnow()))).fetchone()
        if not ready:
            raise PermissionError("현재 GPU 사용권이 필요합니다.")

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
        if self.gpu_idle() is not True or self.gpu.active_containers(self.project, spec["targets"]):
            raise RuntimeRefused("built-in start would overlap another workload")
        command = (*self.gpu.COMPOSE, "up", "--detach", "--no-deps", "--no-build", "--pull", "never")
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
            ready = all(probe(item)["ready"] for item in lifecycle_probes(spec)) and http_ready(spec)
        except (OSError, ValueError, ControlRefused):
            ready = False
        if ready:
            self._record(lease_id, "idle")
            return "ready"
        if (utcnow() - started).total_seconds() > self.gpu_policy.get("ready_timeout_seconds", 120):
            raise RuntimeRefused("built-in workload failed to become ready")
        return "starting"

    def work_result(self, service_id, lease_id):
        row = self._binding(lease_id)
        if row is None:
            return super().work_result(service_id, lease_id)
        proof = self._owned_builtin(row)
        job = self._spec(row["service"])["mode"] == "job"
        states = [self._inspect(values[0])["State"] for values in proof["targets"].values()]
        if all(state["Status"] == "running" for state in states):
            if job:
                self._record(lease_id, "running")
                return "running"
            active = [probe(item) for item in lifecycle_probes(self._spec(row["service"]))]
            if any(not item["ready"] for item in active):
                raise RuntimeRefused("built-in activity cannot be verified")
            self._record(lease_id, "busy" if any(item["busy"] for item in active) else "idle")
            return "running"
        if not all(state["Status"] == "exited" and type(state.get("ExitCode")) is int for state in states):
            raise RuntimeRefused("built-in group exited partially")
        # Services exit with a signal code when stopped; a job must report success itself.
        clean = {0} if job else {0, 130, 143}
        code = next((state["ExitCode"] for state in states if state["ExitCode"] not in clean), 0)
        status = "failed" if code else "completed"
        self._record(lease_id, status, code)
        return status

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
