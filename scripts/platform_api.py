"""Controller protocol for registrations and explicitly enabled CPU jobs."""

from contextlib import closing
import json
import sqlite3

from platform_auth import authenticate
from platform_compose import PreviewUnavailable, preview_cpu_job, preview_cpu_web
from platform_cpu_jobs import CpuJobs, RecoveryUnavailable, RetryUnavailable
from platform_state import DeletionBlocked, SERVICE_ID, role, validate_spec
from platform_image import ImageMismatch, ImageUnavailable, assess_image, deployment_plan, inspect_local, inspect_registration_image, list_local_image_ids
from platform_discord import DiscordLinks, DiscordUnavailable, delivery_status, notice_text
from platform_gpu_queue import GpuQueue, GpuQueueUnavailable


def catalog_item(row):
    spec = json.loads(row["spec"])
    return {"id": row["id"], "owner_uid": row["owner_uid"], "name": spec["name"],
            "description": spec["description"], "mode": spec["mode"], "gpu": spec["gpu"]}


def catalog_detail(store, principal, service_id, *, cpu_available, gpu_enabled, gpu_runtime, web_runtime):
    from platform_cpu_runtime import RuntimeRefused

    if not isinstance(service_id, str) or not SERVICE_ID.fullmatch(service_id):
        return {"ok": False, "code": "not_found"}
    with closing(store.connect()) as db:
        row = db.execute("SELECT id, owner_uid, spec FROM services WHERE id=? AND status='approved' AND deleted_at IS NULL",
                         (service_id,)).fetchone()
        if not row:
            return {"ok": False, "code": "not_found"}
        item = catalog_item(row)
        active = None
        gpu_attested = False
        if item["gpu"]:
            active = db.execute("""SELECT status FROM leases WHERE service_id=?
                AND status IN ('starting','ready','draining','stopping','blocked','recovery_required')""", (service_id,)).fetchone()
            gpu_attested = db.execute("""SELECT 1 FROM gpu_compatibility_checks WHERE revision_id=(
                SELECT max(id) FROM service_revisions WHERE service_id=? AND status='approved' AND spec=?)""",
                (service_id, row["spec"])).fetchone() is not None
    item["can_manage"] = row["owner_uid"] == principal.uid or role(principal, store.policy) == "admin"
    item["lease_status"] = active["status"] if active else None
    gpu_available = gpu_enabled and (item["mode"] == "job" or service_id in getattr(gpu_runtime, "web_services", ()))
    item["can_request_gpu"] = gpu_attested and item["can_manage"] and gpu_available
    item["cpu_available"] = cpu_available
    if item["mode"] == "service":
        runtime = web_runtime
        if item["gpu"]:
            runtime = gpu_runtime if gpu_available else None
        item["access"] = "unavailable"
        if runtime is not None:
            route = runtime.web_route if item["gpu"] else runtime.route
            try:
                route(principal, service_id)
                item["access"] = "ready"
            except PermissionError:
                item["access"] = "lease_required" if item["gpu"] else "not_ready"
            except (OSError, ValueError, RuntimeRefused):
                item["access"] = "unverified"
    return {"ok": True, "service": item}


def admin_audit(store, principal):
    if role(principal, store.policy) != "admin":
        raise PermissionError("운영진 권한이 필요합니다.")
    with closing(store.connect()) as db:
        rows = db.execute("""SELECT * FROM (
            SELECT 'revision' AS kind, service_id AS target, id AS object_id, status AS outcome,
                   decided_by AS actor_uid, decided_at AS recorded_at
              FROM service_revisions WHERE decided_at IS NOT NULL AND decided_by IS NOT NULL
            UNION ALL SELECT 'deletion', service_id, id, status, decided_by, decided_at
              FROM service_deletion_requests WHERE decided_at IS NOT NULL AND decided_by IS NOT NULL
            UNION ALL SELECT 'cpu_retry', 'CPU', run_id, 'requested', actor_uid, requested_at FROM cpu_retry_events
            UNION ALL SELECT 'cpu_recovery', 'CPU', run_id, 'recorded', actor_uid, recorded_at FROM cpu_recovery_events
            UNION ALL SELECT 'gpu_recovery', 'GPU', lease_id, 'recorded', actor_uid, recorded_at FROM gpu_lease_recovery_events
            UNION ALL SELECT 'gpu_absent', 'GPU', lease_id, 'recorded', actor_uid, recorded_at FROM gpu_idle_recovery_events
            UNION ALL SELECT 'cpu_cleanup', 'CPU', run_id,
                CASE WHEN finished_at IS NULL THEN 'requested' ELSE 'finished' END, actor_uid, coalesce(finished_at, requested_at)
              FROM cpu_run_cleanup
            UNION ALL SELECT 'gpu_cleanup', 'GPU', lease_id,
                CASE WHEN finished_at IS NULL THEN 'requested' ELSE 'finished' END, actor_uid, coalesce(finished_at, requested_at)
              FROM gpu_lease_cleanup
            ORDER BY recorded_at DESC, kind, object_id DESC LIMIT 50
        )""").fetchall()
    return {"ok": True, "items": [dict(row) for row in rows]}


def handle(store, request, secret, *, inspector=inspect_local, image_lister=list_local_image_ids, cpu_runtime=None, cpu_enabled=False, discord_oauth=None, gpu_enabled=False, gpu_runtime=None, image_worker=None, web_runtime=None, web_stopped=None):
    if not isinstance(request, dict) or set(request) != {"action", "identity", "data"}:
        raise ValueError("Invalid request")
    principal = authenticate(request["identity"], secret, store.policy)
    action, data = request["action"], request["data"]
    if not isinstance(data, dict):
        raise ValueError("Invalid request")
    if action == "platform-builtin-gpu-access" and set(data) == {"id"}:
        authorize = getattr(gpu_runtime, "authorize_access", None)
        if not gpu_enabled or not callable(authorize) or not isinstance(data["id"], str):
            raise PermissionError("GPU 사용권 접근 권한을 확인할 수 없습니다.")
        authorize(principal, data["id"])
        return {"ok": True}
    if action == "platform-web-route" and set(data) == {"id"}:
        if isinstance(data["id"], str) and getattr(gpu_runtime, "web_route", None) and data["id"] in getattr(gpu_runtime, "web_services", ()):
            if not gpu_enabled:
                raise PermissionError("GPU 사용권 실행기가 비활성화되어 있습니다.")
            return {"ok": True, "upstream": gpu_runtime.web_route(principal, data["id"])}
        if web_runtime is None:
            raise PermissionError("웹 서비스 게이트웨이가 비활성화되어 있습니다.")
        return {"ok": True, "upstream": web_runtime.route(principal, data["id"])}
    if action == "platform-web-replace" and set(data) == {"id", "revision"}:
        if web_runtime is None:
            return {"ok": False, "message": "회원 웹 서비스 실행이 비활성화되어 있습니다."}
        web_runtime.submit(principal, data["id"], "replace", revision=data["revision"])
        return {"ok": True}
    if action in ("platform-web-status", "platform-web-logs", "platform-web-start", "platform-web-stop") and set(data) == {"id"}:
        if web_runtime is None:
            return {"ok": False, "message": "회원 웹 서비스 실행이 비활성화되어 있습니다."}
        if action in ("platform-web-status", "platform-web-logs"):
            return {"ok": True, **web_runtime.query(principal, data["id"], logs=action == "platform-web-logs")}
        web_runtime.submit(principal, data["id"], action.removeprefix("platform-web-"))
        return {"ok": True}
    if isinstance(action, str) and action.startswith("platform-image-download-"):
        from platform_image_download import ImageDownloads
        downloads = ImageDownloads(store)
        if action == "platform-image-download-list" and set(data) == {"own"} and type(data["own"]) is bool:
            return {"ok": True, "available": image_worker is not None, "downloads": downloads.history(principal, own=data["own"])}
        if image_worker is None:
            return {"ok": False, "message": "이미지 다운로드가 비활성화되어 있습니다."}
        if action == "platform-image-download-request" and set(data) == {"revision"}:
            return {"ok": True, "download_id": downloads.request(principal, data["revision"])}
        if action == "platform-image-download-clear" and set(data) == {"id", "confirmed"} and data["confirmed"] is True:
            image_worker.clear_uncertain(principal, data["id"])
            return {"ok": True}
    if action == "platform-gpu-queue" and data == {}:
        return {"ok": True, "recovery_available": gpu_runtime is not None, **GpuQueue(store, available=gpu_enabled, builtins=getattr(gpu_runtime, "builtins", None), web_services=getattr(gpu_runtime, "web_services", ())).snapshot(principal)}
    if action == "platform-gpu-request" and set(data) == {"id", "minutes"}:
        return {"ok": True, "lease_id": GpuQueue(store, available=gpu_enabled, builtins=getattr(gpu_runtime, "builtins", None), web_services=getattr(gpu_runtime, "web_services", ())).request(principal, data["id"], data["minutes"])}
    if action == "platform-gpu-cancel" and set(data) == {"lease_id"}:
        GpuQueue(store, available=gpu_enabled).cancel(principal, data["lease_id"])
        return {"ok": True}
    if action == "platform-gpu-extend" and set(data) == {"lease_id", "expected_extensions"}:
        return {"ok": True, "expires_at": GpuQueue(store, available=gpu_enabled).extend(principal, data["lease_id"], data["expected_extensions"])}
    if action == "platform-gpu-release" and set(data) == {"lease_id"}:
        GpuQueue(store, available=gpu_enabled).release(principal, data["lease_id"])
        return {"ok": True}
    if action == "platform-gpu-logs" and set(data) == {"lease_id"}:
        lease = GpuQueue(store, available=gpu_enabled).owned(principal, data["lease_id"])
        if gpu_runtime is None:
            raise GpuQueueUnavailable("GPU 작업 로그를 확인할 수 없습니다.")
        return {"ok": True, "lease_id": lease["id"], "logs": gpu_runtime.logs(lease["service_id"], lease["id"])}
    if action == "platform-gpu-history" and "page" in data and not set(data) - {"page", "service", "status", "from", "to"}:
        history = GpuQueue(store).history(principal, data["page"], service=data.get("service", ""), status=data.get("status", ""),
                                          start=data.get("from", ""), end=data.get("to", ""))
        return {"ok": True, "logs_available": gpu_runtime is not None, **history}
    if action == "platform-gpu-cleanup" and set(data) == {"lease_id", "confirmed"} and data["confirmed"] is True:
        GpuQueue(store).cleanup(principal, data["lease_id"], gpu_runtime)
        return {"ok": True}
    if action == "platform-gpu-recover-absent" and set(data) == {"lease_id", "confirmed"} and data["confirmed"] is True:
        GpuQueue(store).recover_absent(principal, data["lease_id"], gpu_runtime)
        return {"ok": True}
    if action == "platform-gpu-recover" and set(data) == {"lease_id"}:
        return {"ok": True, "exit_code": GpuQueue(store, available=gpu_enabled).recover(principal, data["lease_id"], gpu_runtime)}
    if action == "platform-discord-status" and data == {}:
        with closing(store.connect()) as db:
            test = db.execute("""SELECT created_at, delivered_at, last_error FROM discord_outbox
                                 WHERE owner_uid=? AND category='test' ORDER BY id DESC LIMIT 1""", (principal.uid,)).fetchone()
            notices = db.execute("""SELECT o.event, o.object_id, o.created_at, o.delivered_at, o.last_error, r.threshold
                                    FROM discord_outbox o LEFT JOIN discord_lease_reminders r ON r.outbox_id=o.id
                                    WHERE o.owner_uid=? AND o.category IN ('cpu','lease','service')
                                    ORDER BY o.id DESC LIMIT 10""", (principal.uid,)).fetchall()
        test_status = {"requested_at": test["created_at"], "status": delivery_status(test)} if test else None
        notifications = [{"title": notice_text(item["event"], item["threshold"]), "object_id": item["object_id"],
                          "requested_at": item["created_at"], "status": delivery_status(item)} for item in notices]
        return {"ok": True, "configured": discord_oauth is not None, "link": DiscordLinks(store, discord_oauth).status(principal),
                "test_notification": test_status, "notifications": notifications}
    if action == "platform-discord-begin" and data == {}:
        return {"ok": True, **DiscordLinks(store, discord_oauth).begin(principal)}
    if action == "platform-discord-finish" and set(data) == {"state", "browser", "code", "issuer"}:
        DiscordLinks(store, discord_oauth).finish(principal, data["state"], data["browser"], data["code"], data["issuer"])
        return {"ok": True}
    if action == "platform-discord-unlink" and data == {}:
        DiscordLinks(store, discord_oauth).unlink(principal)
        return {"ok": True}
    if action == "platform-notification-test" and data == {}:
        with store.transaction() as db:
            if not db.execute("SELECT 1 FROM discord_links WHERE owner_uid=?", (principal.uid,)).fetchone():
                raise ValueError("먼저 Discord 계정을 연결하세요.")
            if db.execute("""SELECT 1 FROM discord_outbox WHERE owner_uid=? AND category='test'
                             AND (delivered_at IS NULL OR julianday(created_at)>julianday('now','-1 minute')) LIMIT 1""", (principal.uid,)).fetchone():
                raise ValueError("이전 테스트 알림이 처리 중이거나 최근에 요청되었습니다.")
            db.execute("INSERT INTO discord_outbox(owner_uid,category,object_id,event) VALUES (?, 'test', 0, 'test')", (principal.uid,))
        return {"ok": True}
    if action == "platform-notification-settings" and data == {}:
        return {"ok": True, "preferences": store.notification_preferences(principal)}
    if action == "platform-notification-update":
        store.set_notification_preferences(principal, data)
        return {"ok": True}
    if action == "platform-local-images" and data == {}:
        if not store.policy["images"]["allow_local"]:
            raise PreviewUnavailable("로컬 이미지 등록이 비활성화되어 있습니다.")
        return {"ok": True, **image_lister()}
    if action == "platform-registration-image" and set(data) == {"image"}:
        inspection = inspect_registration_image(data["image"], store.policy, inspector)
        return {"ok": True, "inspection": inspection}
    if action == "platform-storage-status" and set(data) == {"id"}:
        service_id = data["id"]
        if not isinstance(service_id, str) or not SERVICE_ID.fullmatch(service_id):
            raise PermissionError("서비스 저장소를 조회할 권한이 없습니다.")
        with closing(store.connect()) as db:
            row = db.execute("""SELECT owner_uid, spec FROM services
                              WHERE id=? AND status='approved' AND deleted_at IS NULL""", (service_id,)).fetchone()
        if not row or (row["owner_uid"] != principal.uid and role(principal, store.policy) != "admin"):
            raise PermissionError("서비스 저장소를 조회할 권한이 없습니다.")
        from platform_member_storage import RuntimeRefused, configured_member_storage

        try:
            storage = configured_member_storage(store.policy)
            usage = storage.usage(service_id) if storage is not None else None
            status = "ready" if usage is not None else "unassigned" if storage is not None else "disabled"
        except (OSError, ValueError, RuntimeRefused):
            status, usage = "unavailable", None
        return {"ok": True, "name": json.loads(row["spec"])["name"], "status": status, "usage": usage}
    if action == "platform-catalog" and set(data) == {"id"}:
        return catalog_detail(store, principal, data["id"], cpu_available=cpu_enabled and cpu_runtime is not None,
                              gpu_enabled=gpu_enabled, gpu_runtime=gpu_runtime, web_runtime=web_runtime)
    if action == "platform-catalog" and data == {}:
        # Approved service descriptions are visible to members; private specs,
        # environment variables, images, revisions and job details are not.
        with closing(store.connect()) as db:
            rows = db.execute("SELECT id, owner_uid, spec FROM services WHERE status='approved' AND deleted_at IS NULL ORDER BY id LIMIT 501").fetchall()
        items = []
        for row in rows[:500]:
            item = catalog_item(row)
            if len(json.dumps(items + [item], ensure_ascii=False).encode()) > 150000:
                break
            items.append(item)
        return {"ok": True, "services": items, "truncated": len(rows) > len(items)}
    if action == "platform-admin-audit" and data == {}:
        return admin_audit(store, principal)
    if action == "platform-list" and data == {}:
        actor = role(principal, store.policy)
        services = []
        truncated = False
        with closing(store.connect()) as db:
            if actor == "admin":
                rows = db.execute("SELECT * FROM services WHERE deleted_at IS NULL ORDER BY created_at DESC, id LIMIT 501").fetchall()
            else:
                rows = db.execute("SELECT * FROM services WHERE owner_uid=? AND deleted_at IS NULL ORDER BY created_at DESC, id LIMIT 501", (principal.uid,)).fetchall()
            for row in rows:
                revisions = db.execute("""SELECT id, spec, status, requested_by, created_at, decided_at, decided_by, cpu_verified_by, cpu_verified_at, cpu_verified_note
                                          FROM service_revisions WHERE service_id=? ORDER BY id DESC LIMIT 5""", (row["id"],)).fetchall()
                current = db.execute("""SELECT r.id, r.cpu_verified_at, r.cpu_verified_by, r.cpu_verified_note,
                                               c.checked_by AS gpu_checked_by, c.checked_at AS gpu_checked_at,
                                               c.cpu_evidence AS gpu_cpu_evidence, c.gpu_evidence
                                        FROM service_revisions r LEFT JOIN gpu_compatibility_checks c ON c.revision_id=r.id
                                        WHERE r.service_id=? AND r.status='approved' AND r.spec=? ORDER BY r.id DESC LIMIT 1""", (row["id"], row["spec"])).fetchone()
                deletion = db.execute("""SELECT id, reason, requested_by, requested_at FROM service_deletion_requests
                                          WHERE service_id=? AND status='pending'""", (row["id"],)).fetchone()
                current_spec = json.loads(row["spec"])
                history = []
                for rev in revisions:
                    revision_spec = json.loads(rev["spec"])
                    changes = ({key: {"before": current_spec.get(key), "after": revision_spec.get(key)}
                                for key in sorted(current_spec.keys() | revision_spec.keys())
                                if current_spec.get(key) != revision_spec.get(key)}
                               if rev["status"] == "pending" else {})
                    history.append({"id": rev["id"], "image": revision_spec["image"], "status": rev["status"], "changes": changes,
                                    "requested_by": rev["requested_by"], "created_at": rev["created_at"],
                                    "decided_at": rev["decided_at"], "decided_by": rev["decided_by"],
                                    "cpu_verified_by": rev["cpu_verified_by"], "cpu_verified_at": rev["cpu_verified_at"], "cpu_verified_note": rev["cpu_verified_note"]})
                item = {"id": row["id"], "owner_uid": row["owner_uid"], "status": row["status"],
                        "created_at": row["created_at"], "spec": current_spec,
                        "current_revision": dict(current) if current else None, "pending_deletion": dict(deletion) if deletion else None,
                        "revisions": history}
                candidate = services + [item]
                # Leave room for the rest of the socket response and the proxy envelope.
                if len(candidate) > 500 or len(json.dumps(candidate, ensure_ascii=False).encode()) > 180000:
                    truncated = True
                    break
                services = candidate
            deletion_history = [dict(item) for item in db.execute("""SELECT id, service_id, requested_by, requested_at, reason, status, decided_by, decided_at
                                      FROM service_deletion_requests ORDER BY id DESC LIMIT 40""")] if actor == "admin" else []
        result = {"ok": True, "role": actor, "services": services, "truncated": truncated, "deletion_history": deletion_history,
                  "cpu_runs": CpuJobs(store).history(principal), "cpu_available": cpu_enabled and cpu_runtime is not None}
        if actor == "admin":
            result["resource_policy"] = {key: store.policy[key] for key in ("resources", "cpu_jobs", "gpu_jobs", "leases")}
            result["gpu_available"] = gpu_enabled and gpu_runtime is not None
        return result
    if action == "platform-delete-request" and set(data) == {"id", "reason"}:
        return {"ok": True, "request_id": store.request_service_deletion(principal, data["id"], data["reason"])}
    if action == "platform-delete-cancel" and set(data) == {"request_id"}:
        store.cancel_service_deletion(principal, data["request_id"])
        return {"ok": True}
    if action == "platform-delete-decide" and set(data) == {"request_id", "approved"}:
        store.decide_service_deletion(principal, data["request_id"], data["approved"], verify_web_stopped=web_stopped)
        return {"ok": True}
    if action == "platform-cpu-attest" and set(data) == {"revision", "evidence"}:
        store.attest_cpu_compatibility(principal, data["revision"], data["evidence"])
        return {"ok": True}
    if action == "platform-gpu-attest" and set(data) == {"revision", "cpu_evidence", "gpu_evidence"}:
        store.attest_gpu_compatibility(principal, data["revision"], data["cpu_evidence"], data["gpu_evidence"])
        return {"ok": True}
    if action == "platform-cpu-history":
        return {"ok": True, **CpuJobs(store).search_history(principal, data)}
    if action == "platform-cpu-submit" and set(data) == {"id", "request_key"}:
        if not cpu_enabled or cpu_runtime is None:
            raise PreviewUnavailable("CPU 작업 실행기가 설정되지 않았습니다.")
        return {"ok": True, "run_id": CpuJobs(store).submit(principal, data["id"], data["request_key"])}
    if action == "platform-cpu-cancel" and set(data) == {"run_id"}:
        if type(data["run_id"]) is not int or data["run_id"] < 1:
            raise ValueError("작업 번호를 확인하세요.")
        CpuJobs(store).cancel(principal, data["run_id"])
        return {"ok": True}
    if action == "platform-cpu-retry" and set(data) == {"run_id"}:
        if not cpu_enabled or cpu_runtime is None:
            raise PreviewUnavailable("CPU 작업 실행기가 설정되지 않았습니다.")
        CpuJobs(store).retry(principal, data["run_id"])
        return {"ok": True}
    if action == "platform-cpu-cleanup" and set(data) == {"run_id", "confirmed"} and data["confirmed"] is True:
        try:
            CpuJobs(store).cleanup(principal, data["run_id"], cpu_runtime)
        except RecoveryUnavailable as exc:
            raise PreviewUnavailable(str(exc)) from exc
        return {"ok": True}
    if action == "platform-cpu-recover" and set(data) == {"run_id"}:
        if role(principal, store.policy) != "admin":
            raise PermissionError("운영진 권한이 필요합니다.")
        if not cpu_enabled or cpu_runtime is None:
            raise PreviewUnavailable("CPU 작업 실행기가 설정되지 않았습니다.")
        try:
            exit_code = CpuJobs(store).recover_exited(principal, data["run_id"], cpu_runtime)
        except BlockingIOError as exc:
            raise PreviewUnavailable("CPU 작업 상태 확인 중입니다. 잠시 후 다시 시도하세요.") from exc
        except RecoveryUnavailable as exc:
            raise PreviewUnavailable(str(exc)) from exc
        return {"ok": True, "exit_code": exit_code}
    if action == "platform-cpu-logs" and set(data) == {"run_id"}:
        run = CpuJobs(store).owned_run(principal, data["run_id"])
        if cpu_runtime is None or not run["container_id"]:
            raise PreviewUnavailable("확인할 수 있는 작업 로그가 없습니다.")
        return {"ok": True, "run_id": run["id"], "logs": cpu_runtime.logs(run)}
    if action == "platform-register" and set(data) == {"spec"}:
        try:
            spec = store.register(principal, data["spec"])
        except sqlite3.IntegrityError as exc:
            raise ValueError("이미 사용 중인 서비스 ID입니다.") from exc
        return {"ok": True, "service": spec}
    if action == "platform-decide" and set(data) == {"id", "approved"}:
        store.decide(principal, data["id"], data["approved"])
        return {"ok": True}
    if action in {"platform-preview-cpu", "platform-preview-web"} and set(data) == {"revision"}:
        revision = data["revision"]
        if type(revision) is not int or revision < 1:
            raise ValueError("올바른 이미지 이력을 선택하세요.")
        with closing(store.connect()) as db:
            row = db.execute("""SELECT r.spec AS revision_spec, r.status AS revision_status, s.id, s.spec AS service_spec,
                                s.status AS service_status, s.owner_uid, s.deleted_at FROM service_revisions r
                                JOIN services s ON s.id=r.service_id WHERE r.id=?""", (revision,)).fetchone()
        if not row or (row["owner_uid"] != principal.uid and role(principal, store.policy) != "admin"):
            raise PermissionError("서비스를 확인할 권한이 없습니다.")
        spec = validate_spec(json.loads(row["revision_spec"]), store.policy)
        if (row["deleted_at"] is not None or row["revision_status"] != "approved" or row["service_status"] != "approved"
                or spec != json.loads(row["service_spec"])):
            raise PreviewUnavailable("현재 승인된 이미지 버전만 미리볼 수 있습니다.")
        if spec["gpu"] or spec["mode"] != ("job" if action == "platform-preview-cpu" else "service"):
            raise PreviewUnavailable("요청한 CPU 실행 방식이 아닙니다.")
        preview = (preview_cpu_job if action == "platform-preview-cpu" else preview_cpu_web)(spec, store.policy, inspector(spec["image"]))
        # The current approval may have changed during the Docker metadata read.
        with closing(store.connect()) as db:
            current = db.execute("SELECT status, spec, deleted_at FROM services WHERE id=?", (row["id"],)).fetchone()
        if not current or current["deleted_at"] is not None or current["status"] != "approved" or json.loads(current["spec"]) != spec:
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
    if action == "platform-update-settings" and set(data) == {"id", "changes"}:
        revision = store.request_spec_update(principal, data["id"], data["changes"])
        return {"ok": True, "revision": revision}
    if action == "platform-decide-image" and set(data) == {"revision", "approved"}:
        store.decide_image_update(principal, data["revision"], data["approved"])
        return {"ok": True}
    raise ValueError("허용되지 않은 요청입니다.")


class Dispatcher:
    """Validate each proxy assertion before opening the protected state database."""

    def __init__(self, path, policy, secret, *, inspector=inspect_local, image_lister=list_local_image_ids, cpu_runtime=None, cpu_enabled=False, discord_oauth=None, gpu_enabled=False, web_stopped=None):
        import threading
        from platform_state import validate_policy
        self.path = path
        self.policy = validate_policy(policy)
        self.secret = secret
        self.inspector = inspector
        self.image_lister = image_lister
        self.discord_oauth = discord_oauth
        self.gpu_enabled = gpu_enabled
        self.gpu_runtime = None
        self.cpu_runtime = cpu_runtime
        self.cpu_enabled = cpu_enabled
        self._store = None
        self._lock = threading.Lock()
        self._cpu_thread = None
        self._cpu_stop = threading.Event()
        self.web_runtime = None
        self.web_stopped = web_stopped
        self.image_worker = None
        self._image_thread = None
        self._gpu_thread = None
        self._gpu_stop = threading.Event()

    def _get_store(self):
        import os
        import stat
        from pathlib import Path
        from platform_state import Store
        with self._lock:
            if self._store is None:
                directory = Path(self.path).parent
                info = directory.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise OSError("State directory is not private")
                db_path = Path(self.path)
                if db_path.is_symlink():
                    raise OSError("State database cannot be a symlink")
                self._store = Store(db_path, self.policy)
            return self._store

    def guard_builtin_gpu(self, action):
        """Called while the same host GPU lock is held; CLI does not call it."""
        import os
        from service_runtime import ControlRefused
        if action not in {"start", "stop", "switch"}:
            raise ControlRefused("GPU 제어 요청을 확인할 수 없습니다.")
        if action != "stop" and self.policy["gpu_jobs"]["enabled"]:
            raise ControlRefused("GPU 사용권 실행기가 활성화되어 있습니다. 사용권 대기열을 이용하세요.")
        if not os.path.lexists(self.path) and not self.policy["gpu_jobs"]["enabled"]:
            return
        try:
            store = self._get_store()
            with closing(store.connect()) as db:
                active = db.execute("""SELECT 1 FROM leases WHERE status IN
                    ('starting','ready','draining','stopping','blocked','recovery_required') LIMIT 1""").fetchone()
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            raise ControlRefused("GPU 사용권 상태를 확인할 수 없습니다.") from exc
        if active:
            raise ControlRefused("GPU 사용권이 활성 상태이거나 복구 대기 중입니다. 사용권을 먼저 확인하세요.")

    def start_cpu_worker(self):
        """Enable only after explicit policy and trusted identity configuration."""
        import logging
        import os
        import threading
        from platform_cpu_jobs import CpuJobs, CpuScheduler
        from platform_cpu_runtime import CpuDockerRuntime
        from platform_member_storage import configured_member_storage
        from platform_identity_lookup import AuthentikMembership, read_api_token
        if not self.policy["cpu_jobs"]["enabled"]:
            return False
        try:
            identity = AuthentikMembership(os.environ.get("PLATFORM_AUTHENTIK_API_ORIGIN", ""), read_api_token(), self.policy)
            storage = configured_member_storage(self.policy)
            runtime = CpuDockerRuntime(self.policy, identity, storage=storage) if storage is not None else CpuDockerRuntime(self.policy, identity)
            scheduler = CpuScheduler(CpuJobs(self._get_store()), runtime)
            scheduler.recover_after_restart()
        except Exception as error:
            logging.getLogger("gnuvil.controller").error("CPU worker unavailable: %s", type(error).__name__)
            return False
        self.cpu_runtime, self.cpu_enabled = runtime, True
        def loop():
            try:
                while not self._cpu_stop.is_set():
                    try:
                        scheduler.tick()
                    except BlockingIOError:
                        # An administrator may be inspecting an exit under the same lock.
                        pass
                    self._cpu_stop.wait(self.policy["cpu_jobs"]["poll_seconds"])
            except Exception as error:
                self.cpu_enabled = False
                logging.getLogger("gnuvil.controller").error("CPU worker stopped: %s", type(error).__name__)
        self._cpu_thread = threading.Thread(target=loop, name="cpu-job-worker", daemon=True)
        self._cpu_thread.start()
        return True

    def start_gpu_worker(self, gpu, gpu_policy, *, project=None, compose=None):
        """Start only with explicit policy, live membership and shared GPU lock."""
        import logging
        import os
        import threading
        from platform_gpu_runtime import GpuDockerRuntime
        from platform_member_storage import configured_member_storage
        from platform_identity_lookup import AuthentikMembership, read_api_token
        from platform_scheduler import Scheduler
        from platform_state import SERVICE_ID
        from service_runtime import ControlRefused
        if not self.policy["gpu_jobs"]["enabled"]:
            return False
        try:
            identity = AuthentikMembership(os.environ.get("PLATFORM_AUTHENTIK_API_ORIGIN", ""), read_api_token(), self.policy)
            store = self._get_store()
            web_services = [value.strip() for value in os.environ.get("PLATFORM_GPU_WEB_SERVICES", "").split(",") if value.strip()]
            if len(web_services) > 100 or any(not SERVICE_ID.fullmatch(value) for value in web_services):
                raise ValueError("Invalid GPU web service allowlist")
            storage = configured_member_storage(self.policy)
            if project and compose:
                from platform_builtin_gpu import BuiltinRuntime
                runtime = BuiltinRuntime(self.policy, identity, store, gpu, gpu_policy, project=project, compose=compose, web_services=web_services, storage=storage)
            elif web_services or storage is not None:
                runtime = GpuDockerRuntime(self.policy, identity, store, gpu, gpu_policy, web_services=web_services, storage=storage)
            else:
                runtime = GpuDockerRuntime(self.policy, identity, store, gpu, gpu_policy)
            scheduler = Scheduler(store, runtime)
        except Exception as error:
            logging.getLogger("gnuvil.controller").error("GPU worker unavailable: %s", type(error).__name__)
            return False
        self.gpu_runtime, self.gpu_enabled = runtime, False
        def loop():
            try:
                while not self._gpu_stop.is_set():
                    try:
                        scheduler.recover_after_restart()
                        break
                    except (BlockingIOError, ControlRefused):
                        self._gpu_stop.wait(self.policy["gpu_jobs"]["poll_seconds"])
                if self._gpu_stop.is_set():
                    return
                self.gpu_enabled = True
                while not self._gpu_stop.is_set():
                    try:
                        scheduler.tick()
                    except (BlockingIOError, ControlRefused):
                        # An administrator may be using the same GPU lock.
                        pass
                    self._gpu_stop.wait(self.policy["gpu_jobs"]["poll_seconds"])
            except Exception as error:
                logging.getLogger("gnuvil.controller").error("GPU worker stopped: %s", type(error).__name__)
            finally:
                self.gpu_enabled = False
        self._gpu_thread = threading.Thread(target=loop, name="gpu-job-worker", daemon=True)
        self._gpu_thread.start()
        return True

    def configure_web_runtime(self):
        import logging
        import os
        from platform_identity_lookup import AuthentikMembership, read_api_token
        from platform_web_runtime import WebRuntime
        if os.environ.get("PLATFORM_MEMBER_WEB") != "1":
            return
        try:
            membership = AuthentikMembership(os.environ.get("PLATFORM_AUTHENTIK_API_ORIGIN", ""), read_api_token(), self.policy)
            from platform_member_storage import configured_member_storage
            storage = configured_member_storage(self.policy)
            runtime = WebRuntime(self._get_store(), membership, storage=storage)
            runtime.recover_after_restart()
            self.web_runtime = runtime
        except Exception as error:
            logging.getLogger("gnuvil.controller").error("Member web runtime unavailable: %s", type(error).__name__)

    def start_image_worker(self):
        import logging
        import os
        import threading
        import time
        from platform_identity_lookup import AuthentikMembership, read_api_token
        from platform_image_download import ImageDownloadWorker
        if os.environ.get("PLATFORM_IMAGE_DOWNLOADS") != "1":
            return False
        log = logging.getLogger("gnuvil.controller")
        try:
            membership = AuthentikMembership(os.environ.get("PLATFORM_AUTHENTIK_API_ORIGIN", ""), read_api_token(), self.policy)
            worker = ImageDownloadWorker(self._get_store(), membership,
                                         containerd_root=os.environ.get("PLATFORM_CONTAINERD_ROOT"))
            worker.recover_after_restart()
        except Exception as error:
            log.error("Image worker unavailable: %s", type(error).__name__)
            return False

        self.image_worker = worker

        def loop():
            while True:
                try:
                    worker.tick()
                except BlockingIOError:
                    pass
                except Exception as error:
                    log.error("Image worker failed: %s", type(error).__name__)
                    self.image_worker = None
                    return
                time.sleep(3)

        self._image_thread = threading.Thread(target=loop, name="image-download-worker", daemon=True)
        self._image_thread.start()
        return True

    def dispatch(self, request):
        from platform_cpu_runtime import RuntimeRefused
        try:
            if not isinstance(request, dict) or set(request) != {"action", "identity", "data"}:
                raise ValueError("Invalid request")
            authenticate(request["identity"], self.secret, self.policy)
            store = self._get_store()
            return handle(store, request, self.secret, inspector=self.inspector, image_lister=self.image_lister,
                          cpu_runtime=self.cpu_runtime, cpu_enabled=self.cpu_enabled, discord_oauth=self.discord_oauth, gpu_enabled=self.gpu_enabled, gpu_runtime=self.gpu_runtime, image_worker=self.image_worker, web_runtime=self.web_runtime, web_stopped=self.web_stopped)
        except PermissionError:
            return {"ok": False, "code": "forbidden", "message": "회원 인증 또는 권한을 확인해 주세요."}
        except PreviewUnavailable as error:
            return {"ok": False, "code": "preview_unavailable", "message": str(error)}
        except DeletionBlocked as error:
            return {"ok": False, "code": "blocked", "message": str(error)}
        except RetryUnavailable as error:
            return {"ok": False, "code": "blocked", "message": str(error)}
        except ImageMismatch as error:
            return {"ok": False, "code": "image_mismatch", "message": str(error)}
        except ImageUnavailable:
            return {"ok": False, "code": "image_unavailable", "message": "로컬 이미지를 확인할 수 없습니다. 이미지가 준비되어 있는지 운영자에게 확인하세요."}
        except DiscordUnavailable:
            return {"ok": False, "code": "discord_unavailable", "message": "Discord 연결을 완료할 수 없습니다. 잠시 후 다시 시도하세요."}
        except GpuQueueUnavailable as error:
            return {"ok": False, "code": "gpu_unavailable", "message": str(error)}
        except (ValueError, TypeError):
            return {"ok": False, "code": "invalid", "message": "입력값 또는 요청을 확인해 주세요."}
        except (OSError, sqlite3.Error, RuntimeRefused):
            return {"ok": False, "code": "unavailable", "message": "등록 정보를 사용할 수 없습니다. 운영자에게 문의하세요."}
