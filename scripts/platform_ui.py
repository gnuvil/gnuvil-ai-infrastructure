"""Registration and opt-in CPU job portal routes."""

from datetime import datetime, timezone
import hashlib
import hmac
from math import ceil
import os
import re
from pathlib import Path
import secrets
from urllib.parse import parse_qs, urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from identity import proxy_profile_field
from platform_auth import authenticate
from platform_state import SERVICE_ID, role as principal_role, validate_policy, validate_spec
from service_config import load_yaml

POLICY_PATH = Path(__file__).parent / "platform-policy.yaml"
if not POLICY_PATH.exists():
    POLICY_PATH = Path(__file__).resolve().parent.parent / "configs/platform-policy.yaml"
POLICY = validate_policy(load_yaml(POLICY_PATH))
SECRET = os.environ.get("PLATFORM_IDENTITY_TOKEN", "")
PROFILE_ENCODING = os.environ.get("PORTAL_IDENTITY_ENCODING", "raw")
COOKIE = "gnuvil_csrf"
MEMBER_ROUTE_TOKEN = os.environ.get("PORTAL_MEMBER_ROUTE_TOKEN", "")
MEMBER_DOMAIN = os.environ.get("PORTAL_MEMBER_DOMAIN", "")
if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", MEMBER_DOMAIN) or len(MEMBER_DOMAIN) > 200:
    MEMBER_DOMAIN = ""


def nav_state(request):
    """Show privileged navigation only for a verified proxy assertion."""
    names = {"token": "x-platform-identity-token", "uid": "x-authentik-uid", "groups": "x-authentik-groups"}
    values = {key: request.headers.getlist(name) for key, name in names.items()}
    if any(len(value) != 1 for value in values.values()):
        return {"role": None, "uid": None}
    try:
        principal = authenticate({key: value[0] for key, value in values.items()}, SECRET, POLICY)
    except PermissionError:
        return {"role": None, "uid": None}
    name = proxy_profile_field(request.headers, "name", PROFILE_ENCODING)
    username = proxy_profile_field(request.headers, "username", PROFILE_ENCODING)
    email = proxy_profile_field(request.headers, "email", PROFILE_ENCODING).lower()
    avatar_url = ""
    if len(email) <= 254 and re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        digest = hashlib.sha256(email.encode("utf-8")).hexdigest()
        avatar_url = f"https://0.gravatar.com/avatar/{digest}?s=72&d=404&r=g"
    return {"role": principal_role(principal, POLICY), "uid": principal.uid,
            "name": name or username, "username": username, "avatar_url": avatar_url}


def configure(app, controller_request, base, origin, embed_origins=()):
    templates = Jinja2Templates(directory=base / "templates")
    templates.env.globals["nav_state"] = nav_state

    def identity(request):
        header_names = {"token": "x-platform-identity-token", "uid": "x-authentik-uid", "groups": "x-authentik-groups"}
        values = {key: request.headers.getlist(name) for key, name in header_names.items()}
        if any(len(value) != 1 for value in values.values()):
            raise PermissionError("Missing or duplicate identity header")
        assertion = {key: value[0] for key, value in values.items()}
        authenticate(assertion, SECRET, POLICY)
        return assertion

    async def call(request, action, data):
        assertion = identity(request)
        return await controller_request({"action": action, "identity": assertion, "data": data})

    async def page(request, *, message="", review=None, values=None, inspection=None, preview=None, logs=None, gpu_logs=None, status=200, section=None):
        try:
            result = await call(request, "platform-list", {})
        except PermissionError:
            return HTMLResponse("회원 인증 또는 권한을 확인해 주세요.", status_code=403)
        except (OSError, TimeoutError, ValueError):
            return HTMLResponse("등록 정보를 불러올 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return HTMLResponse(result.get("message", "등록 정보를 불러올 수 없습니다."), status_code=403 if result.get("code") == "forbidden" else 503)
        if section is None:
            section = {"/platform/review": "new", "/platform/inspect-image": "detail", "/platform/preview-cpu": "detail", "/platform/preview-web": "detail",
                       "/platform/cpu-submit": "jobs", "/platform/cpu-cancel": "jobs", "/platform/cpu-retry": "jobs", "/platform/cpu-recover": "jobs", "/platform/cpu-logs": "jobs",
                       "/platform/decision": "admin", "/platform/decision-image": "admin", "/platform/cpu-attest": "admin", "/platform/gpu-attest": "admin",
                       "/platform/delete-decide": "admin", "/platform/notification-settings": "settings"}.get(request.url.path, "my")
        if section == "admin" and result["role"] != "admin":
            return HTMLResponse("운영진 권한을 확인해 주세요.", status_code=403)
        filters = {"service": "", "status": "", "from": "", "to": "", "page": 1}
        history_result = None
        gpu_history = None
        gpu_filters = {"gpu_service": "", "gpu_status": "", "gpu_from": "", "gpu_to": "", "gpu_page": 1}
        preferences = None
        discord = None
        gpu_queue = None
        if section == "queue":
            try:
                gpu_queue = await call(request, "platform-gpu-queue", {})
            except (OSError, TimeoutError, ValueError):
                return HTMLResponse("GPU 대기열을 불러올 수 없습니다.", status_code=503)
            if not gpu_queue.get("ok"):
                return HTMLResponse("GPU 대기열을 불러올 수 없습니다.", status_code=503)
        if section == "settings":
            try:
                preference_result = await call(request, "platform-notification-settings", {})
                discord = await call(request, "platform-discord-status", {})
            except (OSError, TimeoutError, ValueError):
                return HTMLResponse("알림 설정을 불러올 수 없습니다.", status_code=503)
            if not preference_result.get("ok"):
                return HTMLResponse("알림 설정을 불러올 수 없습니다.", status_code=503)
            if not discord.get("ok"):
                return HTMLResponse("Discord 연결 상태를 불러올 수 없습니다.", status_code=503)
            preferences = preference_result["preferences"]
        if section == "jobs":
            if request.method == "GET" or request.query_params:
                params = request.query_params
                if set(params) - (set(filters) | set(gpu_filters)) or any(len(params.getlist(key)) != 1 for key in params):
                    return HTMLResponse("검색 조건을 확인해 주세요.", status_code=400)
                try:
                    for key in ("service", "status", "from", "to"):
                        filters[key] = params.get(key, "")
                    raw_page = params.get("page", "1")
                    if not raw_page.isascii() or not raw_page.isdigit() or len(raw_page) > 5:
                        raise ValueError("invalid page")
                    filters["page"] = int(raw_page)
                    raw_gpu_page = params.get("gpu_page", "1")
                    if not raw_gpu_page.isascii() or not raw_gpu_page.isdigit() or len(raw_gpu_page) > 5 or not 1 <= int(raw_gpu_page) <= 10000:
                        raise ValueError("invalid GPU page")
                    gpu_filters["gpu_page"] = int(raw_gpu_page)
                    for key in ("service", "status", "from", "to"):
                        gpu_filters["gpu_" + key] = params.get("gpu_" + key, "")
                except ValueError:
                    return HTMLResponse("검색 조건을 확인해 주세요.", status_code=400)
            try:
                history_result = await call(request, "platform-cpu-history", filters)
                gpu_history = await call(request, "platform-gpu-history", {key.removeprefix("gpu_"): value for key, value in gpu_filters.items()})
            except (OSError, TimeoutError, ValueError):
                return HTMLResponse("작업 이력을 불러올 수 없습니다.", status_code=503)
            if not history_result.get("ok"):
                return HTMLResponse(history_result.get("message", "검색 조건을 확인해 주세요."), status_code=400)
            if not gpu_history.get("ok"):
                return HTMLResponse(gpu_history.get("message", "GPU 작업 이력을 불러올 수 없습니다."), status_code=400 if gpu_history.get("code") == "invalid" else 503)
        csrf = request.cookies.get(COOKIE) or secrets.token_urlsafe(32)
        image_downloads = {}
        if section in {"my", "admin"}:
            try:
                image_downloads = await call(request, "platform-image-download-list", {"own": section == "my"})
            except (OSError, TimeoutError, ValueError):
                pass
        response = templates.TemplateResponse(request=request, name="platform.html", context={
            "services": result["services"], "role": result["role"], "truncated": result.get("truncated", False), "message": message,
            "review": review, "csrf": csrf, "policy": POLICY, "values": values or {}, "inspection": inspection, "execution_preview": preview,
            "cpu_runs": history_result["items"] if history_result is not None else result.get("cpu_runs", []), "cpu_available": result.get("cpu_available", False),
            "run_keys": {service["id"]: secrets.token_urlsafe(24) for service in result["services"]}, "logs": logs, "section": section,
            "requested_gpu_service": request.query_params.get("service", "") if section == "queue" else "",
            "image_downloads": image_downloads, "viewer_uid": nav_state(request)["uid"], "notification_preferences": preferences, "discord": discord, "gpu_queue": gpu_queue, "gpu_logs": gpu_logs,
            "deletion_history": result.get("deletion_history", []),
            "resource_policy": result.get("resource_policy"), "gpu_available": result.get("gpu_available", False),
            "job_filters": filters, "job_history": history_result,
            "gpu_history": gpu_history, "gpu_filters": gpu_filters, "member_domain": MEMBER_DOMAIN, "jobs_query": urlencode({**filters, **gpu_filters}),
            "gpu_prev": "/platform/jobs?" + urlencode({**filters, **gpu_filters, "gpu_page": gpu_filters["gpu_page"] - 1}) if gpu_filters["gpu_page"] > 1 else None,
            "gpu_next": "/platform/jobs?" + urlencode({**filters, **gpu_filters, "gpu_page": gpu_filters["gpu_page"] + 1}) if gpu_history and gpu_history["has_next"] else None,
            "job_prev": "/platform/jobs?" + urlencode({**gpu_filters, **filters, "page": filters["page"] - 1}) if filters["page"] > 1 else None,
            "job_next": "/platform/jobs?" + urlencode({**gpu_filters, **filters, "page": filters["page"] + 1}) if history_result and history_result["has_next"] else None,
        }, status_code=status)
        response.headers["X-Portal-Page"] = {"my": "/platform", "new": "/platform/new", "jobs": "/platform/jobs",
                                                "admin": "/platform/admin", "queue": "/platform/queue", "settings": "/platform/settings",
                                                "detail": "/platform"}[section]
        if embed_origins:
            response.set_cookie(COOKIE, csrf, httponly=True, secure=True, samesite="none", path="/")
            prefix = f"{COOKIE}=".encode()
            response.raw_headers = [(key, value + b"; Partitioned" if key == b"set-cookie" and value.startswith(prefix) else value)
                                    for key, value in response.raw_headers]
        else:
            response.set_cookie(COOKIE, csrf, httponly=True, secure=origin.startswith("https:"), samesite="strict", path="/")
        return response

    async def form(request):
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > 4096:
                raise ValueError("입력값이 너무 큽니다.")
        if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
            raise ValueError("입력 형식이 올바르지 않습니다.")
        parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True, max_num_fields=32)
        if any(len(values) != 1 for values in parsed.values()):
            raise ValueError("중복 입력은 허용되지 않습니다.")
        return {key: values[0] for key, values in parsed.items()}

    def web_access_from_form(fields):
        return {"scope": fields["access_scope"],
                "entries": [line.strip() for line in fields["access_entries"].splitlines() if line.strip()]}

    def spec_from_form(values):
        allowed = {"id", "name", "description", "image", "mode", "gpu", "port", "cpus", "memory_mib", "pids", "access_scope", "access_entries"}
        if set(values) - allowed:
            raise ValueError("지원하지 않는 설정입니다.")
        def number(value, label):
            try:
                return int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{label}: 숫자를 입력하세요.") from exc
        mode = values.get("mode")
        if values.get("gpu") not in {"yes", "no"}:
            raise ValueError("GPU 사용 여부를 선택하세요.")
        spec = {"id": values.get("id") or "service-" + secrets.token_hex(6),
                "name": values.get("name"), "description": values.get("description", ""),
                "image": values.get("image"), "mode": mode, "gpu": values["gpu"] == "yes",
                "port": number(values["port"], "포트") if mode == "service" and values.get("port") else None}
        for field in ("cpus", "memory_mib", "pids"):
            if values.get(field):
                spec[field] = number(values[field], field)
        if {"access_scope", "access_entries"} & values.keys():
            if not {"access_scope", "access_entries"} <= values.keys():
                raise ValueError("웹 서비스 접근 범위를 확인하세요.")
            access = web_access_from_form(values)
            if access != {"scope": "members", "entries": []}:
                spec["web_access"] = access
        return validate_spec(spec, POLICY)

    @app.get("/platform", response_class=HTMLResponse)
    async def platform_page(request: Request):
        return await page(request)

    @app.get("/platform/new", response_class=HTMLResponse)
    async def platform_new(request: Request):
        return await page(request, section="new")

    @app.get("/platform/local-images")
    async def platform_local_images(request: Request):
        try:
            result = await call(request, "platform-local-images", {})
        except PermissionError:
            return JSONResponse({"ok": False, "message": "회원 인증 또는 권한을 확인해 주세요."}, status_code=403)
        except (OSError, TimeoutError, ValueError):
            return JSONResponse({"ok": False, "message": "로컬 이미지 목록을 불러올 수 없습니다."}, status_code=503)
        response = JSONResponse(result, status_code=200 if result.get("ok") else 503)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/platform/registration-image")
    async def platform_registration_image(request: Request):
        headers = {"Cache-Control": "no-store"}
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"image"}:
                raise ValueError("이미지 ID를 확인하세요.")
            result = await call(request, "platform-registration-image", fields)
        except PermissionError:
            return JSONResponse({"ok": False, "message": "회원 인증을 확인하세요."}, status_code=403, headers=headers)
        except (ValueError, UnicodeError):
            return JSONResponse({"ok": False, "message": "이미지 ID를 확인하세요."}, status_code=400, headers=headers)
        except (OSError, TimeoutError):
            return JSONResponse({"ok": False, "message": "이미지 정보를 불러올 수 없습니다."}, status_code=503, headers=headers)
        return JSONResponse(result, status_code=200 if result.get("ok") else 400, headers=headers)

    @app.get("/platform/storage/{service_id}", response_class=HTMLResponse)
    async def platform_storage_status(request: Request, service_id: str):
        try:
            result = await call(request, "platform-storage-status", {"id": service_id})
        except PermissionError:
            return HTMLResponse("서비스 저장소를 조회할 권한이 없습니다.", status_code=403)
        except (OSError, TimeoutError, ValueError):
            result = {}
        if not result.get("ok"):
            return HTMLResponse("서비스 저장소를 불러올 수 없습니다.", status_code=403 if result.get("code") == "forbidden" else 503)
        return templates.TemplateResponse(request=request, name="member_storage.html",
            context={"storage": result, "back_url": "/platform/admin" if nav_state(request)["role"] == "admin" else "/platform"})

    @app.get("/platform/jobs", response_class=HTMLResponse)
    async def platform_jobs(request: Request):
        return await page(request, section="jobs")

    @app.get("/platform/admin", response_class=HTMLResponse)
    async def platform_admin(request: Request):
        return await page(request, section="admin")

    @app.get("/platform/admin/audit", response_class=HTMLResponse)
    async def platform_admin_audit(request: Request):
        try:
            result = await call(request, "platform-admin-audit", {})
        except PermissionError:
            return HTMLResponse("운영진 권한이 필요합니다.", status_code=403)
        except (OSError, TimeoutError, ValueError):
            result = {}
        if not result.get("ok"):
            if result.get("code") == "forbidden":
                return HTMLResponse("운영진 권한이 필요합니다.", status_code=403)
            return HTMLResponse("감사 이력을 불러올 수 없습니다.", status_code=503)
        return templates.TemplateResponse(request=request, name="platform_audit.html",
                                          context={"items": result["items"]})

    @app.get("/platform/queue-summary", response_class=HTMLResponse)
    async def platform_queue_summary(request: Request):
        try:
            result = await call(request, "platform-gpu-queue", {})
        except PermissionError:
            return HTMLResponse("회원 인증 또는 권한을 확인해 주세요.", status_code=403)
        except (OSError, TimeoutError, ValueError):
            result = {}
        minutes = None
        active = result.get("active")
        if active and result.get("available") and active["status"] == "ready" and active.get("expires_at"):
            expiry = datetime.fromisoformat(active["expires_at"])
            minutes = max(0, ceil((expiry - datetime.now(timezone.utc)).total_seconds() / 60))
        return templates.TemplateResponse(request=request, name="gpu_queue_summary.html",
            context={"queue_summary": result, "minutes_remaining": minutes})

    @app.get("/platform/queue", response_class=HTMLResponse)
    async def platform_queue(request: Request):
        target = request.query_params.getlist("service")
        if target and (len(target) != 1 or not SERVICE_ID.fullmatch(target[0].removeprefix("builtin:"))):
            return HTMLResponse("GPU 서비스 선택을 확인하세요.", status_code=400)
        return await page(request, section="queue")

    @app.post("/platform/gpu-request", response_class=HTMLResponse)
    @app.post("/platform/gpu-cancel", response_class=HTMLResponse)
    @app.post("/platform/gpu-extend", response_class=HTMLResponse)
    @app.post("/platform/gpu-release", response_class=HTMLResponse)
    @app.post("/platform/gpu-recover", response_class=HTMLResponse)
    @app.post("/platform/gpu-recover-absent", response_class=HTMLResponse)
    async def platform_gpu_action(request: Request):
        try:
            identity(request)
            fields = await form(request)
            action = request.url.path.rsplit('/', 1)[-1]
            if action == "gpu-request" and set(fields) == {"id", "minutes"}:
                value = fields["minutes"]
                if not value.isascii() or not value.isdigit() or len(value) > 4:
                    raise ValueError("사용 시간을 확인하세요.")
                data = {"id": fields["id"], "minutes": int(value)}
            elif action == "gpu-recover-absent" and set(fields) == {"lease_id", "confirm"} and fields["confirm"] == "yes":
                if not re.fullmatch(r"[1-9][0-9]{0,17}", fields["lease_id"]):
                    raise ValueError("사용권 번호를 확인하세요.")
                data = {"lease_id": int(fields["lease_id"]), "confirmed": True}
            elif action in {"gpu-cancel", "gpu-extend", "gpu-release", "gpu-recover"}:
                required = {"lease_id", "expected_extensions"} if action == "gpu-extend" else {"lease_id"}
                if set(fields) != required:
                    raise ValueError("요청을 확인하세요.")
                value = fields["lease_id"]
                if not value.isascii() or not value.isdigit() or len(value) > 18 or int(value) < 1:
                    raise ValueError("사용권 번호를 확인하세요.")
                data = {"lease_id": int(value)}
                if action == "gpu-extend":
                    count = fields["expected_extensions"]
                    if not re.fullmatch(r"[0-9]{1,3}", count):
                        raise ValueError("연장 횟수를 확인하세요.")
                    data["expected_extensions"] = int(count)
            else:
                raise ValueError("요청을 확인하세요.")
            result = await call(request, "platform-" + action, data)
        except PermissionError:
            return HTMLResponse("사용권을 관리할 권한이 없습니다.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, section="queue", message="사용권 요청을 확인하세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("사용권 요청 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, section="queue", message=result.get("message", "사용권 요청을 처리할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        messages = {"gpu-request": "GPU 사용권을 대기열에 등록했습니다.", "gpu-cancel": "대기 요청을 취소했습니다.",
                    "gpu-extend": "사용권을 연장했습니다.", "gpu-release": "반환을 요청했습니다. 현재 작업이 안전하게 마칠 때까지 기다립니다.",
                    "gpu-recover": "작업 종료와 GPU 반환을 확인하고 복구했습니다.",
                    "gpu-recover-absent": "관련 컨테이너가 없고 GPU가 유휴 상태임을 확인해 대기열을 재개했습니다."}
        return await page(request, section="queue", message=messages[action])

    @app.post("/platform/gpu-cleanup", response_class=HTMLResponse)
    async def platform_gpu_cleanup(request: Request):
        try:
            identity(request)
            fields = await form(request)
            lease_id = fields.get("lease_id", "")
            if set(fields) != {"lease_id", "confirm"} or fields["confirm"] != "yes" or not re.fullmatch(r"[1-9][0-9]{0,17}", lease_id):
                raise ValueError("Invalid cleanup request")
            result = await call(request, "platform-gpu-cleanup", {"lease_id": int(lease_id), "confirmed": True})
        except PermissionError:
            return HTMLResponse("운영진 권한을 확인하세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, section="jobs", message="정리 요청을 확인하세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("정리 결과를 확인할 수 없습니다. 작업 이력을 새로고침하세요.", status_code=503)
        return await page(request, section="jobs", message="종료된 컨테이너 정리를 확인했습니다." if result.get("ok")
                          else result.get("message", "컨테이너 정리에 실패했습니다."),
                          status=200 if result.get("ok") else 403 if result.get("code") == "forbidden" else 400)

    @app.post("/platform/gpu-logs", response_class=HTMLResponse)
    async def platform_gpu_logs(request: Request):
        try:
            identity(request)
            fields = await form(request)
            value = fields.get("lease_id", "")
            section = fields.get("section", "queue")
            if set(fields) - {"lease_id", "section"} or "lease_id" not in fields or section not in {"queue", "jobs"} or not value.isascii() or not value.isdigit() or len(value) > 18 or int(value) < 1:
                raise ValueError("Invalid lease")
            result = await call(request, "platform-gpu-logs", {"lease_id": int(value)})
        except PermissionError:
            return HTMLResponse("작업 로그 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, section="queue", message="사용권 번호를 확인하세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("GPU 작업 로그를 불러올 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, section=section, message=result.get("message", "로그를 확인할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, section=section, gpu_logs=result)

    @app.get("/platform/settings", response_class=HTMLResponse)
    async def platform_settings(request: Request):
        message = ""
        if request.query_params.get("discord") == "restart":
            message = "Discord 연결을 완료하지 못했습니다. 여기서 다시 시작하세요."
        return await page(request, section="settings", message=message)

    @app.post("/platform/notification-settings", response_class=HTMLResponse)
    async def platform_notification_settings(request: Request):
        try:
            identity(request)
            fields = await form(request)
            keys = {"job_events", "lease_events", "service_events"}
            if set(fields) - keys or any(value != "yes" for value in fields.values()):
                raise ValueError("알림 설정을 확인하세요.")
            result = await call(request, "platform-notification-update", {key: key in fields for key in keys})
        except PermissionError:
            return HTMLResponse("회원 인증 또는 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, section="settings", message="알림 설정을 확인하세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("알림 설정을 저장할 수 없습니다.", status_code=503)
        return await page(request, section="settings", message="알림 설정을 저장했습니다. Bot이 실행 중이어야 알림이 전송됩니다." if result.get("ok") else "알림 설정을 저장할 수 없습니다.", status=200 if result.get("ok") else 400)

    @app.post("/platform/notification-test", response_class=HTMLResponse)
    async def platform_notification_test(request: Request):
        try:
            identity(request)
            if await form(request) != {"request": "1"}:
                raise ValueError("Invalid request")
            result = await call(request, "platform-notification-test", {})
        except PermissionError:
            return HTMLResponse("회원 인증 또는 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, section="settings", message="알림 요청을 확인하세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("알림 요청 결과를 확인할 수 없습니다.", status_code=503)
        return await page(request, section="settings", message="테스트 알림을 대기열에 등록했습니다. Bot이 실행 중이어야 전송됩니다." if result.get("ok") else result.get("message", "알림 요청을 처리할 수 없습니다."), status=200 if result.get("ok") else 400)

    @app.post("/platform/discord/begin")
    async def discord_begin(request: Request):
        try:
            identity(request)
            if await form(request):
                raise ValueError("Invalid request")
            result = await call(request, "platform-discord-begin", {})
        except PermissionError:
            return JSONResponse({"ok": False, "message": "회원 인증을 확인하세요."}, status_code=403)
        except (ValueError, UnicodeError, OSError, TimeoutError):
            return JSONResponse({"ok": False, "message": "Discord 연결을 시작할 수 없습니다."}, status_code=503)
        if not result.get("ok"):
            return JSONResponse({"ok": False, "message": result.get("message", "Discord 연결을 시작할 수 없습니다.")}, status_code=503)
        response = JSONResponse({"ok": True, "url": result["url"]})
        response.set_cookie("gnuvil_discord", result["browser"], max_age=600, httponly=True, secure=True, samesite="lax", path="/platform/discord/callback")
        return response

    @app.get("/platform/discord/callback")
    async def discord_callback(request: Request):
        try:
            identity(request)
            params = request.query_params
            if set(params) != {"state", "code", "iss"} or any(len(params.getlist(key)) != 1 for key in params):
                raise ValueError("Invalid callback")
            result = await call(request, "platform-discord-finish", {"state": params["state"], "code": params["code"],
                                "issuer": params["iss"], "browser": request.cookies.get("gnuvil_discord", "")})
            if not result.get("ok"):
                raise ValueError("Discord connection failed")
        except (PermissionError, ValueError, OSError, TimeoutError):
            response = RedirectResponse("/platform/settings?discord=restart", status_code=303)
        else:
            response = RedirectResponse("/platform/settings", status_code=303)
        response.delete_cookie("gnuvil_discord", path="/platform/discord/callback", secure=True, httponly=True, samesite="lax")
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/platform/discord/unlink")
    async def discord_unlink(request: Request):
        try:
            identity(request)
            if await form(request):
                raise ValueError("Invalid request")
            result = await call(request, "platform-discord-unlink", {})
        except PermissionError:
            return HTMLResponse("회원 인증을 확인하세요.", status_code=403)
        except (ValueError, UnicodeError, OSError, TimeoutError):
            return HTMLResponse("Discord 연결을 해제할 수 없습니다.", status_code=503)
        return await page(request, section="settings", message="Discord 연결을 해제했습니다." if result.get("ok") else "Discord 연결을 해제할 수 없습니다.", status=200 if result.get("ok") else 400)

    @app.post("/platform/review", response_class=HTMLResponse)
    async def platform_review(request: Request):
        values = {}
        try:
            identity(request)
            values = await form(request)
            edit = values.pop("edit", None)
            if edit not in {None, "yes"}:
                raise ValueError("등록 화면의 동작을 확인해 주세요.")
            spec = spec_from_form(values)
        except PermissionError:
            return HTMLResponse("회원 인증 또는 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError) as exc:
            return await page(request, message=str(exc), values=values, status=400)
        if edit == "yes":
            return await page(request, values=values)
        return await page(request, review=spec)

    @app.post("/platform/register", response_class=HTMLResponse)
    async def platform_register(request: Request):
        try:
            identity(request)
            spec = spec_from_form(await form(request))
            result = await call(request, "platform-register", {"spec": spec})
        except PermissionError:
            return HTMLResponse("회원 인증 또는 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="입력값을 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("등록 요청 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, section="new", review=spec,
                              message=result.get("message", "등록 요청을 처리할 수 없습니다."), status=400)
        return await page(request, message="등록 요청을 보냈습니다. 관리자가 승인할 때까지 기다려 주세요.")

    @app.post("/platform/cpu-attest", response_class=HTMLResponse)
    async def platform_cpu_attest(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"revision", "evidence"}:
                raise ValueError("Invalid verification")
            result = await call(request, "platform-cpu-attest", {"revision": int(fields["revision"]), "evidence": fields["evidence"]})
        except PermissionError:
            return HTMLResponse("운영진 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="CPU 호환성 확인 근거를 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("검증 기록 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "검증을 기록할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, message="관리자의 CPU 호환성 검증 근거를 기록했습니다.")

    @app.post("/platform/gpu-attest", response_class=HTMLResponse)
    async def platform_gpu_attest(request: Request):
        try:
            identity(request)
            fields = await form(request)
            number = fields.get("revision", "")
            if set(fields) != {"revision", "cpu_evidence", "gpu_evidence"} or not number.isascii() or not number.isdigit() or len(number) > 18 or int(number) < 1:
                raise ValueError("Invalid verification")
            result = await call(request, "platform-gpu-attest", {"revision": int(number), "cpu_evidence": fields["cpu_evidence"], "gpu_evidence": fields["gpu_evidence"]})
        except PermissionError:
            return HTMLResponse("운영진 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="GPU 호환성 확인 근거를 확인해 주세요.", status=400, section="admin")
        except (OSError, TimeoutError):
            return HTMLResponse("검증 기록 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "검증을 기록할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400, section="admin")
        return await page(request, message="관리자의 CPU 및 V100 호환성 검증 근거를 기록했습니다.", section="admin")

    @app.post("/platform/delete-request", response_class=HTMLResponse)
    async def platform_delete_request(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"id", "reason"}:
                raise ValueError("Invalid request")
            result = await call(request, "platform-delete-request", fields)
        except PermissionError:
            return HTMLResponse("서비스 관리 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="삭제 요청을 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("삭제 요청 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "삭제 요청을 처리할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, message="삭제 요청을 접수했습니다. 운영진 검토 전에는 서비스가 유지됩니다.")

    @app.post("/platform/delete-cancel", response_class=HTMLResponse)
    async def platform_delete_cancel(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"request_id"}:
                raise ValueError("Invalid request")
            result = await call(request, "platform-delete-cancel", {"request_id": int(fields["request_id"])})
        except PermissionError:
            return HTMLResponse("삭제 요청 관리 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="삭제 요청을 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("취소 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "요청을 취소할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, message="삭제 요청을 취소했습니다.")

    @app.post("/platform/delete-decide", response_class=HTMLResponse)
    async def platform_delete_decide(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"request_id", "decision"} or fields["decision"] not in {"approve", "reject"}:
                raise ValueError("Invalid decision")
            result = await call(request, "platform-delete-decide", {"request_id": int(fields["request_id"]), "approved": fields["decision"] == "approve"})
        except PermissionError:
            return HTMLResponse("운영진 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="삭제 승인 요청을 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("삭제 승인 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "삭제 요청을 처리할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, message="삭제 요청의 처리 결과를 기록했습니다. 데이터와 컨테이너는 자동 삭제하지 않습니다.")

    @app.post("/platform/cpu-submit", response_class=HTMLResponse)
    async def platform_cpu_submit(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"id", "request_key"}:
                raise ValueError("Invalid job")
            result = await call(request, "platform-cpu-submit", fields)
        except PermissionError:
            return HTMLResponse("작업 요청 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="작업 요청을 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("요청 결과를 확인할 수 없습니다. 작업 이력을 확인한 뒤 다시 시도하세요.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "작업을 요청할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, message="CPU 작업 요청을 접수했습니다. 아래 작업 이력에서 진행 상태를 확인하세요.")

    @app.post("/platform/cpu-cancel", response_class=HTMLResponse)
    async def platform_cpu_cancel(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"run_id"}:
                raise ValueError("Invalid job")
            result = await call(request, "platform-cpu-cancel", {"run_id": int(fields["run_id"])})
        except PermissionError:
            return HTMLResponse("작업 관리 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="작업 번호를 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("취소 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "작업을 취소할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, message="대기 중인 CPU 작업을 취소했습니다.")

    @app.post("/platform/cpu-cleanup", response_class=HTMLResponse)
    async def platform_cpu_cleanup(request: Request):
        try:
            identity(request)
            fields = await form(request)
            run_id = fields.get("run_id", "")
            if set(fields) != {"run_id", "confirm"} or fields["confirm"] != "yes" or not re.fullmatch(r"[1-9][0-9]{0,17}", run_id):
                raise ValueError("Invalid cleanup request")
            result = await call(request, "platform-cpu-cleanup", {"run_id": int(run_id), "confirmed": True})
        except PermissionError:
            return HTMLResponse("운영진 권한을 확인하세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, section="jobs", message="정리 요청을 확인하세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("정리 결과를 확인할 수 없습니다. 작업 이력을 새로고침하세요.", status_code=503)
        return await page(request, section="jobs", message="종료된 CPU 컨테이너를 정리했습니다." if result.get("ok")
                          else result.get("message", "컨테이너 정리에 실패했습니다."),
                          status=200 if result.get("ok") else 403 if result.get("code") == "forbidden" else 400)

    @app.post("/platform/cpu-recover", response_class=HTMLResponse)
    async def platform_cpu_recover(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"run_id"}:
                raise ValueError("Invalid job")
            result = await call(request, "platform-cpu-recover", {"run_id": int(fields["run_id"])})
        except PermissionError:
            return HTMLResponse("운영진 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="작업 번호를 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("복구 결과를 확인할 수 없습니다. 작업 이력을 확인하세요.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "복구할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, message="종료된 컨테이너를 확인하고 CPU 작업 이력을 복구했습니다.")

    @app.post("/platform/cpu-retry", response_class=HTMLResponse)
    async def platform_cpu_retry(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"run_id"}:
                raise ValueError("Invalid job")
            result = await call(request, "platform-cpu-retry", {"run_id": int(fields["run_id"])})
        except PermissionError:
            return HTMLResponse("작업 관리 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="작업 번호를 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("재시도 요청 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "작업을 재시도할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, message="작업을 다시 대기열에 넣었습니다. 실행 직전에 회원 권한과 자원을 다시 확인합니다.")

    @app.post("/platform/cpu-logs", response_class=HTMLResponse)
    async def platform_cpu_logs(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"run_id"}:
                raise ValueError("Invalid job")
            result = await call(request, "platform-cpu-logs", {"run_id": int(fields["run_id"])})
        except PermissionError:
            return HTMLResponse("작업 로그 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="작업 번호를 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("작업 로그를 불러올 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "작업 로그를 확인할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, logs=result)

    @app.post("/platform/preview-web", response_class=HTMLResponse)
    @app.post("/platform/preview-cpu", response_class=HTMLResponse)
    async def platform_preview_cpu(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"revision"}:
                raise ValueError("Invalid revision")
            action = "platform-preview-web" if request.url.path.endswith("preview-web") else "platform-preview-cpu"
            result = await call(request, action, {"revision": int(fields["revision"])})
        except PermissionError:
            return HTMLResponse("서비스 조회 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="이미지 이력을 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("실행 구성 미리보기를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "실행 구성을 확인할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, preview=result["preview"])

    def gateway_service(request):
        tokens = request.headers.getlist("x-member-route-token")
        if len(MEMBER_ROUTE_TOKEN) < 32 or len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode(), MEMBER_ROUTE_TOKEN.encode()):
            raise PermissionError("Invalid gateway token")
        ids = request.headers.getlist("x-member-service")
        if len(ids) != 1 or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", ids[0]):
            raise PermissionError("Invalid service ID")
        return ids[0]

    @app.get("/internal/builtin-gpu-access", include_in_schema=False)
    async def builtin_gpu_access(request: Request):
        try:
            service = gateway_service(request)
            result = await call(request, "platform-builtin-gpu-access", {"id": service})
        except (PermissionError, OSError, TimeoutError, ValueError):
            return Response(status_code=403)
        return Response(status_code=204 if result.get("ok") else 403, headers={"Cache-Control": "no-store"})

    @app.get("/internal/member-web-route", include_in_schema=False)
    async def member_web_route(request: Request):
        try:
            result = await call(request, "platform-web-route", {"id": gateway_service(request)})
        except (PermissionError, OSError, TimeoutError, ValueError):
            return Response(status_code=403)
        upstream = result.get("upstream")
        if not result.get("ok") or not isinstance(upstream, str) or not re.fullmatch(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}:[0-9]{1,5}", upstream):
            return Response(status_code=403)
        return Response(status_code=204, headers={"X-Gnuvil-Upstream": upstream, "Cache-Control": "no-store"})

    def web_page(request, service_id, result, *, logs=None, status=200):
        csrf = request.cookies.get(COOKIE) or secrets.token_urlsafe(32)
        response = templates.TemplateResponse(request=request, name="member_web.html",
            context={"service_id": service_id, "result": result, "logs": logs, "csrf": csrf, "member_domain": MEMBER_DOMAIN}, status_code=status)
        response.set_cookie(COOKIE, csrf, httponly=True, secure=origin.startswith("https:"),
                            samesite="none" if embed_origins else "strict", path="/")
        if embed_origins:
            prefix = f"{COOKIE}=".encode()
            response.raw_headers = [(key, value + b"; Partitioned" if key == b"set-cookie" and value.startswith(prefix) else value)
                                    for key, value in response.raw_headers]
        return response

    @app.get("/platform/member-web/{service_id}", response_class=HTMLResponse)
    async def platform_member_web(request: Request, service_id: str, logs: bool = False):
        try:
            result = await call(request, "platform-web-status", {"id": service_id})
            if result.get("code") == "forbidden":
                return HTMLResponse("서비스 관리 권한을 확인하세요.", status_code=403)
            output = None
            if logs and result.get("ok"):
                log_result = await call(request, "platform-web-logs", {"id": service_id})
                output = log_result.get("logs", log_result.get("message", "로그를 확인할 수 없습니다."))
            return web_page(request, service_id, result, logs=output)
        except PermissionError:
            return HTMLResponse("회원 인증 또는 권한을 확인하세요.", status_code=403)
        except (OSError, TimeoutError, ValueError):
            return HTMLResponse("서비스 상태를 확인할 수 없습니다.", status_code=503)

    @app.post("/platform/member-web/{service_id}", response_class=HTMLResponse)
    async def platform_member_web_control(request: Request, service_id: str):
        try:
            fields = await form(request)
            action = fields.get("action")
            payload = {"id": service_id}
            if action == "replace" and set(fields) == {"action", "revision"}:
                payload["revision"] = int(fields["revision"])
            elif action not in {"start", "stop"} or set(fields) != {"action"}:
                raise ValueError("Invalid web service action")
            result = await call(request, "platform-web-" + action, payload)
            if not result.get("ok"):
                return web_page(request, service_id, result, status=403 if result.get("code") == "forbidden" else 400)
            return RedirectResponse("/platform/member-web/" + service_id, status_code=303)
        except PermissionError:
            return HTMLResponse("회원 인증 또는 권한을 확인하세요.", status_code=403)
        except (OSError, TimeoutError, ValueError):
            return HTMLResponse("서비스 요청을 처리할 수 없습니다.", status_code=400)

    @app.post("/platform/image-download/{operation}", response_class=HTMLResponse)
    async def platform_image_download(request: Request, operation: str):
        section = "admin" if operation == "clear" else "my"
        try:
            identity(request)
            fields = await form(request)
            if operation == "request" and set(fields) == {"revision"}:
                payload = {"revision": int(fields["revision"])}
            elif operation == "clear" and set(fields) == {"id", "confirmed"} and fields["confirmed"] == "yes":
                payload = {"id": int(fields["id"]), "confirmed": True}
            else:
                raise ValueError("Invalid download request")
            result = await call(request, "platform-image-download-" + operation, payload)
        except PermissionError:
            return HTMLResponse("이미지 관리 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, section=section, message="이미지 다운로드 요청을 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("이미지 다운로드 요청 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, section=section, message=result.get("message", "요청을 처리할 수 없습니다."),
                              status=403 if result.get("code") == "forbidden" else 400)
        target = "/platform/admin" if operation == "clear" else "/platform"
        return RedirectResponse(target, status_code=303)

    @app.post("/platform/inspect-image", response_class=HTMLResponse)
    async def platform_inspect_image(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"revision"}:
                raise ValueError("Invalid revision")
            result = await call(request, "platform-inspect-image", {"revision": int(fields["revision"])})
        except PermissionError:
            return HTMLResponse("이미지 조회 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="이미지 이력을 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("이미지 검사 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "이미지를 확인할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, inspection=result)

    @app.post("/platform/update-image", response_class=HTMLResponse)
    async def platform_update_image(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"id", "image"}:
                raise ValueError("Invalid update")
            result = await call(request, "platform-update-image", fields)
        except PermissionError:
            return HTMLResponse("서비스 관리 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="이미지 변경 요청을 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("이미지 변경 요청 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "변경 요청을 처리할 수 없습니다."), status=400)
        return await page(request, message="이미지 변경을 요청했습니다. 관리자 승인 전까지 기존 승인 버전이 유지됩니다.")

    @app.post("/platform/decision-image", response_class=HTMLResponse)
    async def platform_decision_image(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"revision", "decision"} or fields["decision"] not in {"approve", "reject"}:
                raise ValueError("Invalid decision")
            revision = int(fields["revision"])
            result = await call(request, "platform-decide-image", {"revision": revision, "approved": fields["decision"] == "approve"})
        except PermissionError:
            return HTMLResponse("관리자 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="승인 요청을 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("승인 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "요청을 처리할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, message="변경 요청의 승인 상태를 기록했습니다. 실제 배포는 이루어지지 않았습니다.")

    @app.post("/platform/update-settings", response_class=HTMLResponse)
    async def platform_update_settings(request: Request):
        try:
            identity(request)
            fields = await form(request)
            base_fields = {"id", "name", "description", "cpus", "memory_mib", "pids", "environment"}
            access_fields = {"access_scope", "access_entries"}
            if set(fields) not in (base_fields, base_fields | access_fields):
                raise ValueError("Invalid settings")
            environment = {}
            for line in fields["environment"].splitlines():
                if not line.strip():
                    continue
                name, separator, value = line.partition("=")
                name = name.strip()
                if not separator or name in environment:
                    raise ValueError("Invalid environment")
                environment[name] = value
            changes = {"name": fields["name"], "description": fields["description"],
                       "cpus": int(fields["cpus"]), "memory_mib": int(fields["memory_mib"]),
                       "pids": int(fields["pids"]), "environment": environment}
            if access_fields <= fields.keys():
                changes["web_access"] = web_access_from_form(fields)
            result = await call(request, "platform-update-settings", {"id": fields["id"], "changes": changes})
        except PermissionError:
            return HTMLResponse("서비스 관리 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="자원 제한과 환경변수 형식을 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("설정 변경 요청 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "설정 변경을 요청할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, message="설정 변경을 요청했습니다. 운영진 승인 전에는 기존 설정이 유지됩니다.")

    @app.post("/platform/decision", response_class=HTMLResponse)
    async def platform_decision(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"id", "decision"} or fields["decision"] not in {"approve", "reject"}:
                raise ValueError("Invalid decision")
            result = await call(request, "platform-decide", {"id": fields["id"], "approved": fields["decision"] == "approve"})
        except PermissionError:
            return HTMLResponse("관리자 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, message="승인 요청을 확인해 주세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("승인 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, message=result.get("message", "요청을 처리할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, message="승인 상태를 변경했습니다.")
