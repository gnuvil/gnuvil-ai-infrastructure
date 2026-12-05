"""Run approved CPU web services on private per-service Docker networks."""
from contextlib import closing
from copy import deepcopy
import ipaddress
import json
import logging
from pathlib import Path
import threading

import yaml

from platform_compose import cpu_web_preflight_spec, preview_cpu_web
from platform_cpu_jobs import CONTAINER_ID
from platform_cpu_runtime import CpuDockerRuntime, LABEL as CPU_LABEL, RuntimeRefused
from platform_member_storage import MemberStorage
from platform_state import can_access_cpu_web, SERVICE_ID, role, timestamp, utcnow, validate_spec

LABEL = "org.gnuvil.member-web"
REVISION = LABEL + ".revision"


def private_network(command, obj, project):
    network = project + "_isolated"
    networks = obj["NetworkSettings"]["Networks"]
    net = json.loads(command(("network", "inspect", "--format={{json .}}", "--", network), timeout=2))
    if (set(networks) != {network} or not net.get("Id") or networks[network].get("NetworkID") not in ("", net["Id"])
        or obj["HostConfig"]["NetworkMode"] != network
        or net.get("Internal") is not True or net.get("Driver") != "bridge"
        or (net.get("Labels") or {}).get("com.docker.compose.project") != project):
        raise RuntimeRefused("private service network not verified")
    if obj["State"]["Status"] == "running" and networks[network].get("NetworkID") != net["Id"]:
        raise RuntimeRefused("running service network ID mismatch")
    return network, net


def member_web_container(run, service_id, *, timeout=2):
    ids = run(("ps", "--all", "--quiet", "--no-trunc", "--filter", "label=" + LABEL + "=" + service_id),
              timeout=timeout).splitlines()
    if not ids:
        return None
    if len(ids) != 1 or not CONTAINER_ID.fullmatch(ids[0]):
        raise RuntimeRefused("service container not uniquely identified")
    obj = json.loads(run(("container", "inspect", "--format={{json .}}", "--", ids[0]), timeout=timeout))
    labels = obj["Config"]["Labels"]
    if obj.get("Id") != ids[0] or labels.get(LABEL) != service_id or labels.get("com.docker.compose.project") != "gnuvil-member-" + service_id:
        raise RuntimeRefused("service container identity mismatch")
    return obj


def verify_member_web_stopped(service_id, *, command=None):
    """Check Docker before archiving a CPU web registration, even when disabled."""
    from platform_cpu_runtime import docker_command

    obj = member_web_container(command or docker_command, service_id, timeout=1.5)
    return obj is None or obj["State"]["Status"] in {"created", "exited"}


class WebRuntime(CpuDockerRuntime):
    def __init__(self, store, membership, *, storage=None, **kwargs):
        kwargs.setdefault("lock_path", Path("/run/gnuvil-ai/member-web.lock"))
        super().__init__(store.policy, membership, **kwargs)
        self.store, self.storage = store, storage
        self.pending = threading.Lock()
        self.operation = None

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
        return member_web_container(self.command, spec["id"])

    def route(self, principal, service_id):
        role(principal, self.policy)
        if not isinstance(service_id, str) or not SERVICE_ID.fullmatch(service_id):
            raise PermissionError("서비스 주소를 찾을 수 없습니다.")
        with closing(self.store.connect()) as db:
            row = db.execute("""SELECT s.spec, s.owner_uid, r.id AS revision FROM services s JOIN service_revisions r ON r.id=(
                SELECT max(id) FROM service_revisions WHERE service_id=s.id AND status='approved' AND spec=s.spec)
                WHERE s.id=? AND s.status='approved' AND s.deleted_at IS NULL AND r.cpu_verified_at IS NOT NULL""",
                (service_id,)).fetchone()
        if not row:
            raise PermissionError("서비스 주소를 찾을 수 없습니다.")
        spec = validate_spec(json.loads(row["spec"]), self.policy)
        if spec["gpu"] or spec["mode"] != "service":
            raise PermissionError("서비스 주소를 찾을 수 없습니다.")
        if not can_access_cpu_web(principal, self.policy, spec, row["owner_uid"]):
            raise PermissionError("이 웹 서비스의 접근 범위에 포함되지 않습니다.")
        obj = self._container(spec)
        if not obj or obj["State"]["Status"] != "running" or obj["Config"]["Labels"].get(REVISION) != str(row["revision"]):
            raise PermissionError("승인된 서비스가 실행 중이 아닙니다.")
        network, net = private_network(self.command, obj, "gnuvil-member-" + service_id)
        address = ipaddress.IPv4Address(obj["NetworkSettings"]["Networks"][network]["IPAddress"])
        for entry in net["IPAM"]["Config"]:
            subnet = ipaddress.ip_network(entry["Subnet"])
            if (subnet.version == 4 and address.is_private and not address.is_loopback and address in subnet
                    and str(address) != entry.get("Gateway") and address not in (subnet.network_address, subnet.broadcast_address)):
                return f"{address}:{spec['port']}"
        raise RuntimeRefused("private container address not verified")

    def recover_after_restart(self):
        with self.exclusive(), self.store.transaction() as db:
            db.execute("UPDATE member_web_operations SET status='interrupted', finished_at=? WHERE status='pending'",
                       (timestamp(utcnow()),))

    def _history(self, service_id):
        with closing(self.store.connect()) as db:
            rows = db.execute("""SELECT action, status, revision_id, requested_at, finished_at
                FROM member_web_operations WHERE service_id=? ORDER BY id DESC LIMIT 15""", (service_id,)).fetchall()
        return [dict(row) for row in rows]

    def _finish(self, operation_id, status):
        with self.store.transaction() as db:
            db.execute("UPDATE member_web_operations SET status=?, finished_at=? WHERE id=? AND status='pending'",
                       (status, timestamp(utcnow()), operation_id))

    def query(self, principal, service_id, *, logs=False):
        row, spec = self._service(principal, service_id)
        if not logs and self.operation == service_id:
            return {"status": "working", "history": self._history(service_id)}
        obj = self._container(spec)
        if logs:
            if obj is None:
                raise ValueError("확인할 컨테이너가 없습니다.")
            output = self.command(("logs", "--tail", "200", "--", obj["Id"]), timeout=2,
                                  max_output=65536, combine_stderr=True)
            return {"logs": "".join(c for c in output if c in "\n\t" or c.isprintable())}
        deployed = None
        if obj:
            label = obj["Config"]["Labels"].get(REVISION, "")
            if isinstance(label, str) and label.isascii() and label.isdigit() and len(label) <= 19:
                deployed = int(label)
        history = self._history(service_id)
        return {"status": obj["State"]["Status"] if obj else "absent",
                "operation_failed": bool(history and history[0]["status"] in {"failed", "interrupted"}),
                "history": history, "approved_revision": row["revision"],
                "deployed_revision": deployed,
                "can_start": row["status"] == "approved" and row["deleted_at"] is None and bool(row["cpu_verified_at"])}

    def submit(self, principal, service_id, action, *, revision=None):
        row, spec = self._service(principal, service_id)
        if action not in {"start", "stop", "replace"}:
            raise ValueError("지원하지 않는 서비스 작업입니다.")
        if action != "stop" and (row["status"] != "approved" or row["deleted_at"] or not row["cpu_verified_at"]):
            raise ValueError("현재 승인 버전의 CPU 호환성 기록이 필요합니다.")
        if action == "replace" and (type(revision) is not int or revision != row["revision"]):
            raise ValueError("승인 버전이 바뀌었습니다. 새로고침 후 다시 확인하세요.")
        if not self.pending.acquire(blocking=False):
            raise ValueError("다른 웹 서비스 작업이 진행 중입니다.")
        self.operation = service_id
        try:
            with self.store.transaction() as db:
                operation_id = db.execute("""INSERT INTO member_web_operations
                    (service_id,revision_id,actor_uid,action,status,requested_at) VALUES (?,?,?,?,'pending',?)""",
                    (service_id, row["revision"] if action != "stop" else None, principal.uid, action, timestamp(utcnow()))).lastrowid
        except Exception:
            self.operation = None
            self.pending.release()
            raise

        def execute():
            status = "failed"
            try:
                with self.exclusive():
                    current, _ = self._service(principal, service_id)
                    if action in {"start", "replace"}:
                        if (current["revision"] != row["revision"] or current["deleted_at"]
                                or current["status"] != "approved" or not current["cpu_verified_at"]
                                or self.is_current_member(current["owner_uid"]) is not True):
                            raise RuntimeRefused("current approval or membership unavailable")
                        self._start(spec, row["revision"], replace=action == "replace")
                        status = "started"
                    else:
                        status = "stop_requested" if self._stop(spec) else "already_stopped"
            except Exception as error:
                logging.getLogger("gnuvil.controller").warning("Member web %s failed for %s: %s", action, service_id, type(error).__name__)
            finally:
                try:
                    self._finish(operation_id, status)
                except Exception as error:
                    logging.getLogger("gnuvil.controller").error("Member web history write failed: %s", type(error).__name__)
                finally:
                    self.operation = None
                    self.pending.release()

        try:
            threading.Thread(target=execute, daemon=True, name="member-web-control").start()
        except Exception:
            try:
                self._finish(operation_id, "failed")
            finally:
                self.operation = None
                self.pending.release()
            raise

    def _start(self, spec, revision, *, replace=False):
        job = {"spec": cpu_web_preflight_spec(spec)}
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
            service["volumes"] = [MemberStorage.compose_bind(source)]
        obj = self._container(spec)
        if obj:
            deployed = obj["Config"]["Labels"].get(REVISION)
            status = obj["State"]["Status"]
            if deployed != str(revision):
                if (not replace or status not in {"created", "exited"} or not isinstance(deployed, str)
                        or not deployed.isascii() or not deployed.isdigit() or len(deployed) > 19 or int(deployed) < 1):
                    raise RuntimeRefused("a verified stopped previous revision is required")
                with closing(self.store.connect()) as db:
                    old = db.execute("""SELECT 1 FROM service_revisions WHERE service_id=? AND id=?
                                        AND status='approved'""", (spec["id"], int(deployed))).fetchone()
                if not old:
                    raise RuntimeRefused("previous revision is not an approved service revision")
                # Docker rejects removal if the container is running. No force
                # or volume flags are used; the service filesystem remains.
                removed = self.command(("container", "rm", "--", obj["Id"]), timeout=8).strip()
                if not removed or removed not in {obj["Id"], (obj.get("Name") or "").lstrip("/")}:
                    raise RuntimeRefused("previous container removal not confirmed")
                obj = None
            elif status == "running":
                return
            elif status == "exited":
                obj["State"]["Status"] = "created"
        if obj is None:
            self.command(("compose", "--project-directory", "/run/gnuvil-ai", "--project-name", project,
                          "--file", "-", "--profile", "member-" + spec["id"], "create", "--no-build",
                          "--pull", "never", "--no-recreate", spec["id"]), input_text=yaml.safe_dump(compose), timeout=15)
            obj = self._container(spec)
        if not obj or obj["Config"]["Labels"].get(REVISION) != str(revision):
            raise RuntimeRefused("service revision not identified")
        private_network(self.command, obj, project)
        normalized = deepcopy(obj)
        normalized["Config"]["Labels"][CPU_LABEL] = str(revision)
        normalized["HostConfig"]["NetworkMode"] = "none"
        MemberStorage.isolate_for_validation(normalized, source)
        if source and self.storage.source(spec["id"]) != source:
            raise RuntimeRefused("service storage changed")
        self._validate_created(normalized, {**job, "id": revision}, preview["image_id"])
        with self.store.transaction() as db:
            current = db.execute("""SELECT s.spec, r.id, r.cpu_verified_at FROM services s
                JOIN service_revisions r ON r.id=(SELECT max(id) FROM service_revisions
                    WHERE service_id=s.id AND status='approved' AND spec=s.spec)
                WHERE s.id=? AND s.status='approved' AND s.deleted_at IS NULL""", (spec["id"],)).fetchone()
            if not current or current["id"] != revision or not current["cpu_verified_at"] or json.loads(current["spec"]) != spec:
                raise RuntimeRefused("approved revision changed before start")
            if self.command(("start", "--", obj["Id"]), timeout=5).strip() != obj["Id"]:
                raise RuntimeRefused("service start not confirmed")

    def _stop(self, spec):
        obj = self._container(spec)
        if obj and obj["State"]["Status"] == "running":
            # A TERM request has no automatic SIGKILL fallback.
            self.command(("kill", "--signal=TERM", "--", obj["Id"]), timeout=5)
            return True
        return False
