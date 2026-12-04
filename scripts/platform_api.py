"""Registration-only controller protocol; no image pull or workload execution."""

from contextlib import closing
import json
import sqlite3

from platform_auth import authenticate
from platform_compose import PreviewUnavailable, preview_cpu_job
from platform_state import role, validate_spec
from platform_image import ImageMismatch, ImageUnavailable, assess_image, deployment_plan, inspect_local


def handle(store, request, secret, *, inspector=inspect_local):
    if not isinstance(request, dict) or set(request) != {"action", "identity", "data"}:
        raise ValueError("Invalid request")
    principal = authenticate(request["identity"], secret, store.policy)
    action, data = request["action"], request["data"]
    if not isinstance(data, dict):
        raise ValueError("Invalid request")
    if action == "platform-list" and data == {}:
        actor = role(principal, store.policy)
        services = []
        truncated = False
        with closing(store.connect()) as db:
            if actor == "admin":
                rows = db.execute("SELECT * FROM services ORDER BY created_at DESC, id LIMIT 501").fetchall()
            else:
                rows = db.execute("SELECT * FROM services WHERE owner_uid=? ORDER BY created_at DESC, id LIMIT 501", (principal.uid,)).fetchall()
            for row in rows:
                revisions = db.execute("""SELECT id, spec, status, requested_by, created_at, decided_at, decided_by
                                          FROM service_revisions WHERE service_id=? ORDER BY id DESC LIMIT 5""", (row["id"],)).fetchall()
                item = {"id": row["id"], "owner_uid": row["owner_uid"], "status": row["status"],
                        "created_at": row["created_at"], "spec": json.loads(row["spec"]), "revisions": [
                    {"id": rev["id"], "image": json.loads(rev["spec"])["image"], "status": rev["status"],
                     "requested_by": rev["requested_by"], "created_at": rev["created_at"],
                     "decided_at": rev["decided_at"], "decided_by": rev["decided_by"]} for rev in revisions]}
                candidate = services + [item]
                # Leave room for the rest of the socket response and the proxy envelope.
                if len(candidate) > 500 or len(json.dumps(candidate, ensure_ascii=False).encode()) > 180000:
                    truncated = True
                    break
                services = candidate
        return {"ok": True, "role": actor, "services": services, "truncated": truncated}
    if action == "platform-register" and set(data) == {"spec"}:
        try:
            spec = store.register(principal, data["spec"])
        except sqlite3.IntegrityError as exc:
            raise ValueError("이미 사용 중인 서비스 ID입니다.") from exc
        return {"ok": True, "service": spec}
    if action == "platform-decide" and set(data) == {"id", "approved"}:
        store.decide(principal, data["id"], data["approved"])
        return {"ok": True}
    if action == "platform-preview-cpu" and set(data) == {"revision"}:
        revision = data["revision"]
        if type(revision) is not int or revision < 1:
            raise ValueError("올바른 이미지 이력을 선택하세요.")
        with closing(store.connect()) as db:
            row = db.execute("""SELECT r.spec AS revision_spec, r.status AS revision_status, s.id, s.spec AS service_spec,
                                s.status AS service_status, s.owner_uid FROM service_revisions r
                                JOIN services s ON s.id=r.service_id WHERE r.id=?""", (revision,)).fetchone()
        if not row or (row["owner_uid"] != principal.uid and role(principal, store.policy) != "admin"):
            raise PermissionError("서비스를 확인할 권한이 없습니다.")
        spec = validate_spec(json.loads(row["revision_spec"]), store.policy)
        if (row["revision_status"] != "approved" or row["service_status"] != "approved"
                or spec != json.loads(row["service_spec"])):
            raise PreviewUnavailable("현재 승인된 이미지 버전만 미리볼 수 있습니다.")
        if spec["gpu"] or spec["mode"] != "job":
            raise PreviewUnavailable("CPU 일회성 작업만 격리 구성 미리보기를 지원합니다.")
        preview = preview_cpu_job(spec, store.policy, inspector(spec["image"]))
        # The current approval may have changed during the Docker metadata read.
        with closing(store.connect()) as db:
            current = db.execute("SELECT status, spec FROM services WHERE id=?", (row["id"],)).fetchone()
        if not current or current["status"] != "approved" or json.loads(current["spec"]) != spec:
            raise PreviewUnavailable("검사 중 승인된 설정이 변경되었습니다. 다시 시도하세요.")
        return {"ok": True, "revision": revision, "preview": preview}
    if action == "platform-inspect-image" and set(data) == {"revision"}:
        revision = data["revision"]
        if type(revision) is not int or revision < 1:
            raise ValueError("올바른 이미지 이력을 선택하세요.")
        with closing(store.connect()) as db:
            row = db.execute("""SELECT r.spec, s.owner_uid FROM service_revisions r
                                JOIN services s ON s.id=r.service_id WHERE r.id=?""", (revision,)).fetchone()
        if not row or (row["owner_uid"] != principal.uid and role(principal, store.policy) != "admin"):
            raise PermissionError("이미지를 검사할 권한이 없습니다.")
        spec = validate_spec(json.loads(row["spec"]), store.policy)
        inspection = assess_image(spec, store.policy, inspector(spec["image"]))
        return {"ok": True, "inspection": inspection, "plan": deployment_plan(spec, store.policy, inspection)}
    if action == "platform-update-image" and set(data) == {"id", "image"}:
        revision = store.request_image_update(principal, data["id"], data["image"])
        return {"ok": True, "revision": revision}
    if action == "platform-decide-image" and set(data) == {"revision", "approved"}:
        store.decide_image_update(principal, data["revision"], data["approved"])
        return {"ok": True}
    raise ValueError("허용되지 않은 요청입니다.")


class Dispatcher:
    """Validate each proxy assertion before opening the protected state database."""

    def __init__(self, path, policy, secret, *, inspector=inspect_local):
        import threading
        from platform_state import validate_policy
        self.path = path
        self.policy = validate_policy(policy)
        self.secret = secret
        self.inspector = inspector
        self._store = None
        self._lock = threading.Lock()

    def dispatch(self, request):
        import os
        import stat
        from pathlib import Path
        from platform_state import Store

        try:
            if not isinstance(request, dict) or set(request) != {"action", "identity", "data"}:
                raise ValueError("Invalid request")
            authenticate(request["identity"], self.secret, self.policy)
            with self._lock:
                if self._store is None:
                    directory = Path(self.path).parent
                    info = directory.lstat()
                    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                            or info.st_mode & 0o077):
                        raise OSError("State directory is not private")
                    db_path = Path(self.path)
                    if db_path.is_symlink():
                        raise OSError("State database cannot be a symlink")
                    self._store = Store(db_path, self.policy)
                store = self._store
            return handle(store, request, self.secret, inspector=self.inspector)
        except PermissionError:
            return {"ok": False, "code": "forbidden", "message": "회원 인증 또는 권한을 확인해 주세요."}
        except PreviewUnavailable as error:
            return {"ok": False, "code": "preview_unavailable", "message": str(error)}
        except ImageMismatch as error:
            return {"ok": False, "code": "image_mismatch", "message": str(error)}
        except ImageUnavailable:
            return {"ok": False, "code": "image_unavailable", "message": "로컬 이미지를 확인할 수 없습니다. 이미지가 준비되어 있는지 운영자에게 확인하세요."}
        except (ValueError, TypeError):
            return {"ok": False, "code": "invalid", "message": "입력값 또는 요청을 확인해 주세요."}
        except (OSError, sqlite3.Error):
            return {"ok": False, "code": "unavailable", "message": "등록 정보를 사용할 수 없습니다. 운영자에게 문의하세요."}
