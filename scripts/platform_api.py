"""Registration-only controller protocol; no image pull or workload execution."""

from contextlib import closing
import json
import sqlite3

from platform_auth import authenticate
from platform_state import role


def handle(store, request, secret):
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
    if action == "platform-update-image" and set(data) == {"id", "image"}:
        revision = store.request_image_update(principal, data["id"], data["image"])
        return {"ok": True, "revision": revision}
    if action == "platform-decide-image" and set(data) == {"revision", "approved"}:
        store.decide_image_update(principal, data["revision"], data["approved"])
        return {"ok": True}
    raise ValueError("허용되지 않은 요청입니다.")


class Dispatcher:
    """Validate each proxy assertion before opening the protected state database."""

    def __init__(self, path, policy, secret):
        import threading
        from platform_state import validate_policy
        self.path = path
        self.policy = validate_policy(policy)
        self.secret = secret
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
            return handle(store, request, self.secret)
        except PermissionError:
            return {"ok": False, "code": "forbidden", "message": "회원 인증 또는 권한을 확인해 주세요."}
        except (ValueError, TypeError):
            return {"ok": False, "code": "invalid", "message": "입력값 또는 요청을 확인해 주세요."}
        except (OSError, sqlite3.Error):
            return {"ok": False, "code": "unavailable", "message": "등록 정보를 사용할 수 없습니다. 운영자에게 문의하세요."}
