"""Run approved CPU web services on private per-service Docker networks."""
from contextlib import closing
from copy import deepcopy
import ipaddress
import json
import logging
from pathlib import Path
import threading

import yaml

from platform_compose import preview_cpu_web
from platform_cpu_jobs import CONTAINER_ID
from platform_cpu_runtime import CpuDockerRuntime, LABEL as CPU_LABEL, RuntimeRefused
from platform_member_storage import MemberStorage
from platform_state import SERVICE_ID, role, validate_spec

LABEL = "org.gnuvil.member-web"
REVISION = LABEL + ".revision"


class WebRuntime(CpuDockerRuntime):
    def __init__(self, store, membership, *, storage=None, **kwargs):
        kwargs.setdefault("lock_path", Path("/run/gnuvil-ai/member-web.lock"))
        super().__init__(store.policy, membership, **kwargs)
        self.store, self.storage = store, storage
        self.pending = threading.Lock()
        self.operation = None
        self.error = None

    def _service(self, principal, service_id):
        actor = role(principal, self.policy)
        if not isinstance(service_id, str) or not SERVICE_ID.fullmatch(service_id):
            raise ValueError("서비스 ID를 확인하세요.")
        with closing(self.store.connect()) as db:
            row = db.execute("""SELECT s.*, r.id AS revision, r.cpu_verified_at
                FROM services s LEFT JOIN service_revisions r ON r.id=(
                    SELECT max(id) FROM service_revisions WHERE service_id=s.id AND status='approved' AND spec=s.spec)
                WHERE s.id=?""", (service_id,)).fetchone()
        if not row or (actor != "admin" and principal.uid != row["owner_uid"]):
            raise PermissionError("서비스 소유자 또는 운영진만 관리할 수 있습니다.")
        spec = validate_spec(json.loads(row["spec"]), self.policy)
        if spec["gpu"] or spec["mode"] != "service":
            raise ValueError("CPU 웹 서비스만 지원합니다.")
        return row, spec

    def _container(self, spec):
        service_id = spec["id"]
        project = "gnuvil-member-" + service_id
        ids = self.command(("ps", "--all", "--quiet", "--no-trunc", "--filter",
                            "label=" + LABEL + "=" + service_id), timeout=2).splitlines()
        if not ids:
            return None
        if len(ids) != 1 or not CONTAINER_ID.fullmatch(ids[0]):
            raise RuntimeRefused("service container not uniquely identified")
        obj = self._inspect(ids[0])
        labels = obj["Config"]["Labels"]
        if labels.get(LABEL) != service_id or labels.get("com.docker.compose.project") != project:
            raise RuntimeRefused("service container identity mismatch")
        return obj

    def route(self, principal, service_id):
        role(principal, self.policy)
        if not isinstance(service_id, str) or not SERVICE_ID.fullmatch(service_id):
            raise PermissionError("서비스 주소를 찾을 수 없습니다.")
        with closing(self.store.connect()) as db:
            row = db.execute("""SELECT s.spec, r.id AS revision FROM services s JOIN service_revisions r ON r.id=(
                SELECT max(id) FROM service_revisions WHERE service_id=s.id AND status='approved' AND spec=s.spec)
                WHERE s.id=? AND s.status='approved' AND s.deleted_at IS NULL AND r.cpu_verified_at IS NOT NULL""",
                (service_id,)).fetchone()
        if not row:
            raise PermissionError("서비스 주소를 찾을 수 없습니다.")
        spec = validate_spec(json.loads(row["spec"]), self.policy)
        if spec["gpu"] or spec["mode"] != "service":
            raise PermissionError("서비스 주소를 찾을 수 없습니다.")
        obj = self._container(spec)
        if not obj or obj["State"]["Status"] != "running" or obj["Config"]["Labels"].get(REVISION) != str(row["revision"]):
            raise PermissionError("승인된 서비스가 실행 중이 아닙니다.")
        network, net = self._private_network(obj, "gnuvil-member-" + service_id)
        address = ipaddress.IPv4Address(obj["NetworkSettings"]["Networks"][network]["IPAddress"])
        for entry in net["IPAM"]["Config"]:
            subnet = ipaddress.ip_network(entry["Subnet"])
            if (subnet.version == 4 and address.is_private and not address.is_loopback and address in subnet
                    and str(address) != entry.get("Gateway") and address not in (subnet.network_address, subnet.broadcast_address)):
                return f"{address}:{spec['port']}"
        raise RuntimeRefused("private container address not verified")

    def _private_network(self, obj, project):
        network = project + "_isolated"
        networks = obj["NetworkSettings"]["Networks"]
        net = json.loads(self.command(("network", "inspect", "--format={{json .}}", "--", network), timeout=2))
        if (set(networks) != {network} or not net.get("Id") or networks[network].get("NetworkID") not in ("", net["Id"])
                or obj["HostConfig"]["NetworkMode"] != network
                or net.get("Internal") is not True or net.get("Driver") != "bridge"
                or (net.get("Labels") or {}).get("com.docker.compose.project") != project):
            raise RuntimeRefused("private service network not verified")
        if obj["State"]["Status"] == "running" and networks[network].get("NetworkID") != net["Id"]:
            raise RuntimeRefused("running service network ID mismatch")
        return network, net

    def query(self, principal, service_id, *, logs=False):
        _, spec = self._service(principal, service_id)
        if not logs and self.operation == service_id:
            return {"status": "working"}
        obj = self._container(spec)
        if logs:
            if obj is None:
                raise ValueError("확인할 컨테이너가 없습니다.")
            output = self.command(("logs", "--tail", "200", "--", obj["Id"]), timeout=2,
                                  max_output=65536, combine_stderr=True)
            return {"logs": "".join(c for c in output if c in "\n\t" or c.isprintable())}
        error = self.error == service_id
        return {"status": obj["State"]["Status"] if obj else "absent", "operation_failed": error}

    def submit(self, principal, service_id, action):
        row, spec = self._service(principal, service_id)
        if action == "start" and (row["status"] != "approved" or row["deleted_at"] or not row["cpu_verified_at"]):
            raise ValueError("현재 승인 버전의 CPU 호환성 기록이 필요합니다.")
        if not self.pending.acquire(blocking=False):
            raise ValueError("다른 웹 서비스 작업이 진행 중입니다.")
        self.operation, self.error = service_id, None

        def execute():
            try:
                with self.exclusive():
                    current, _ = self._service(principal, service_id)
                    if action == "start":
                        if (current["revision"] != row["revision"] or current["deleted_at"]
                                or current["status"] != "approved" or not current["cpu_verified_at"]
                                or self.is_current_member(current["owner_uid"]) is not True):
                            raise RuntimeRefused("current approval or membership unavailable")
                        self._start(spec, row["revision"])
                    else:
                        self._stop(spec)
            except Exception as error:
                self.error = service_id
                logging.getLogger("gnuvil.controller").warning("Member web %s failed for %s: %s", action, service_id, type(error).__name__)
            finally:
                self.operation = None
                self.pending.release()

        try:
            threading.Thread(target=execute, daemon=True, name="member-web-control").start()
        except Exception:
            self.operation = None
            self.pending.release()
            raise

    def _start(self, spec, revision):
        job = {"spec": {**spec, "mode": "job", "port": None}}
        if not self.preflight(job):
            raise RuntimeRefused("host resources unavailable")
        preview = preview_cpu_web(spec, self.policy, self.inspector(spec["image"]))
        compose = yaml.safe_load(preview["compose"])
        compose.pop("x-gnuvil-preview-only")
        project = compose["name"]
        service = compose["services"][spec["id"]]
        service.update(runtime="runc", labels={LABEL: spec["id"], REVISION: str(revision)})
        service["security_opt"].append("seccomp=builtin")
        source = self.storage.source(spec["id"]) if self.storage else None
        if source:
            service["volumes"] = [{"type": "bind", "source": source, "target": "/data",
                                   "bind": {"create_host_path": False, "propagation": "rprivate"}}]
        obj = self._container(spec)
        if obj:
            if obj["Config"]["Labels"].get(REVISION) != str(revision):
                raise RuntimeRefused("previous revision container requires operator review")
            if obj["State"]["Status"] == "running":
                return
            if obj["State"]["Status"] == "exited":
                # Apply the same isolation checks before restarting an exited container.
                obj["State"]["Status"] = "created"
        else:
            self.command(("compose", "--project-directory", "/run/gnuvil-ai", "--project-name", project,
                          "--file", "-", "--profile", "member-" + spec["id"], "create", "--no-build",
                          "--pull", "never", "--no-recreate", spec["id"]), input_text=yaml.safe_dump(compose), timeout=15)
            obj = self._container(spec)
        if not obj or obj["Config"]["Labels"].get(REVISION) != str(revision):
            raise RuntimeRefused("service revision not identified")
        self._private_network(obj, project)
        normalized = deepcopy(obj)
        normalized["Config"]["Labels"][CPU_LABEL] = str(revision)
        normalized["HostConfig"]["NetworkMode"] = "none"
        MemberStorage.isolate_for_validation(normalized, source)
        if source and self.storage.source(spec["id"]) != source:
            raise RuntimeRefused("service storage changed")
        self._validate_created(normalized, {**job, "id": revision}, preview["image_id"])
        if self.command(("start", "--", obj["Id"]), timeout=5).strip() != obj["Id"]:
            raise RuntimeRefused("service start not confirmed")

    def _stop(self, spec):
        obj = self._container(spec)
        if obj and obj["State"]["Status"] == "running":
            # A TERM request has no automatic SIGKILL fallback.
            self.command(("kill", "--signal=TERM", "--", obj["Id"]), timeout=5)
