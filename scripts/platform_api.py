"""Controller protocol for GPU service registrations and leases."""

from contextlib import closing, nullcontext
import hmac
import json
import sqlite3

from platform_auth import authenticate
from platform_state import (ApiKeyForbidden, ApiKeyRefused, ApiKeyUnauthorized, DeletionBlocked,
                            ExtensionRefused, IdleGraceRefused, MAX_API_KEYS_PER_MEMBER, ReservationRefused,
                            SERVICE_ID, role, timestamp, utcnow, validate_spec)
from platform_image import ImageMismatch, ImageUnavailable, assess_image, deployment_plan, inspect_local, inspect_registration_image, list_local_image_ids
from platform_discord import DiscordLinks, DiscordUnavailable, delivery_status, notice_text
from platform_gpu_queue import GpuQueue, GpuQueueUnavailable
from platform_update import Mailbox, UpdateRefused, gpu_impact, needs_idle_gpu


GATEWAY_ACTIONS = {"platform-builtin-gpu-access", "platform-web-route"}


def verify_portal_secret(identity, secret):
    if not isinstance(identity, dict) or set(identity) != {"token"}:
        raise PermissionError("인증 정보가 올바르지 않습니다.")
    token = identity["token"]
    if (not isinstance(secret, str) or len(secret) < 32 or not secret.isascii()
            or not isinstance(token, str) or not token.isascii()
            or not hmac.compare_digest(token, secret)):
        raise PermissionError("인증 정보가 올바르지 않습니다.")


class FeatureDisabled(Exception):
    """A request needs a feature the operator has not enabled."""


def catalog_item(row):
    spec = json.loads(row["spec"])
    return {"id": row["id"], "owner_uid": row["owner_uid"], "name": spec["name"],
            "description": spec["description"], "mode": spec["mode"], "gpu": spec["gpu"]}


def catalog_detail(store, principal, service_id, *, gpu_enabled, gpu_runtime):
    from platform_sandbox import RuntimeRefused

    if not isinstance(service_id, str) or not SERVICE_ID.fullmatch(service_id):
        return {"ok": False, "code": "not_found"}
    with closing(store.connect()) as db:
        row = db.execute("SELECT id, owner_uid, spec FROM services WHERE id=? AND status='approved' AND deleted_at IS NULL",
                         (service_id,)).fetchone()
        if not row or not json.loads(row["spec"])["gpu"]:
            return {"ok": False, "code": "not_found"}
        item = catalog_item(row)
        active = db.execute("""SELECT status FROM leases WHERE service_id=?
            AND status IN ('starting','ready','draining','stopping','blocked','recovery_required')""", (service_id,)).fetchone()
        gpu_attested = db.execute("""SELECT 1 FROM gpu_compatibility_checks WHERE revision_id=(
            SELECT max(id) FROM service_revisions WHERE service_id=? AND status='approved' AND spec=?)""",
            (service_id, row["spec"])).fetchone() is not None
    item["can_manage"] = row["owner_uid"] == principal.uid or role(principal, store.policy) == "admin"
    item["lease_status"] = active["status"] if active else None
    gpu_available = gpu_enabled and (item["mode"] == "job" or service_id in getattr(gpu_runtime, "web_services", ()))
    item["can_request_gpu"] = gpu_attested and item["can_manage"] and gpu_available
    if item["mode"] == "service":
        item["access"] = "unavailable"
        if gpu_available and gpu_runtime is not None:
            try:
                gpu_runtime.web_route(principal, service_id)
                item["access"] = "ready"
            except PermissionError:
                item["access"] = "lease_required"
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
            UNION ALL SELECT 'shared', s.name, s.id, a.action, a.actor_uid, a.recorded_at
              FROM shared_audit a JOIN shared_schedules s ON s.id=a.schedule_id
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


def handle(store, request, secret, *, inspector=inspect_local, image_lister=list_local_image_ids, discord_oauth=None, gpu_enabled=False, gpu_runtime=None, image_worker=None, legacy_stopped=None, updater=None):
    if not isinstance(request, dict) or set(request) != {"action", "identity", "data"}:
        raise ValueError("Invalid request")
    from platform_sandbox import RuntimeRefused
    action, data = request["action"], request["data"]
    if not isinstance(action, str) or not isinstance(data, dict):
        raise ValueError("Invalid request")
    if action == "platform-api-key-access":
        verify_portal_secret(request["identity"], secret)
        if set(data) != {"service", "api_key"} or not isinstance(data["service"], str) or not isinstance(data["api_key"], str):
            raise ValueError("Invalid API key access check")
        record = store.authenticate_api_key(data["api_key"])
        authorize_api = getattr(gpu_runtime, "authorize_api_access", None)
        if not gpu_enabled or not callable(authorize_api):
            raise ApiKeyForbidden("GPU 사용권 실행기가 비활성화되어 있습니다.")
        authorize_api(record["owner_uid"], data["service"])
        store.touch_api_key(record["id"], record["last_used_at"])
        return {"ok": True, "uid": record["owner_uid"]}
    gateway = action in GATEWAY_ACTIONS
    principal = authenticate(request["identity"], secret, store.policy, gateway=gateway)
    if gateway and set(data) != {"id"}:
        raise ValueError("Invalid gateway request")
    if action == "platform-api-key-list" and data == {}:
        return {"ok": True, "keys": store.list_api_keys(principal), "max_keys": MAX_API_KEYS_PER_MEMBER}
    if action == "platform-api-key-create" and set(data) in ({"name"}, {"name", "expires_days"}):
        return {"ok": True, "api_key": store.create_api_key(
            principal, data["name"], expires_days=data.get("expires_days", 90))}
    if action == "platform-api-key-revoke" and set(data) == {"id"}:
        store.revoke_api_key(principal, data["id"])
        return {"ok": True}
    if action == "platform-update-status" and data == {}:
        if role(principal, store.policy) != "admin":
            raise PermissionError("운영진 권한이 필요합니다.")
        with closing(store.connect()) as db:
            impact = gpu_impact(db)
        state = updater.read() if updater else {}
        return {"ok": True, "enabled": updater is not None, "impact": impact, "update": state,
                "needs_idle_gpu": {operation: needs_idle_gpu(state.get(key, {}).get("plan", {}))
                                   for operation, key in (("apply", "check"), ("rollback", "rollback"))}}
    if action == "platform-update-request" and set(data) in ({"operation"}, {"operation", "expected"}):
        if role(principal, store.policy) != "admin":
            raise PermissionError("운영진 권한이 필요합니다.")
        if updater is None:
            raise FeatureDisabled("호스트에서 플랫폼 업데이트를 활성화해야 합니다.")
        operation = data["operation"]
        if operation == "check" and set(data) != {"operation"}:
            raise ValueError("Invalid update check")
        def gpu_check():
            with closing(store.connect()) as db:
                return gpu_impact(db)

        updater.submit(operation, principal.uid, data.get("expected"), gpu_check=gpu_check)
        return {"ok": True}
    if action == "platform-builtin-gpu-access" and set(data) == {"id"}:
        authorize = getattr(gpu_runtime, "authorize_access", None)
        if not gpu_enabled or not callable(authorize) or not isinstance(data["id"], str):
            raise PermissionError("GPU 사용권 접근 권한을 확인할 수 없습니다.")
        authorize(principal, data["id"])
        return {"ok": True}
    if action == "platform-web-route" and set(data) == {"id"}:
        # The runtime checks the active lease and its access scope.
        if (not isinstance(data["id"], str) or not getattr(gpu_runtime, "web_route", None)
                or data["id"] not in getattr(gpu_runtime, "web_services", ())):
            raise PermissionError("웹 서비스 접근 권한을 확인할 수 없습니다.")
        if not gpu_enabled:
            raise PermissionError("GPU 사용권 실행기가 비활성화되어 있습니다.")
        return {"ok": True, "upstream": gpu_runtime.web_route(principal, data["id"])}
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
    if action in {"platform-shared-list", "platform-shared-change"}:
        from platform_shared import SharedSchedules
        if role(principal, store.policy) != "admin":
            raise PermissionError
        shared = SharedSchedules(store, gpu_runtime)
        if action == "platform-shared-list" and not data:
            return {"ok": True, "available": gpu_enabled, **shared.snapshot(principal)}
        if action == "platform-shared-change":
            if not gpu_enabled and data.get("action") not in {"pause", "skip"}:
                raise FeatureDisabled("GPU 실행기를 확인하세요.")
            guarded = updater and data.get("action") not in {"pause", "skip", "preview"}
            with updater.reservation_admission() if guarded else nullcontext():
                return {"ok": True, **shared.change(principal, data)}
        raise ValueError("Invalid schedule request")
    if action == "platform-gpu-queue" and data == {}:
        queue = GpuQueue(store, available=gpu_enabled, builtins=getattr(gpu_runtime, "builtins", None),
                         web_services=getattr(gpu_runtime, "web_services", ())).snapshot(principal)
        active = queue["active"]
        if (gpu_enabled and active and active["builtin_key"] == "strata" and active["can_manage"]
                and active["status"] == "ready" and active["has_workload"]
                and active["expires_at"] and active["expires_at"] > timestamp(utcnow())
                and hasattr(gpu_runtime, "q4lp_enabled")):
            try:
                active["q4lp_enabled"] = gpu_runtime.q4lp_enabled()
            except RuntimeRefused:
                active["q4lp_error"] = True
        return {"ok": True, "recovery_available": gpu_runtime is not None, **queue}
    if action == "platform-gpu-q4lp" and set(data) == {"lease_id", "enabled"}:
        if not gpu_enabled or not hasattr(gpu_runtime, "set_q4lp"):
            raise GpuQueueUnavailable("Strata 실행기가 연결되지 않았습니다.")
        try:
            gpu_runtime.set_q4lp(principal, data["lease_id"], data["enabled"])
        except RuntimeRefused as error:
            raise GpuQueueUnavailable(str(error)) from error
        return {"ok": True}
    if action == "platform-gpu-availability" and set(data) == {"day", "minutes"}:
        return {"ok": True, **GpuQueue(store, available=gpu_enabled).availability(principal, data["day"], data["minutes"])}
    if (action in {"platform-gpu-request", "platform-gpu-preview"} and {"id", "minutes"} <= set(data)
            <= {"id", "minutes", "name", "scheduled_at", "duration_mode", "minimum_minutes", "gap", "visibility", "accounts"}
            and ("scheduled_at" not in data or isinstance(data["scheduled_at"], str))):
        queue = GpuQueue(store, available=gpu_enabled, builtins=getattr(gpu_runtime, "builtins", None), web_services=getattr(gpu_runtime, "web_services", ()))
        options = {"scheduled_at": data.get("scheduled_at"), "duration_mode": data.get("duration_mode", "fixed"),
                   "minimum_minutes": data.get("minimum_minutes"), "gap": data.get("gap")}
        if action == "platform-gpu-preview":
            return {"ok": True, **queue.snapshot(principal, preview={"service_id": data["id"], "minutes": data["minutes"], **options})}
        with updater.reservation_admission() if updater and "scheduled_at" in data else nullcontext():
            return {"ok": True, "lease_id": queue.request(
                principal, data["id"], data["minutes"], name=data.get("name"),
                visibility=data.get("visibility", "private"), accounts=data.get("accounts", ""), **options)}
    if action == "platform-gpu-sharing" and set(data) == {"lease_id", "visibility", "accounts"}:
        queue = GpuQueue(store, available=gpu_enabled, web_services=getattr(gpu_runtime, "web_services", ()))
        queue.update_sharing(principal, data["lease_id"], data["visibility"], data["accounts"])
        return {"ok": True}
    if action == "platform-gpu-cancel" and set(data) == {"lease_id"}:
        GpuQueue(store, available=gpu_enabled).cancel(principal, data["lease_id"])
        return {"ok": True}
    if action == "platform-gpu-advance" and set(data) == {"lease_id"}:
        if not gpu_enabled or gpu_runtime is None or gpu_runtime.gpu_idle() is not True:
            raise ReservationRefused("GPU가 비어 있는지 확인할 수 없습니다. 기존 예약은 유지됩니다.")
        with updater.reservation_admission() if updater else nullcontext():
            GpuQueue(store, available=gpu_enabled).advance(principal, data["lease_id"])
        return {"ok": True}
    if action == "platform-gpu-extend" and set(data) - {"units"} == {"lease_id", "expected_extensions"}:
        return {"ok": True, "expires_at": GpuQueue(store, available=gpu_enabled).extend(principal, data["lease_id"], data["expected_extensions"], data.get("units", 1))}
    if action == "platform-gpu-idle-keep" and set(data) == {"lease_id"}:
        return {"ok": True, **GpuQueue(store, available=gpu_enabled).keep(principal, data["lease_id"])}
    if action == "platform-gpu-release" and set(data) == {"lease_id"}:
        GpuQueue(store, available=gpu_enabled).release(principal, data["lease_id"])
        return {"ok": True}
    if action == "platform-gpu-logs" and set(data) == {"lease_id"}:
        lease = GpuQueue(store, available=gpu_enabled).owned(principal, data["lease_id"])
        if gpu_runtime is None:
            raise GpuQueueUnavailable("GPU 작업 로그를 확인할 수 없습니다.")
        return {"ok": True, "lease_id": lease["id"], "logs": gpu_runtime.logs(lease["service_id"], lease["id"])}
    if action == "platform-gpu-log-tail" and {"lease_id"} <= set(data) <= {"lease_id", "after"}:
        lease = GpuQueue(store, available=gpu_enabled).owned(principal, data["lease_id"])
        if gpu_runtime is None:
            raise GpuQueueUnavailable("GPU 작업 로그를 확인할 수 없습니다.")
        after = data.get("after")
        if after is not None and (type(after) is not int or not 0 < after <= 10 ** 16):
            raise ValueError("Invalid cursor")
        try:
            return {"ok": True, "lease_id": lease["id"], **gpu_runtime.tail(lease["service_id"], lease["id"], after)}
        except RuntimeRefused:
            return {"ok": False, "code": "unavailable", "message": "로그를 확인할 수 없습니다."}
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
    if action == "platform-gpu-restart" and set(data) == {"lease_id"}:
        GpuQueue(store, available=gpu_enabled).request_restart(principal, data["lease_id"], gpu_runtime)
        return {"ok": True}
    if action == "platform-gpu-takedown" and set(data) == {"lease_id", "force"}:
        GpuQueue(store, available=gpu_enabled).request_takedown(principal, data["lease_id"], data["force"])
        return {"ok": True}
    if action == "platform-gpu-recover" and set(data) == {"lease_id"}:
        return {"ok": True, "exit_code": GpuQueue(store, available=gpu_enabled).recover(principal, data["lease_id"], gpu_runtime)}
    if action == "platform-discord-status" and data == {}:
        with closing(store.connect()) as db:
            test = db.execute("""SELECT created_at, delivered_at, last_error FROM discord_outbox
                                 WHERE owner_uid=? AND category='test' ORDER BY id DESC LIMIT 1""", (principal.uid,)).fetchone()
            notices = db.execute("""SELECT o.event, o.object_id, o.created_at, o.delivered_at, o.last_error, r.threshold
                                    FROM discord_outbox o LEFT JOIN discord_lease_reminders r ON r.outbox_id=o.id
                                    WHERE o.owner_uid=? AND o.category IN ('lease','service')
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
            raise FeatureDisabled("로컬 이미지 등록이 비활성화되어 있습니다.")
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
        from platform_member_storage import configured_member_storage

        try:
            storage = configured_member_storage(store.policy)
            usage = storage.usage(service_id) if storage is not None else None
            status = "ready" if usage is not None else "unassigned" if storage is not None else "disabled"
        except (OSError, ValueError, RuntimeRefused):
            status, usage = "unavailable", None
        return {"ok": True, "name": json.loads(row["spec"])["name"], "status": status, "usage": usage}
    if action == "platform-catalog" and set(data) == {"id"}:
        return catalog_detail(store, principal, data["id"], gpu_enabled=gpu_enabled, gpu_runtime=gpu_runtime)
    if action == "platform-catalog" and data == {}:
        # Approved service descriptions are visible to members; private specs,
        # environment variables, images, revisions and job details are not.
        with closing(store.connect()) as db:
            rows = db.execute("SELECT id, owner_uid, spec FROM services WHERE status='approved' AND deleted_at IS NULL ORDER BY id LIMIT 501").fetchall()
        items = []
        for row in rows[:500]:
            item = catalog_item(row)
            if not item["gpu"]:
                continue  # Registrations from the retired CPU feature are not offered.
            if len(json.dumps(items + [item], ensure_ascii=False).encode()) > 150000:
                break
            items.append(item)
        return {"ok": True, "services": items, "truncated": len(rows) > 500}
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
                revisions = db.execute("""SELECT id, spec, status, requested_by, created_at, decided_at, decided_by
                                          FROM service_revisions WHERE service_id=? ORDER BY id DESC LIMIT 5""", (row["id"],)).fetchall()
                current = db.execute("""SELECT r.id, c.checked_by AS gpu_checked_by, c.checked_at AS gpu_checked_at,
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
                                    "decided_at": rev["decided_at"], "decided_by": rev["decided_by"]})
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
        result = {"ok": True, "role": actor, "services": services, "truncated": truncated, "deletion_history": deletion_history}
        if actor == "admin":
            result["resource_policy"] = {key: store.policy[key] for key in ("resources", "gpu_jobs", "leases")}
            result["gpu_available"] = gpu_enabled and gpu_runtime is not None
        return result
    if action == "platform-delete-request" and set(data) == {"id", "reason"}:
        return {"ok": True, "request_id": store.request_service_deletion(principal, data["id"], data["reason"])}
    if action == "platform-delete-cancel" and set(data) == {"request_id"}:
        store.cancel_service_deletion(principal, data["request_id"])
        return {"ok": True}
    if action == "platform-delete-decide" and set(data) == {"request_id", "approved"}:
        store.decide_service_deletion(principal, data["request_id"], data["approved"], verify_legacy_stopped=legacy_stopped)
        return {"ok": True}
    if action == "platform-gpu-attest" and set(data) == {"revision", "cpu_evidence", "gpu_evidence"}:
        store.attest_gpu_compatibility(principal, data["revision"], data["cpu_evidence"], data["gpu_evidence"])
        return {"ok": True}
    if action == "platform-register" and set(data) == {"spec"}:
        try:
            spec = store.register(principal, data["spec"])
        except sqlite3.IntegrityError as exc:
            raise ValueError("이미 사용 중인 서비스 ID입니다.") from exc
        return {"ok": True, "service": spec}
    if action == "platform-decide" and set(data) == {"id", "approved"}:
        store.decide(principal, data["id"], data["approved"])
        return {"ok": True}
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

    def __init__(self, path, policy, secret, *, inspector=inspect_local, image_lister=list_local_image_ids, discord_oauth=None, gpu_enabled=False, legacy_stopped=None):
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
        self.gpu_worker_failure = None
        self._store = None
        self._lock = threading.Lock()
        self.legacy_stopped = legacy_stopped
        self.updater = None
        self.image_worker = None
        self.image_worker_failure = None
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

    def guard_idle_stop(self):
        """Idle shutdown never touches a leased or unverifiable GPU workload.

        Called while the shared host GPU lock is held. There is no matching
        start guard: only the lease scheduler starts GPU services for members.
        """
        import os
        from service_runtime import ControlRefused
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
            scheduler = Scheduler(store, runtime, self.updater)
        except Exception as error:
            logging.getLogger("gnuvil.controller").error("GPU worker unavailable: %s", type(error).__name__)
            return False
        self.gpu_runtime, self.gpu_enabled = runtime, False
        self.gpu_worker_failure = None
        log = logging.getLogger("gnuvil.controller")
        def loop():
            try:
                while not self._gpu_stop.is_set():
                    try:
                        scheduler.recover_after_restart()
                        break
                    except (BlockingIOError, ControlRefused):
                        self._gpu_stop.wait(self.policy["gpu_jobs"]["poll_seconds"])
                    except sqlite3.OperationalError as error:
                        log.warning("GPU worker database unavailable during recovery; retrying: %s", error)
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
                    except sqlite3.OperationalError as error:
                        # Slow disk commits can exceed SQLite's busy timeout. Keep
                        # the scheduler alive so it resumes when the database does.
                        log.warning("GPU worker database unavailable; retrying: %s", error)
                    self._gpu_stop.wait(self.policy["gpu_jobs"]["poll_seconds"])
            except Exception as error:
                log.exception("GPU worker stopped unexpectedly: %s", type(error).__name__)
                self.gpu_worker_failure = type(error).__name__
            finally:
                self.gpu_enabled = False
        self._gpu_thread = threading.Thread(target=loop, name="gpu-job-worker", daemon=True)
        self._gpu_thread.start()
        return True

    def start_image_worker(self):
        import logging
        import os
        import threading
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

        self._image_thread = threading.Thread(target=self.run_image_worker, args=(worker,),
                                              name="image-download-worker", daemon=True)
        self._image_thread.start()
        return True

    def run_image_worker(self, worker, stop=None):
        """Poll the download queue until the worker stops.

        Transient errors retry on the next tick. An unexpected error is surfaced as a
        failure so the service restarts and recovery resumes the queued downloads,
        instead of silently leaving them disabled.
        """
        import logging
        import threading
        log = logging.getLogger("gnuvil.controller")
        stop = stop if stop is not None else threading.Event()
        while not stop.is_set():
            try:
                worker.tick()
            except BlockingIOError:
                pass  # Another lock is held; retry on the next tick.
            except sqlite3.OperationalError as error:
                # Slow disk commits can exceed SQLite's busy timeout.
                log.warning("Image worker database unavailable; retrying: %s", error)
            except Exception as error:
                log.exception("Image worker stopped unexpectedly: %s", type(error).__name__)
                self.image_worker = None
                self.image_worker_failure = type(error).__name__
                return
            stop.wait(3)

    def dispatch(self, request):
        from platform_sandbox import RuntimeRefused
        try:
            if not isinstance(request, dict) or set(request) != {"action", "identity", "data"}:
                raise ValueError("Invalid request")
            action = request["action"]
            if not isinstance(action, str):
                raise ValueError("Invalid request")
            if action == "platform-api-key-access":
                verify_portal_secret(request["identity"], self.secret)
            else:
                authenticate(request["identity"], self.secret, self.policy, gateway=action in GATEWAY_ACTIONS)
            store = self._get_store()
            return handle(store, request, self.secret, inspector=self.inspector, image_lister=self.image_lister,
                          discord_oauth=self.discord_oauth, gpu_enabled=self.gpu_enabled, gpu_runtime=self.gpu_runtime,
                          image_worker=self.image_worker, legacy_stopped=self.legacy_stopped, updater=self.updater)
        except ApiKeyUnauthorized as error:
            return {"ok": False, "code": "unauthorized", "message": str(error)}
        except ApiKeyForbidden as error:
            return {"ok": False, "code": "forbidden", "message": str(error)}
        except PermissionError:
            return {"ok": False, "code": "forbidden", "message": "회원 인증 또는 권한을 확인해 주세요."}
        except FeatureDisabled as error:
            return {"ok": False, "code": "disabled", "message": str(error)}
        except DeletionBlocked as error:
            return {"ok": False, "code": "blocked", "message": str(error)}
        except ImageMismatch as error:
            return {"ok": False, "code": "image_mismatch", "message": str(error)}
        except ImageUnavailable:
            return {"ok": False, "code": "image_unavailable", "message": "로컬 이미지를 확인할 수 없습니다. 이미지가 준비되어 있는지 운영자에게 확인하세요."}
        except DiscordUnavailable:
            return {"ok": False, "code": "discord_unavailable", "message": "Discord 연결을 완료할 수 없습니다. 잠시 후 다시 시도하세요."}
        except GpuQueueUnavailable as error:
            return {"ok": False, "code": "gpu_unavailable", "message": str(error)}
        except UpdateRefused as error:
            return {"ok": False, "code": "update_blocked", "message": str(error)}
        except ExtensionRefused as error:
            return {"ok": False, "code": "extension_blocked", "message": str(error)}
        except IdleGraceRefused as error:
            return {"ok": False, "code": "idle_grace_blocked", "message": str(error)}
        except ReservationRefused as error:
            return {"ok": False, "code": "reservation_conflict", "message": str(error)}
        except ApiKeyRefused as error:
            return {"ok": False, "code": "api_key_limit", "message": str(error)}
        except (ValueError, TypeError):
            return {"ok": False, "code": "invalid", "message": "입력값 또는 요청을 확인해 주세요."}
        except (OSError, sqlite3.Error, RuntimeRefused):
            return {"ok": False, "code": "unavailable", "message": "등록 정보를 사용할 수 없습니다. 운영자에게 문의하세요."}
