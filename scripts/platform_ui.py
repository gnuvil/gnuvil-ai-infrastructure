"""GPU service registration, lease queue and notification portal routes."""

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from math import ceil
import os
import re
from pathlib import Path
import secrets
from urllib.parse import parse_qs, urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates

from identity import proxy_profile_field
from llm_api import configure_llm_api, llm_api_endpoints
from platform_auth import authenticate
from platform_state import (API_KEY_EXPIRY_DAYS, KST, MAX_API_KEYS_PER_MEMBER, SERVICE_ID,
                            role as principal_role, validate_policy, validate_spec)
from service_config import load_yaml
from strata_ui import configure_strata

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

# The log stream polls the bounded Controller action on this cadence and keeps
# idle SSE connections alive with a comment frame this many polls apart.
LOG_STREAM_SECONDS = 1.5
LOG_STREAM_FAILURE_LIMIT = 5
LOG_HEARTBEAT_TICKS = 10


def merge_log_tail(cursor, seen, lines):
    """Split a --since reply into the lines a viewer has not received yet.

    Docker re-includes the boundary timestamp, and several rows can share one
    timestamp, so the first `seen` rows at `cursor` are already on screen and
    are skipped. Returns (emitted, cursor, seen): the resume point for the next
    poll. `cursor` is microseconds since the epoch, or None before the first batch.
    """
    if cursor is None:
        if not lines:
            return [], None, 0
        last = lines[-1]["ts"]
        return lines, last, sum(1 for item in lines if item["ts"] == last)
    emitted, skipped = [], 0
    for item in lines:
        if item["ts"] == cursor and skipped < seen:
            skipped += 1
            continue
        if item["ts"] < cursor:
            continue
        emitted.append(item)
    if not emitted:
        return [], cursor, seen
    last = emitted[-1]["ts"]
    return emitted, last, sum(1 for item in lines if item["ts"] == last)


def humanize_minutes(value):
    """90 -> 1시간 30분."""
    if value is None:
        return "확인 불가"
    hours, minutes = divmod(max(0, int(value)), 60)
    if hours and minutes:
        return f"{hours}시간 {minutes}분"
    return f"{hours}시간" if hours else f"{minutes}분"


def humanize_mib(value, digits=0):
    """1536 -> 1.5 GiB; smaller sizes stay in MiB."""
    if value is None:
        return "확인 불가"
    if value >= 1024:
        return f"{round(value / 1024, 1):g} GiB"
    return f"{value:.{digits}f} MiB"


def _instant(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def _who(item):
    """Who asked, in words a member would use; the portal already shows these names in the queue."""
    return "나" if item.get("own") else (item.get("holder_name") or "다른 회원")


def _timeline(view, result, now):
    """Show four hours on a half-hour grid without rounding allocation boundaries."""
    now = now.astimezone(timezone.utc)
    preview = result.get("preview") or {}
    focus = _instant(preview.get("estimated_start_at"))
    window = timedelta(hours=4)
    origin = now.replace(minute=now.minute // 30 * 30, second=0, microsecond=0)
    if focus and focus >= origin + window:
        focus = focus.astimezone(timezone.utc)
        origin = focus.replace(minute=focus.minute // 30 * 30, second=0, microsecond=0)
    cutoff = origin + window

    def position(instant):
        return round((instant - origin) / window * 100, 5)

    def relative(instant):
        minutes = ceil((instant - now).total_seconds() / 60)
        return humanize_minutes(minutes) + " 뒤" if minutes > 0 else "지금"

    view.update(ticks=[origin + timedelta(minutes=30 * i) for i in range(9)],
                now=now, now_position=position(now) if now >= origin else None,
                later=0, unknown=0, markers=[], has_preview=bool(focus),
                has_reservations=bool(result.get("reservations")))
    active = result.get("active")
    ranges = []
    if active:
        end = _instant(active.get("expires_at")) if view["minutes_remaining"] else None
        if not end and active.get("status") == "starting":
            end = now + timedelta(minutes=active.get("allocated_minutes") or active["requested_minutes"])
            if deadline := _instant(active.get("gap_end")):
                end = min(end, deadline)
        if end:
            ranges.append((now, end, "active", active))
        else:
            view["unknown"] += 1
    for item in result.get("waiting") or []:
        start = _instant(item.get("estimated_start_at"))
        end = _instant(item.get("estimated_end_at"))
        if start:
            end = end or start + timedelta(minutes=item.get("estimated_minutes") or item["requested_minutes"])
            ranges.append((start, end, "wait", item))
        else:
            view["unknown"] += 1
    for item in result.get("reservations", []):
        start, end = _instant(item.get("scheduled_at")), _instant(item.get("scheduled_end"))
        if start and end:
            ranges.append((start, end, "reserved", item))
    if focus and (end := _instant(preview.get("estimated_end_at"))):
        ranges.append((focus, end, "preview", preview))

    # An unconfirmed startup estimate must not cover a protected reservation.
    cursor = max(origin, now)
    for start, end, role, item in sorted(ranges, key=lambda r: r[0]):
        if start >= cutoff:
            view["later"] += 1
            continue
        if role == "active" and not view["minutes_remaining"]:
            end = min([end, *(s for s, _, other, _ in ranges if other != "active" and s >= now)])
        left, right = max(cursor, start), min(end, cutoff)
        if right <= left:
            continue
        cursor = right
        own = item.get("own", False)
        kind = "shared" if item.get("organization") else "mine" if own else role
        estimated = role == "wait" or (role == "preview" and not item.get("scheduled_at")) or (
            role == "active" and not view["minutes_remaining"])
        minutes = item.get("estimated_minutes") or item.get("allocated_minutes") or item.get("requested_minutes")
        view["slots"].append(dict(
            kind=kind, role=role, own=own, name=item["service_name"], who="신청 미리보기" if role == "preview" else _who(item),
            minutes=minutes or ceil((end - start).total_seconds() / 60), estimated=estimated,
            short_minutes=ceil((end - left).total_seconds() / 60),
            start=start, end=end, left=position(left), width=round(position(right) - position(left), 5),
            until_start=relative(start), until_end=relative(end), continues=end > cutoff,
        ))

    slots = view["slots"]
    target = next((s for s in slots if s["role"] == "preview"), None)
    target = target or next((s for s in slots if s["own"] and s["role"] != "active"), None)
    target = target or next((s for s in slots if s["own"]), None)
    markers = view["markers"]
    if target:
        prefix = "약 " if target["estimated"] else ""
        if target["role"] != "active":
            markers.append((target["left"], "mine", prefix + target["until_start"] + " 시작"))
        if not target["continues"]:
            label = prefix + target["until_end"] + " 종료"
            if target["role"] == "active":
                label = prefix + humanize_minutes(ceil((target["end"] - now).total_seconds() / 60)) + " 남음"
            markers.append((position(target["end"]), "end", label))
    elif slots and not view["unknown"]:
        first = slots[0]
        if first["role"] == "active" and not first["continues"]:
            markers.append((position(first["end"]), "end", "약 " + first["until_end"] + " 종료"))
        elif first["role"] == "reserved" and first["start"] > now:
            markers.append((first["left"], "end", first["until_start"] + " 예약 시작"))


def lease_view(result, now=None):
    """Presentation-only numbers for the lease card, its timeline and the header pill."""
    view = {"minutes_remaining": None, "progress": None, "slots": [], "mine": [], "next": None}
    if not result or not result.get("ok"):
        return view
    now = now or datetime.now(timezone.utc)
    active, waiting = result.get("active"), result.get("waiting") or []
    view["next"] = waiting[0] if waiting else None
    view["mine"] = [(position, lease) for position, lease in enumerate(waiting, 1) if lease.get("own")]
    view["shared_windows"] = result.get("shared_windows", [])
    view["has_shared"] = any(item.get("organization") for item in [active or {}, *result.get("reservations", [])])
    if active:
        expires, started = _instant(active.get("expires_at")), _instant(active.get("started_at"))
        if result.get("available") and active.get("status") == "ready" and expires:
            view["minutes_remaining"] = max(0, ceil((expires - now).total_seconds() / 60))
            if started and expires > started:
                view["progress"] = min(100, max(0, round((now - started) / (expires - started) * 100)))
    _timeline(view, result, now)
    return view


def nav_state(request):
    """Show privileged navigation only for a verified proxy assertion."""
    state = getattr(request, "state", None)
    if state is not None and hasattr(state, "_nav_state"):
        return state._nav_state
    names = {"token": "x-platform-identity-token", "uid": "x-authentik-uid", "groups": "x-authentik-groups"}
    values = {key: request.headers.getlist(name) for key, name in names.items()}
    if any(len(value) != 1 for value in values.values()):
        result = {"role": None, "uid": None}
    else:
        try:
            principal = authenticate({key: value[0] for key, value in values.items()}, SECRET, POLICY)
            email = proxy_profile_field(request.headers, "email", PROFILE_ENCODING).lower()
            avatar_url = ""
            if len(email) <= 254 and re.fullmatch(r"[^@\s]+@[^@\s]+", email):
                digest = hashlib.sha256(email.encode("utf-8")).hexdigest()
                avatar_url = f"https://0.gravatar.com/avatar/{digest}?s=72&d=404&r=g"
            result = {"role": principal_role(principal, POLICY), "uid": principal.uid, "avatar_url": avatar_url}
        except PermissionError:
            result = {"role": None, "uid": None}
    if state is not None:
        state._nav_state = result
    return result


def configure(app, controller_request, base, origin, embed_origins=(), display_name=lambda request: None):
    templates = Jinja2Templates(directory=base / "templates")
    templates.env.globals["nav_state"] = nav_state
    templates.env.globals["viewer_name"] = display_name
    templates.env.globals["llm_apis"] = llm_api_endpoints(origin)
    templates.env.filters["minutes"] = humanize_minutes
    templates.env.filters["kst"] = lambda value: _instant(value).astimezone(KST).strftime("%m.%d %H:%M") if value else "—"
    templates.env.filters["mib"] = humanize_mib

    def identity(request, *, gateway=False):
        header_names = {"token": "x-platform-identity-token", "uid": "x-authentik-uid", "groups": "x-authentik-groups"}
        values = {key: request.headers.getlist(name) for key, name in header_names.items()}
        if (len(values["token"]) != 1 or len(values["uid"]) != 1
                or len(values["groups"]) > 1 or (not values["groups"] and not gateway)):
            raise PermissionError("Missing or duplicate identity header")
        assertion = {key: value[0] if value else "" for key, value in values.items()}
        authenticate(assertion, SECRET, POLICY, gateway=gateway)
        return assertion

    async def call(request, action, data, *, gateway=False):
        assertion = identity(request, gateway=gateway)
        return await controller_request({"action": action, "identity": assertion, "data": data})

    configure_strata(app, call, COOKIE)
    configure_strata(app, call, COOKIE, service="polystrata")
    configure_llm_api(app, controller_request, lambda: SECRET)

    async def page(request, *, message="", review=None, values=None, inspection=None, status=200, section=None, created_api_key=None):
        try:
            result = await call(request, "platform-list", {})
        except PermissionError:
            return HTMLResponse("회원 인증 또는 권한을 확인해 주세요.", status_code=403)
        except (OSError, TimeoutError, ValueError):
            return HTMLResponse("등록 정보를 불러올 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return HTMLResponse(result.get("message", "등록 정보를 불러올 수 없습니다."), status_code=403 if result.get("code") == "forbidden" else 503)
        if section is None:
            section = {"/platform/review": "new", "/platform/inspect-image": "detail",
                       "/platform/decision": "admin", "/platform/decision-image": "admin", "/platform/gpu-attest": "admin",
                       "/platform/delete-decide": "admin", "/platform/notification-settings": "settings",
                       "/platform/api-keys/create": "settings", "/platform/api-keys/revoke": "settings"}.get(request.url.path, "my")
        if section == "admin" and result["role"] != "admin":
            return HTMLResponse("운영진 권한을 확인해 주세요.", status_code=403)
        gpu_history = None
        gpu_filters = {"gpu_service": "", "gpu_status": "", "gpu_from": "", "gpu_to": "", "gpu_page": 1}
        preferences = None
        discord = None
        api_keys = []
        max_api_keys = MAX_API_KEYS_PER_MEMBER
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
                api_key_result = await call(request, "platform-api-key-list", {})
            except (OSError, TimeoutError, ValueError):
                return HTMLResponse("알림 설정을 불러올 수 없습니다.", status_code=503)
            if not preference_result.get("ok"):
                return HTMLResponse("알림 설정을 불러올 수 없습니다.", status_code=503)
            if not discord.get("ok"):
                return HTMLResponse("Discord 연결 상태를 불러올 수 없습니다.", status_code=503)
            if not api_key_result.get("ok"):
                return HTMLResponse("API 키 목록을 불러올 수 없습니다.", status_code=503)
            preferences = preference_result["preferences"]
            api_keys = api_key_result["keys"]
            max_api_keys = api_key_result.get("max_keys", MAX_API_KEYS_PER_MEMBER)
        if section == "admin":
            try:
                discord = await call(request, "platform-discord-status", {})
            except (OSError, TimeoutError, ValueError):
                discord = None
        if section == "jobs":
            if request.method == "GET" or request.query_params:
                params = request.query_params
                if set(params) - set(gpu_filters) or any(len(params.getlist(key)) != 1 for key in params):
                    return HTMLResponse("검색 조건을 확인해 주세요.", status_code=400)
                raw_gpu_page = params.get("gpu_page", "1")
                if not raw_gpu_page.isascii() or not raw_gpu_page.isdigit() or len(raw_gpu_page) > 5 or not 1 <= int(raw_gpu_page) <= 10000:
                    return HTMLResponse("검색 조건을 확인해 주세요.", status_code=400)
                gpu_filters["gpu_page"] = int(raw_gpu_page)
                for key in ("service", "status", "from", "to"):
                    gpu_filters["gpu_" + key] = params.get("gpu_" + key, "")
            try:
                gpu_history = await call(request, "platform-gpu-history", {key.removeprefix("gpu_"): value for key, value in gpu_filters.items()})
            except (OSError, TimeoutError, ValueError):
                return HTMLResponse("작업 이력을 불러올 수 없습니다.", status_code=503)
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
            "message_tone": "warning" if status >= 400 else "success", "lease_view": lease_view(gpu_queue),
            "review": review, "csrf": csrf, "policy": POLICY, "values": values or {}, "inspection": inspection,
            "section": section,
            "requested_gpu_service": request.query_params.get("service", "") if section == "queue" else "",
            "image_downloads": image_downloads, "viewer_uid": nav_state(request)["uid"], "notification_preferences": preferences, "discord": discord, "gpu_queue": gpu_queue,
            "api_keys": api_keys, "max_api_keys": max_api_keys, "created_api_key": created_api_key,
            "deletion_history": result.get("deletion_history", []),
            "resource_policy": result.get("resource_policy"), "gpu_available": result.get("gpu_available", False),
            "gpu_history": gpu_history, "gpu_filters": gpu_filters, "member_domain": MEMBER_DOMAIN, "jobs_query": urlencode(gpu_filters),
            "gpu_prev": "/platform/jobs?" + urlencode({**gpu_filters, "gpu_page": gpu_filters["gpu_page"] - 1}) if gpu_filters["gpu_page"] > 1 else None,
            "gpu_next": "/platform/jobs?" + urlencode({**gpu_filters, "gpu_page": gpu_filters["gpu_page"] + 1}) if gpu_history and gpu_history["has_next"] else None,
        }, status_code=status)
        response.headers["X-Portal-Page"] = {"my": "/platform", "new": "/platform/new", "jobs": "/platform/jobs",
                                                "admin": "/platform/admin", "queue": "/platform/queue", "settings": "/platform/settings",
                                                "detail": "/platform"}[section]
        return with_cookie(response, csrf)

    def with_cookie(response, csrf):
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

    def spec_from_form(values):
        allowed = {"id", "name", "description", "image", "mode", "port", "cpus", "memory_mib", "pids"}
        if set(values) - allowed:
            raise ValueError("지원하지 않는 설정입니다.")
        def number(value, label):
            try:
                return int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{label}: 숫자를 입력하세요.") from exc
        mode = values.get("mode")
        spec = {"id": values.get("id") or "service-" + secrets.token_hex(6),
                "name": values.get("name"), "description": values.get("description", ""),
                "image": values.get("image"), "mode": mode, "gpu": True,
                "port": number(values["port"], "포트") if mode == "service" and values.get("port") else None}
        for field in ("cpus", "memory_mib", "pids"):
            if values.get(field):
                spec[field] = number(values[field], field)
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

    @app.get("/platform/admin/schedules", response_class=HTMLResponse)
    @app.post("/platform/admin/schedules", response_class=HTMLResponse)
    async def platform_schedules(request: Request, copy: str = ""):
        if nav_state(request)["role"] != "admin":
            return HTMLResponse("운영진 권한이 필요합니다.", status_code=403)
        message, status, values, preview = "", 200, {}, []
        try:
            if request.method == "POST":
                fields = await form(request)
                action = fields.get("action")
                if action in {"create", "preview"}:
                    values = dict(fields)
                    start = fields.pop("start_clock", "")
                    days = [str(n) for n in range(1, 8) if fields.pop(f"d{n}", "") == "on"]
                    if not fields.get("cron", "").strip():
                        if not days or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", start):
                            return HTMLResponse("시작 시각과 요일을 확인하세요.", status_code=400)
                        fields["cron"] = f"{int(start[3:])} {int(start[:2])} * * {','.join(days)}"
                changed = await call(request, "platform-shared-change", fields)
                if changed.get("code") == "forbidden":
                    raise PermissionError
                if changed.get("ok"):
                    preview = changed.get("preview", [])
                    if not preview:
                        values = {}
                        message = "공용 작업 일정을 반영했습니다."
                else:
                    status, message = 409, changed.get("message", "일정을 확인하세요.")
            result = await call(request, "platform-shared-list", {})
            if result.get("code") == "forbidden":
                raise PermissionError
            if not result.get("ok"):
                raise OSError
            if copy and request.method == "GET":
                values = next((dict(rule) for rule in result["rules"] if str(rule["id"]) == copy), {})
                values.update(start_day=result["today"], end_day="", exclusions="")
        except PermissionError:
            return HTMLResponse("운영진 권한이 필요합니다.", status_code=403)
        except (OSError, TimeoutError, ValueError):
            return HTMLResponse("공용 작업 요청과 연결 상태를 확인하세요.", status_code=503)
        csrf = request.cookies.get(COOKIE) or secrets.token_urlsafe(32)
        response = templates.TemplateResponse(request=request, name="platform_schedules.html",
            context={"result": result, "csrf": csrf, "values": values, "preview": preview,
                     "message": message, "message_tone": "warning" if status >= 400 else "success"},
            status_code=status)
        response.headers["X-Portal-Page"] = "/platform/admin/schedules"
        return with_cookie(response, csrf)

    @app.get("/platform/admin/updates", response_class=HTMLResponse)
    @app.get("/platform/admin/updates/status", response_class=HTMLResponse)
    @app.post("/platform/admin/updates", response_class=HTMLResponse)
    async def platform_admin_updates(request: Request):
        if nav_state(request)["role"] != "admin":
            return HTMLResponse("운영진 권한이 필요합니다.", status_code=403)
        message, status = "", 200
        try:
            if request.method == "POST":
                fields = await form(request)
                operation = fields.get("operation")
                if ((operation == "check" and set(fields) != {"operation"})
                        or (operation in {"apply", "rollback"} and
                            (set(fields) != {"operation", "expected"} or not re.fullmatch(r"[0-9a-f]{40}", fields["expected"])))
                        or operation not in {"check", "apply", "rollback"}):
                    return HTMLResponse("업데이트 요청을 확인하세요.", status_code=400)
                result = await call(request, "platform-update-request", fields)
                if result.get("code") == "forbidden":
                    raise PermissionError
                message = result.get("message", "") if not result.get("ok") else "업데이트 실행기에 요청을 등록했습니다."
                status = 200 if result.get("ok") else 409
            result = await call(request, "platform-update-status", {})
        except PermissionError:
            return HTMLResponse("운영진 권한이 필요합니다.", status_code=403)
        except (OSError, TimeoutError, ValueError):
            result = {}
        if result.get("code") == "forbidden":
            return HTMLResponse("운영진 권한이 필요합니다.", status_code=403)
        if not result.get("ok"):
            status = 503
        csrf = request.cookies.get(COOKIE) or secrets.token_urlsafe(32)
        partial = request.url.path.endswith("/status")
        response = templates.TemplateResponse(request=request, name="platform_update_status.html" if partial else "platform_update.html",
            context={"result": result, "csrf": csrf, "message": message, "message_tone": "warning" if status >= 400 else "success"},
            status_code=status)
        if not partial:
            response.headers["X-Portal-Page"] = "/platform/admin/updates"
            response.set_cookie(COOKIE, csrf, httponly=True, secure=origin.startswith("https:"), samesite="strict", path="/")
        return response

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
        view = lease_view(result)
        compact = request.query_params.get("compact") == "1"
        return templates.TemplateResponse(request=request, name="gpu_pill.html" if compact else "gpu_queue_summary.html",
            context={"queue_summary": result, "lease_view": view})

    @app.get("/platform/gpu-preview")
    async def platform_gpu_preview(request: Request, service: str, minutes: int,
                                   scheduled_at: str | None = None, duration_mode: str = "fixed",
                                   minimum_minutes: int | None = None, gap: str | None = None):
        data = {"id": service, "minutes": minutes, "duration_mode": duration_mode}
        if scheduled_at is not None:
            data["scheduled_at"] = scheduled_at
        if gap is not None:
            data["gap"] = gap
        if minimum_minutes is not None:
            data["minimum_minutes"] = minimum_minutes
        try:
            result = await call(request, "platform-gpu-preview", data)
        except PermissionError:
            return JSONResponse({"message": "회원 인증 또는 권한을 확인해 주세요."}, status_code=403)
        except (OSError, TimeoutError, ValueError):
            return JSONResponse({"message": "예상 배정을 확인할 수 없습니다."}, status_code=503)
        if not result.get("ok"):
            return JSONResponse(result, status_code=403 if result.get("code") == "forbidden" else 400)
        timeline = templates.get_template("gpu_timeline.html").render(lease_view=lease_view(result))
        return JSONResponse({"ok": True, "preview": result["preview"], "timeline": timeline})

    @app.get("/platform/gpu-availability")
    async def platform_gpu_availability(request: Request, day: str, minutes: int):
        try:
            return await call(request, "platform-gpu-availability", {"day": day, "minutes": minutes})
        except PermissionError:
            return JSONResponse({"message": "회원 인증 또는 권한을 확인해 주세요."}, status_code=403)
        except (OSError, TimeoutError, ValueError):
            return JSONResponse({"message": "예약 가능 시각을 확인할 수 없습니다."}, status_code=503)

    @app.get("/platform/queue", response_class=HTMLResponse)
    async def platform_queue(request: Request):
        target = request.query_params.getlist("service")
        if target and (len(target) != 1 or not SERVICE_ID.fullmatch(target[0].removeprefix("builtin:"))):
            return HTMLResponse("GPU 서비스 선택을 확인하세요.", status_code=400)
        return await page(request, section="queue")

    @app.post("/platform/gpu-q4lp", response_class=HTMLResponse)
    @app.post("/platform/gpu-sharing", response_class=HTMLResponse)
    @app.post("/platform/gpu-request", response_class=HTMLResponse)
    @app.post("/platform/gpu-cancel", response_class=HTMLResponse)
    @app.post("/platform/gpu-advance", response_class=HTMLResponse)
    @app.post("/platform/gpu-extend", response_class=HTMLResponse)
    @app.post("/platform/gpu-idle-keep", response_class=HTMLResponse)
    @app.post("/platform/gpu-release", response_class=HTMLResponse)
    @app.post("/platform/gpu-recover", response_class=HTMLResponse)
    @app.post("/platform/gpu-recover-absent", response_class=HTMLResponse)
    @app.post("/platform/gpu-restart", response_class=HTMLResponse)
    @app.post("/platform/gpu-takedown", response_class=HTMLResponse)
    async def platform_gpu_action(request: Request):
        try:
            identity(request)
            fields = await form(request)
            action = request.url.path.rsplit('/', 1)[-1]
            reservation_fields = {"id", "minutes", "mode", "date", "scheduled_at"}
            sharing_fields = {"visibility", "accounts"}
            if action == "gpu-request" and set(fields) - sharing_fields in ({"id", "minutes"}, reservation_fields,
                                                            reservation_fields | {"duration_mode"},
                                                            reservation_fields | {"duration_mode", "gap"},
                                                            reservation_fields | {"duration_mode", "minimum_minutes"}):
                value = fields["minutes"]
                if not value.isascii() or not value.isdigit() or len(value) > 4:
                    raise ValueError("사용 시간을 확인하세요.")
                data = {"id": fields["id"], "minutes": int(value)}
                data.update({key: fields[key] for key in sharing_fields if key in fields})
                mode = fields.get("mode", "queue")
                if mode == "reservation":
                    if not fields.get("scheduled_at") or not fields["scheduled_at"].startswith(fields["date"] + "T"):
                        raise ValueError("예약 날짜와 시작 시각을 선택하세요.")
                    data["scheduled_at"] = fields["scheduled_at"]
                elif mode != "queue":
                    raise ValueError("요청 방식을 확인하세요.")
                if mode == "queue":
                    duration_mode = fields.get("duration_mode", "fixed")
                    data["duration_mode"] = duration_mode
                    if duration_mode == "gap":
                        data["gap"] = fields.get("gap")
                    if duration_mode == "flexible":
                        minimum = fields.get("minimum_minutes", "")
                        if not re.fullmatch(r"[0-9]{1,4}", minimum):
                            raise ValueError("최소 사용 시간을 확인하세요.")
                        data["minimum_minutes"] = int(minimum)
                if name := display_name(request):
                    data["name"] = name[:48]
            elif action == "gpu-q4lp" and set(fields) == {"lease_id", "enabled"}:
                if not re.fullmatch(r"[1-9][0-9]{0,17}", fields["lease_id"]) or fields["enabled"] not in {"on", "off"}:
                    raise ValueError("사용권과 한국어 출력 보호 설정을 확인하세요.")
                data = {"lease_id": int(fields["lease_id"]), "enabled": fields["enabled"] == "on"}
            elif action == "gpu-sharing" and set(fields) == {"lease_id"} | sharing_fields:
                if not re.fullmatch(r"[1-9][0-9]{0,17}", fields["lease_id"]):
                    raise ValueError("사용권 번호를 확인하세요.")
                data = {"lease_id": int(fields["lease_id"]), **{key: fields[key] for key in sharing_fields}}
            elif action == "gpu-recover-absent" and set(fields) == {"lease_id", "confirm"} and fields["confirm"] == "yes":
                if not re.fullmatch(r"[1-9][0-9]{0,17}", fields["lease_id"]):
                    raise ValueError("사용권 번호를 확인하세요.")
                data = {"lease_id": int(fields["lease_id"]), "confirmed": True}
            elif (action == "gpu-takedown" and set(fields) in ({"lease_id", "confirm"}, {"lease_id", "confirm", "force"})
                  and fields["confirm"] == "yes" and fields.get("force", "yes") == "yes"):
                if not re.fullmatch(r"[1-9][0-9]{0,17}", fields["lease_id"]):
                    raise ValueError("사용권 번호를 확인하세요.")
                data = {"lease_id": int(fields["lease_id"]), "force": "force" in fields}
            elif action in {"gpu-cancel", "gpu-advance", "gpu-extend", "gpu-idle-keep", "gpu-release", "gpu-recover", "gpu-restart"}:
                required = {"lease_id", "expected_extensions"} if action == "gpu-extend" else {"lease_id"}
                if action == "gpu-extend" and "units" in fields:
                    if fields["units"] not in {"1", "2", "4"}:
                        raise ValueError("연장 시간을 확인하세요.")
                    required.add("units")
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
                    data["units"] = int(fields.get("units", "1"))
            else:
                raise ValueError("요청을 확인하세요.")
            result = await call(request, "platform-" + action, data)
        except PermissionError:
            return HTMLResponse("사용권을 관리할 권한이 없습니다.", status_code=403)
        except (ValueError, UnicodeError) as error:
            return await page(request, section="queue", message=str(error) if isinstance(error, ValueError)
                              and not isinstance(error, UnicodeError) else "사용권 요청을 확인하세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("사용권 요청 결과를 확인할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, section="queue", message=result.get("message", "사용권 요청을 처리할 수 없습니다."), status=403 if result.get("code") == "forbidden" else 400)
        messages = {"gpu-q4lp": "한국어 출력 보호 설정을 변경했습니다.",
                    "gpu-sharing": "공개 범위를 변경했습니다.", "gpu-request": "GPU 사용권을 대기열에 등록했습니다.", "gpu-cancel": "대기 요청을 취소했습니다.",
                    "gpu-advance": "예약을 앞당겼습니다. 원래 종료 시각까지 이어서 사용합니다.",
                    "gpu-extend": "서비스 중단 없이 사용권을 연장했습니다.",
                    "gpu-idle-keep": "계속 사용 의사를 확인했습니다. 유예 시간 동안 실제 작업을 시작하면 경고가 해제됩니다.",
                    "gpu-release": "반환을 요청했습니다. 현재 작업이 안전하게 마칠 때까지 기다립니다.",
                    "gpu-recover": "작업 종료와 GPU 반환을 확인하고 복구했습니다.",
                    "gpu-recover-absent": "관련 컨테이너가 없고 GPU가 유휴 상태임을 확인해 대기열을 재개했습니다.",
                    "gpu-restart": "llama.cpp 재시작을 요청했습니다. 현재 사용권에서 진행 상황과 결과를 확인할 수 있습니다.",
                    "gpu-takedown": "서비스 내리기를 요청했습니다. 진행 상황과 결과는 현재 사용권에 표시됩니다."}
        message = "시간 지정 예약을 등록했습니다." if action == "gpu-request" and data.get("scheduled_at") else messages[action]
        return await page(request, section="queue", message=message)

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

    @app.get("/platform/gpu-logs/{lease_id}", response_class=HTMLResponse)
    async def platform_gpu_log_page(request: Request, lease_id: str):
        try:
            identity(request)
            if not re.fullmatch(r"[1-9][0-9]{0,17}", lease_id):
                raise ValueError("Invalid lease")
            back = request.query_params.get("from", "queue")
            if back not in {"queue", "jobs"}:
                raise ValueError("Invalid back target")
            result = await call(request, "platform-gpu-log-tail", {"lease_id": int(lease_id)})
        except PermissionError:
            return HTMLResponse("작업 로그 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return HTMLResponse("요청을 확인하세요.", status_code=400)
        except (OSError, TimeoutError):
            return HTMLResponse("GPU 작업 로그를 불러올 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return HTMLResponse(result.get("message", "로그를 확인할 수 없습니다."),
                                status_code=403 if result.get("code") == "forbidden" else 503)
        lines = result["lines"]
        cursor = lines[-1]["ts"] if lines else None
        seen = sum(1 for item in lines if item["ts"] == cursor) if lines else 0
        return templates.TemplateResponse(request=request, name="platform/gpu_log.html", context={
            "lease_id": lease_id, "log_text": "".join(item["text"] + "\n" for item in lines),
            "cursor": cursor, "seen": seen, "running": result["running"], "exit_code": result.get("exit_code"),
            "back_url": "/platform/queue" if back == "queue" else "/platform/jobs",
            "back_label": "GPU 작업 큐" if back == "queue" else "작업 이력",
            "stream_url": f"/platform/gpu-logs/{lease_id}/stream"})

    @app.get("/platform/gpu-logs/{lease_id}/stream")
    async def platform_gpu_log_stream(request: Request, lease_id: str):
        try:
            assertion = identity(request)
            if not re.fullmatch(r"[1-9][0-9]{0,17}", lease_id):
                raise ValueError("Invalid lease")
            after_values, seen_values = request.query_params.getlist("after"), request.query_params.getlist("seen")
            if after_values or seen_values:
                if (len(after_values) != 1 or len(seen_values) != 1
                        or not after_values[0].isascii() or not after_values[0].isdigit()
                        or not seen_values[0].isascii() or not seen_values[0].isdigit()):
                    raise ValueError("Invalid cursor")
                after, seen = int(after_values[0]), int(seen_values[0])
                if not 0 < after <= 10 ** 16 or seen > 100000:
                    raise ValueError("Invalid cursor")
            else:
                after = seen = None
        except PermissionError:
            return HTMLResponse("작업 로그 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return HTMLResponse("로그 스트림 요청을 확인하세요.", status_code=400)
        lease = int(lease_id)

        def frame(payload):
            return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"

        async def events():
            cursor, seen_count, failures, ticks = after, seen, 0, 0
            while True:
                try:
                    result = await controller_request({"action": "platform-gpu-log-tail", "identity": assertion,
                                                       "data": {"lease_id": lease} if cursor is None else {"lease_id": lease, "after": cursor}})
                except (OSError, TimeoutError, ValueError):
                    failures += 1
                    if failures >= LOG_STREAM_FAILURE_LIMIT:
                        yield frame({"type": "error", "message": "로그 스트림을 유지할 수 없습니다. 다시 시도해 주세요."})
                        return
                    await asyncio.sleep(LOG_STREAM_SECONDS)
                    continue
                if not result.get("ok"):
                    yield frame({"type": "error", "message": result.get("message", "로그를 확인할 수 없습니다.")})
                    return
                failures = 0
                emitted, cursor, seen_count = merge_log_tail(cursor, seen_count, result.get("lines") or [])
                ticks += 1
                if emitted:
                    yield frame({"type": "lines", "lines": emitted, "cursor": cursor, "seen": seen_count})
                if not result.get("running"):
                    yield frame({"type": "done", "exit_code": result.get("exit_code")})
                    return
                if ticks % LOG_HEARTBEAT_TICKS == 0:
                    yield ": hb\n\n"
                await asyncio.sleep(LOG_STREAM_SECONDS)

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.get("/platform/settings", response_class=HTMLResponse)
    async def platform_settings(request: Request):
        message = ""
        if request.query_params.get("discord") == "restart":
            message = "Discord 연결을 완료하지 못했습니다. 여기서 다시 시작하세요."
        return await page(request, section="settings", message=message)

    @app.post("/platform/api-keys/create", response_class=HTMLResponse)
    async def platform_api_key_create(request: Request):
        try:
            identity(request)
            fields = await form(request)
            if set(fields) != {"name", "expires_days"}:
                raise ValueError("API 키 이름과 유효 기간을 확인하세요.")
            raw_days = fields["expires_days"]
            if raw_days == "none":
                expires_days = None
            elif raw_days.isascii() and raw_days.isdigit() and int(raw_days) in API_KEY_EXPIRY_DAYS:
                expires_days = int(raw_days)
            else:
                raise ValueError("API 키 유효 기간을 확인하세요.")
            result = await call(request, "platform-api-key-create",
                                {"name": fields["name"], "expires_days": expires_days})
        except PermissionError:
            return HTMLResponse("회원 인증 또는 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError) as error:
            msg = str(error) if isinstance(error, ValueError) and not isinstance(error, UnicodeError) else "API 키 발급 입력을 확인하세요."
            return await page(request, section="settings", message=msg, status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("API 키를 발급할 수 없습니다.", status_code=503)
        if not result.get("ok"):
            return await page(request, section="settings",
                              message=result.get("message", "API 키를 발급할 수 없습니다."),
                              status=403 if result.get("code") == "forbidden" else 400)
        return await page(request, section="settings",
                          message="새 개인 API 키를 발급했습니다. 지금 키를 복사해 안전한 곳에 보관하세요.",
                          created_api_key=result["api_key"])

    @app.post("/platform/api-keys/revoke", response_class=HTMLResponse)
    async def platform_api_key_revoke(request: Request):
        try:
            identity(request)
            fields = await form(request)
            key_id = fields.get("key_id", "")
            if set(fields) != {"key_id"} or not re.fullmatch(r"[1-9][0-9]{0,17}", key_id):
                raise ValueError("폐기할 API 키를 확인하세요.")
            result = await call(request, "platform-api-key-revoke", {"id": int(key_id)})
        except PermissionError:
            return HTMLResponse("회원 인증 또는 권한을 확인해 주세요.", status_code=403)
        except (ValueError, UnicodeError):
            return await page(request, section="settings", message="폐기할 API 키를 확인하세요.", status=400)
        except (OSError, TimeoutError):
            return HTMLResponse("API 키를 폐기할 수 없습니다.", status_code=503)
        return await page(request, section="settings",
                          message="API 키를 폐기했습니다." if result.get("ok") else result.get("message", "API 키를 폐기할 수 없습니다."),
                          status=200 if result.get("ok") else 400)

    @app.post("/platform/notification-settings", response_class=HTMLResponse)
    async def platform_notification_settings(request: Request):
        try:
            identity(request)
            fields = await form(request)
            keys = {"lease_events", "service_events"}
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
            result = await call(request, "platform-builtin-gpu-access", {"id": service}, gateway=True)
        except (PermissionError, OSError, TimeoutError, ValueError):
            return Response(status_code=403)
        return Response(status_code=204 if result.get("ok") else 403, headers={"Cache-Control": "no-store"})

    @app.get("/internal/member-web-route", include_in_schema=False)
    async def member_web_route(request: Request):
        try:
            result = await call(request, "platform-web-route", {"id": gateway_service(request)}, gateway=True)
        except (PermissionError, OSError, TimeoutError, ValueError):
            return Response(status_code=403)
        upstream = result.get("upstream")
        if not result.get("ok") or not isinstance(upstream, str) or not re.fullmatch(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}:[0-9]{1,5}", upstream):
            return Response(status_code=403)
        return Response(status_code=204, headers={"X-Gnuvil-Upstream": upstream, "Cache-Control": "no-store"})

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
            if set(fields) != {"id", "name", "description", "cpus", "memory_mib", "pids", "environment"}:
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
