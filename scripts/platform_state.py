"""Offline platform domain primitives; this module does not execute containers.

Callers must establish a trusted, current identity before constructing Principal.
Never accept these values directly from an HTTP or Discord request.
"""

from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
import sqlite3


SERVICE_ID = re.compile(r"[a-z][a-z0-9-]{0,47}\Z")
IMAGE = re.compile(r"([a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?)/([a-z0-9][a-z0-9._/-]*):([A-Za-z0-9_][A-Za-z0-9_.-]{0,127})@sha256:([a-f0-9]{64})\Z")
LOCAL_IMAGE = re.compile(r"sha256:[a-f0-9]{64}\Z")
ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,63}\Z")
API_KEY_PREFIX = "gnv_"
API_KEY_PATTERN = re.compile(r"gnv_[A-Za-z0-9_-]{43}\Z")
API_KEY_EXPIRY_DAYS = (7, 30, 90, 365)
MAX_API_KEYS_PER_MEMBER = 10
LLM_API_SERVICES = ("muse", "strata", "polystrata", "llamacpp")


@dataclass(frozen=True)
class Principal:
    uid: str
    groups: frozenset[str]


def validate_policy(policy):
    """Reject malformed policy before it can weaken validation or queue limits."""
    if isinstance(policy, dict):
        # An operator's checkout may still carry the retired CPU job section.
        policy = {key: value for key, value in policy.items() if key != "cpu_jobs"}
        shared = policy.pop("shared_schedules", {"enabled": False})
    if not isinstance(policy, dict) or set(policy) != {"roles", "images", "resources", "leases", "execution_preview", "gpu_jobs"}:
        raise ValueError("잘못된 플랫폼 정책입니다.")
    roles, images, resources, leases = (policy[key] for key in ("roles", "images", "resources", "leases"))
    if (not isinstance(roles, dict) or set(roles) != {"member_group", "admin_group"}
            or roles["member_group"] != "gnuvil-members" or roles["admin_group"] != "gnuvil-admins"):
        raise ValueError("허용되지 않은 역할 매핑입니다.")
    if (not isinstance(images, dict) or set(images) != {"registries", "allow_local"}
            or type(images["allow_local"]) is not bool
            or not isinstance(images["registries"], list) or not images["registries"]
            or any(not isinstance(item, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", item)
                   for item in images["registries"])):
        raise ValueError("잘못된 레지스트리 정책입니다.")
    fields = {"default_cpus", "max_cpus", "default_memory_mib", "max_memory_mib", "default_pids", "max_pids"}
    if not isinstance(resources, dict) or set(resources) != fields:
        raise ValueError("잘못된 자원 정책입니다.")
    for key in ("cpus", "memory_mib", "pids"):
        minimum = 64 if key == "memory_mib" else 1
        maximum = bounded_int(resources["max_" + key], minimum, 1048576, key)
        bounded_int(resources["default_" + key], minimum, maximum, key)
    execution = policy["execution_preview"]
    execution_fields = {"uid", "gid", "tmpfs_mib", "log_max_mib", "log_max_files"}
    if not isinstance(execution, dict) or set(execution) != execution_fields:
        raise ValueError("잘못된 실행 미리보기 정책입니다.")
    bounded_int(execution["uid"], 1, 2147483647, "uid")
    bounded_int(execution["gid"], 1, 2147483647, "gid")
    bounded_int(execution["tmpfs_mib"], 1, 1024, "tmpfs_mib")
    bounded_int(execution["log_max_mib"], 1, 100, "log_max_mib")
    bounded_int(execution["log_max_files"], 1, 10, "log_max_files")
    gpu_jobs = policy["gpu_jobs"]
    gpu_fields = {"enabled", "min_free_memory_mib", "min_free_disk_mib", "max_retained_containers", "poll_seconds"}
    if (not isinstance(gpu_jobs, dict) or set(gpu_jobs) not in (gpu_fields, gpu_fields | {"drain_warning_seconds"})
            or type(gpu_jobs["enabled"]) is not bool):
        raise ValueError("잘못된 GPU 작업 정책입니다.")
    bounded_int(gpu_jobs["min_free_memory_mib"], 1024, 1048576, "min_free_memory_mib")
    bounded_int(gpu_jobs["min_free_disk_mib"], 1024, 1048576, "min_free_disk_mib")
    bounded_int(gpu_jobs["max_retained_containers"], 1, 1000, "max_retained_containers")
    bounded_int(gpu_jobs["poll_seconds"], 2, 300, "poll_seconds")
    warning = bounded_int(gpu_jobs.get("drain_warning_seconds", 900), 30, 86400, "drain_warning_seconds")
    fields = {"durations_minutes", "default_minutes", "extension_minutes", "max_extensions", "max_queued_per_member"}
    if (not isinstance(leases, dict) or not fields <= set(leases) <= fields | {"extend_while_others_wait", "reservations", "idle"}
            or type(leases.get("extend_while_others_wait", False)) is not bool):
        raise ValueError("잘못된 사용권 정책입니다.")
    durations = leases["durations_minutes"]
    if (not isinstance(durations, list) or not durations
            or any(type(item) is not int or not 1 <= item <= 1440 for item in durations)
            or len(set(durations)) != len(durations) or leases["default_minutes"] not in durations
            or type(leases["default_minutes"]) is not int):
        raise ValueError("잘못된 사용 시간 정책입니다.")
    bounded_int(leases["extension_minutes"], 1, 1440, "extension_minutes")
    bounded_int(leases["max_extensions"], 0, 100, "max_extensions")
    bounded_int(leases["max_queued_per_member"], 1, 100, "max_queued_per_member")
    reservation_defaults = {"horizon_days": 14, "max_per_member": 3, "slot_minutes": 15,
                            "startup_minutes": 5, "shutdown_minutes": 10, "reminder_minutes": 15}
    reservations = leases.get("reservations", {})
    if not isinstance(reservations, dict) or set(reservations) - set(reservation_defaults):
        raise ValueError("잘못된 예약 정책입니다.")
    reservations = reservation_defaults | reservations
    for key, maximum in {"horizon_days": 30, "max_per_member": 20, "slot_minutes": 120,
                         "startup_minutes": 30, "shutdown_minutes": 60, "reminder_minutes": 120}.items():
        bounded_int(reservations[key], 1, maximum, key)
    if 1440 % reservations["slot_minutes"]:
        raise ValueError("예약 시작 단위는 하루를 균등하게 나눠야 합니다.")
    idle_rule_defaults = {
        "unused_without_waiters": {"warn_minutes": 10, "return_minutes": 30},
        "unused_with_waiters": {"warn_minutes": 10, "return_minutes": 20},
        "idle_without_waiters": {"warn_minutes": 60, "return_minutes": None},
        "idle_with_waiters": {"warn_minutes": 20, "return_minutes": 40},
    }
    idle_scalar_defaults = {
        "enabled": True,
        "auto_return_enabled": False,
        "final_warning_minutes": 5,
        "grace_minutes": 15,
        "max_grace_extensions": 1,
    }
    raw_idle = leases.get("idle", {})
    if not isinstance(raw_idle, dict) or set(raw_idle) - set(idle_rule_defaults) - set(idle_scalar_defaults):
        raise ValueError("잘못된 미사용 반환 정책입니다.")
    idle = {**idle_scalar_defaults, **{k: v for k, v in raw_idle.items() if k in idle_scalar_defaults}}
    if type(idle["enabled"]) is not bool or type(idle["auto_return_enabled"]) is not bool:
        raise ValueError("잘못된 미사용 반환 활성화 설정입니다.")
    bounded_int(idle["final_warning_minutes"], 1, 120, "final_warning_minutes")
    bounded_int(idle["grace_minutes"], 1, 240, "grace_minutes")
    bounded_int(idle["max_grace_extensions"], 0, 10, "max_grace_extensions")
    for rule_name, defaults in idle_rule_defaults.items():
        rule = raw_idle.get(rule_name, defaults)
        if not isinstance(rule, dict) or set(rule) != {"warn_minutes", "return_minutes"}:
            raise ValueError(f"{rule_name}: 미사용 정책 항목을 확인하세요.")
        warn_min = bounded_int(rule["warn_minutes"], 1, 1440, f"{rule_name}.warn_minutes")
        ret_min = rule["return_minutes"]
        if ret_min is not None:
            bounded_int(ret_min, warn_min + 1, 1440, f"{rule_name}.return_minutes")
        idle[rule_name] = {"warn_minutes": warn_min, "return_minutes": ret_min}
    bounds = {"max_active_schedules": (20, 1, 50), "max_daily_gpu_minutes": (240, 1, 1440),
              "max_weekly_gpu_minutes": (1260, 1, 10080), "max_runtime_minutes": (120, 1, 480),
              "max_retries": (2, 0, 5)}
    if (not isinstance(shared, dict) or set(shared) - set(bounds) - {"enabled", "notify_uids"}
            or type(shared.get("enabled")) is not bool):
        raise ValueError("공용 작업 정책을 확인하세요.")
    recipients = shared.get("notify_uids", [])
    if (not isinstance(recipients, list) or len(recipients) > 20
            or any(not isinstance(uid, str) or not re.fullmatch(r"[A-Za-z0-9._:@-]{1,256}", uid) for uid in recipients)):
        raise ValueError("공용 작업 알림 계정을 확인하세요.")
    normalized = deepcopy(policy)
    normalized["shared_schedules"] = {"enabled": shared["enabled"], "notify_uids": sorted(set(recipients))}
    for key, (default, low, high) in bounds.items():
        normalized["shared_schedules"][key] = bounded_int(shared.get(key, default), low, high, key)
    normalized["leases"]["reservations"] = reservations
    normalized["leases"]["idle"] = idle
    normalized["gpu_jobs"]["drain_warning_seconds"] = warning
    normalized["leases"].setdefault("extend_while_others_wait", False)
    return normalized


def role(principal, policy):
    if (not isinstance(principal, Principal) or not isinstance(principal.uid, str)
            or not principal.uid or len(principal.uid) > 256
            or any(ord(c) < 32 or ord(c) == 127 for c in principal.uid)
            or not isinstance(principal.groups, frozenset)
            or any(not isinstance(group, str) for group in principal.groups)):
        raise PermissionError("유효한 사용자 정보가 필요합니다.")
    if policy["roles"]["admin_group"] in principal.groups:
        return "admin"
    if policy["roles"]["member_group"] in principal.groups:
        return "member"
    raise PermissionError("동아리 회원 권한이 필요합니다.")


def bounded_int(value, lower, upper, name):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{name}: 허용 범위를 확인하세요.")
    return value


def validate_spec(raw, policy):
    """Normalize an allowlisted registration request with server-side defaults."""
    allowed = {"id", "name", "description", "image", "mode", "gpu", "port", "cpus", "memory_mib", "pids", "environment"}
    if not isinstance(raw, dict) or set(raw) - allowed:
        raise ValueError("지원하지 않는 서비스 설정입니다.")
    sid = raw.get("id")
    if not isinstance(sid, str) or not SERVICE_ID.fullmatch(sid):
        raise ValueError("서비스 ID는 소문자 영문으로 시작하는 영문, 숫자, 하이픈이어야 합니다.")
    name, description = raw.get("name"), raw.get("description", "")
    if not isinstance(name, str) or not name.strip() or len(name) > 100:
        raise ValueError("서비스 이름을 1~100자로 입력하세요.")
    if not isinstance(description, str) or len(description) > 1000:
        raise ValueError("서비스 설명은 1000자 이하여야 합니다.")
    image = raw.get("image")
    match = IMAGE.fullmatch(image) if isinstance(image, str) else None
    local = isinstance(image, str) and LOCAL_IMAGE.fullmatch(image)
    if local:
        if not policy["images"]["allow_local"]:
            raise ValueError("로컬 이미지 등록이 비활성화되어 있습니다.")
    elif (not match or len(image) > 512 or match.group(1) not in policy["images"]["registries"]
          or match.group(3).lower() == "latest" or "//" in match.group(2)
          or any(not part or part in {".", ".."} for part in match.group(2).split("/"))):
        raise ValueError("고정된 레지스트리 이미지 또는 전체 로컬 이미지 ID가 필요합니다.")
    mode = raw.get("mode")
    if mode not in {"service", "job"} or type(raw.get("gpu")) is not bool:
        raise ValueError("실행 방식과 GPU 사용 여부를 확인하세요.")
    port = raw.get("port")
    if mode == "service":
        bounded_int(port, 1, 65535, "port")
    elif port is not None:
        raise ValueError("일회성 작업에는 포트를 설정할 수 없습니다.")
    limits = policy["resources"]
    cpus = bounded_int(raw.get("cpus", limits["default_cpus"]), 1, limits["max_cpus"], "cpus")
    memory = bounded_int(raw.get("memory_mib", limits["default_memory_mib"]), 64, limits["max_memory_mib"], "memory")
    pids = bounded_int(raw.get("pids", limits["default_pids"]), 1, limits["max_pids"], "pids")
    env = raw.get("environment", {})
    if not isinstance(env, dict) or len(env) > 32:
        raise ValueError("환경변수를 확인하세요.")
    for key, value in env.items():
        if (not isinstance(key, str) or not ENV_NAME.fullmatch(key) or not isinstance(value, str)
                or len(value) > 1024 or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ValueError("환경변수의 이름 또는 값을 확인하세요.")
    return {"id": sid, "name": name.strip(), "description": description, "image": image,
            "mode": mode, "gpu": raw["gpu"], "port": port, "cpus": cpus,
            "memory_mib": memory, "pids": pids, "environment": env}


def require_gpu(spec):
    """The platform shares one GPU; CPU-only registrations are no longer accepted."""
    if spec.get("gpu") is not True:
        raise ValueError("GPU를 사용하는 서비스만 등록·변경·승인할 수 있습니다.")
    return spec


def utcnow():
    return datetime.now(timezone.utc)


def timestamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def gpu_drain_overdue(lease, warning_seconds, now):
    if lease["status"] != "draining":
        return False
    started_at = lease["expires_at"] if lease["reason"] in {"lease expired", "allocation window no longer fits"} else lease["release_requested_at"]
    if not started_at:
        return False
    threshold = datetime.fromisoformat(started_at) + timedelta(seconds=warning_seconds)
    return now >= threshold


# Disjoint from Authentik's UID alphabet. Authorization also requires a bound run.
ORGANIZATION = "동아리 공용"
KST = timezone(timedelta(hours=9))
GPU_ACTIVE = ("starting", "ready", "draining", "stopping", "blocked", "recovery_required")


class ReservationRefused(ValueError):
    """Reservation conflict or policy refusal safe to show to a member."""


def reservation_end(lease):
    return datetime.fromisoformat(lease["scheduled_at"]) + timedelta(minutes=lease["requested_minutes"])


def reservation_padding(policy):
    settings = policy["leases"]["reservations"]
    return timedelta(minutes=settings["startup_minutes"]), timedelta(minutes=settings["shutdown_minutes"])


def pending_reservations(db):
    return db.execute("""SELECT id, scheduled_at, requested_minutes FROM leases
        WHERE status='queued' AND scheduled_at IS NOT NULL ORDER BY scheduled_at""").fetchall()


def next_reservation(db):
    row = db.execute("""SELECT scheduled_at FROM leases WHERE status='queued'
        AND scheduled_at IS NOT NULL ORDER BY scheduled_at LIMIT 1""").fetchone()
    return datetime.fromisoformat(row["scheduled_at"]) if row else None


def reservation_constraints(db, principal, policy, now):
    settings = policy["leases"]["reservations"]
    startup, shutdown = reservation_padding(policy)
    intervals = [(datetime.fromisoformat(row["scheduled_at"]), reservation_end(row) + shutdown)
                 for row in pending_reservations(db)]
    active = db.execute(f"SELECT * FROM leases WHERE status IN ({','.join('?' for _ in GPU_ACTIVE)})", GPU_ACTIVE).fetchone()
    earliest = now + startup
    if active:
        if active["expires_at"]:
            earliest = max(earliest, datetime.fromisoformat(active["expires_at"]) + shutdown)
        elif active["scheduled_at"]:
            earliest = max(earliest, reservation_end(active) + shutdown)
            # Do not sell the deadline fallback between an early claim and
            # runtime preflight. A deferred launch may still need that slot.
            if active["status"] == "starting" and active["shared_run_id"]:
                hold = db.execute("SELECT closes FROM shared_runs WHERE id=? AND reserve_at IS NOT NULL",
                                  (active["shared_run_id"],)).fetchone()
                if hold:
                    earliest = max(earliest, datetime.fromisoformat(hold["closes"]) + shutdown)
        elif active["status"] == "starting":
            ready = now + startup
            allotted = allocation_minutes(active, ready, next_reservation(db), shutdown, policy)
            earliest = ready + timedelta(minutes=allotted or active["requested_minutes"]) + shutdown
        else:
            earliest = max(earliest, now + shutdown)
    if principal is None:  # Organization bookings have their own aggregate budget.
        return earliest, now + timedelta(days=settings["horizon_days"]), intervals, False
    count = db.execute("""SELECT count(*) FROM leases WHERE owner_uid=? AND status='queued'
                          AND scheduled_at IS NOT NULL""", (principal.uid,)).fetchone()[0]
    return earliest, now + timedelta(days=settings["horizon_days"]), intervals, count >= settings["max_per_member"]


def reservation_block(start, minutes, policy, constraints):
    settings = policy["leases"]["reservations"]
    earliest, latest, intervals, limit = constraints
    startup, shutdown = reservation_padding(policy)
    end = start + timedelta(minutes=minutes)
    if limit:
        return "보유할 수 있는 시간 지정 예약 수를 초과했습니다."
    local_start = start.astimezone(KST)
    if minutes == 8 * 60 and local_start.hour >= 5:
        return "8시간 예약은 한국시간 00:00부터 05:00 전까지 시작할 수 있습니다."
    if (local_start.second or local_start.microsecond
            or (local_start.hour * 60 + local_start.minute) % settings["slot_minutes"]):
        return "예약 정책에 맞는 시작 시각을 선택하세요."
    if minutes <= startup.total_seconds() / 60:
        return "서비스 준비 시간보다 긴 사용 시간을 선택하세요."
    if start < earliest:
        return "현재 사용권 또는 준비 시간과 겹치거나 시작 시각이 너무 가깝습니다."
    if start > latest:
        return "예약 가능 기간을 벗어났습니다."
    if any(start < booked_end and booked_start < end + shutdown for booked_start, booked_end in intervals):
        return "다른 예약 또는 GPU 반환 여유 시간과 겹칩니다."
    return None


def queue_windows(db, policy, now):
    """Residual intervals after reservations, handoffs and earlier queue requests."""
    active = db.execute(f"SELECT * FROM leases WHERE status IN ({','.join('?' for _ in GPU_ACTIVE)})", GPU_ACTIVE).fetchone()
    waiting = db.execute("SELECT * FROM leases WHERE status='queued' AND scheduled_at IS NULL ORDER BY id").fetchall()
    bookings = pending_reservations(db)
    gaps = []
    forecast = forecast_allocations(waiting, bookings, active, policy, now, include_idle=True, gaps=gaps)
    return active, bookings, forecast, gaps


def request_duration(db, policy, minutes, mode, minimum, scheduled_at, now, gap=None):
    durations = policy["leases"]["durations_minutes"]
    if type(minutes) is not int or minutes not in durations:
        raise ReservationRefused("허용된 사용 시간을 선택하세요.")
    if gap is not None and mode != "gap":
        raise ReservationRefused("빈 구간 신청 방식을 확인하세요.")
    if mode == "fixed" and minimum is None:
        return minutes, None, None, None
    if scheduled_at is not None:
        raise ReservationRefused("시간 지정 예약은 고정 사용 시간만 선택할 수 있습니다.")
    if mode == "flexible" and type(minimum) is int and min(durations) <= minimum <= minutes:
        return minutes, minimum, None, None
    if mode in ("gap", "until") and minimum is None:
        _, bookings, _, gaps = queue_windows(db, policy, now)
        if not bookings:
            raise ReservationRefused("다가오는 확정 예약이 없습니다. 고정 또는 유연한 사용 시간을 선택하세요.")
        for ready, close in gaps:
            if not close or close - ready < timedelta(minutes=min(durations)):
                continue
            if mode == "until":
                # Older clients mean the immediately upcoming reservation only.
                if close + reservation_padding(policy)[1] != datetime.fromisoformat(bookings[0]["scheduled_at"]):
                    break
                minutes = max(durations)
            else:
                if not isinstance(gap, str) or gap.partition("|")[2] != timestamp(close):
                    continue
                try:
                    selected = datetime.fromisoformat(gap.partition("|")[0])
                except ValueError:
                    continue
                # The first opening moves with the clock between preview and submit.
                if not selected.tzinfo or not ready - timedelta(minutes=2) <= selected <= ready:
                    continue
            return minutes, min(durations), timestamp(ready), timestamp(close)
        raise ReservationRefused("선택한 빈 구간에 배정할 수 없습니다. 일정을 다시 확인하세요.")
    raise ReservationRefused("최소 사용 시간은 정책 최솟값 이상, 희망 시간 이하여야 합니다.")


def allocation_minutes(lease, ready_at, upcoming, shutdown, policy):
    """Return the authorized whole minutes that fit this gap."""
    desired = lease["requested_minutes"]
    minimum = lease["minimum_minutes"] or desired
    if lease["duration_mode"] in ("gap", "until") and lease["gap_end"]:
        if ready_at < datetime.fromisoformat(lease["gap_start"]):
            return None
        limit = datetime.fromisoformat(lease["gap_end"]) + shutdown
        upcoming = min(upcoming, limit) if upcoming else limit
    if upcoming is None:
        return (max(minimum, min(desired, policy["leases"]["default_minutes"]))
                if lease["duration_mode"] == "until" else desired)
    available = (upcoming - shutdown - ready_at).total_seconds() // 60
    actual = min(desired, int(available))
    return actual if actual >= minimum else None


def forecast_allocations(waiting, reservations, active, policy, now, *, available=True, include_idle=False, gaps=None):
    """Schedule queued requests in the first gap that can accommodate them."""
    startup, shutdown = reservation_padding(policy)
    windows = sorted((datetime.fromisoformat(row["scheduled_at"]), reservation_end(row) + shutdown) for row in reservations)
    if not available or (windows and windows[0][0] <= now):
        return {}
    if active:
        if active["status"] != "ready" or not active["expires_at"]:
            return {}
        expiry = datetime.fromisoformat(active["expires_at"])
        if expiry <= now:
            return {}
        estimate = expiry + shutdown if windows else expiry
    elif windows or include_idle:
        estimate = now
    else:
        return {}
    forecast = {}
    remaining = waiting
    for index, (start, end) in enumerate(windows + [(None, None)]):
        deferred = []
        for job in remaining:
            ready = estimate + startup if windows else estimate
            if job["duration_mode"] in ("gap", "until") and job["gap_start"]:
                ready = max(ready, datetime.fromisoformat(job["gap_start"]))
            minutes = allocation_minutes(job, ready, start, shutdown, policy)
            if minutes is None:
                # The gap only gets shorter. A later request can backfill it
                # without affecting this request's first feasible gap.
                deferred.append(job)
                continue
            forecast[job["id"]] = (ready, minutes, index > 0, start is None and job["duration_mode"] == "until" and not job["gap_end"])
            finish = ready + timedelta(minutes=minutes)
            estimate = finish + shutdown if windows else finish
        remaining = deferred
        if gaps is not None:
            ready = estimate + startup if windows else estimate
            close = start - shutdown if start else None
            if not close or ready < close:
                gaps.append((ready, close))
        if end:
            estimate = max(estimate, end)
        if not remaining and gaps is None:
            break
    return forecast


def lease_request_time(db, principal, minutes, scheduled_at, policy, now):
    if scheduled_at is None:
        count = db.execute("""SELECT count(*) FROM leases WHERE owner_uid=? AND status='queued'
                              AND scheduled_at IS NULL""", (principal.uid,)).fetchone()[0]
        if count >= policy["leases"]["max_queued_per_member"]:
            raise ValueError("대기 작업 수 제한에 도달했습니다.")
        return None
    if not isinstance(scheduled_at, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", scheduled_at):
        raise ReservationRefused("예약 날짜와 시작 시각을 선택하세요.")
    try:
        start = datetime.fromisoformat(scheduled_at).replace(tzinfo=KST).astimezone(timezone.utc)
        blocked = reservation_block(start, minutes, policy, reservation_constraints(db, principal, policy, now))
    except (ValueError, OverflowError) as exc:
        raise ReservationRefused("예약 날짜와 시작 시각을 확인하세요.") from exc
    if blocked:
        raise ReservationRefused(blocked)
    return timestamp(start)


def early_opening(db, policy, now):
    """An immediate, unclaimed window before the next member reservation."""
    row = db.execute("""SELECT id, owner_uid, scheduled_at, shared_run_id, gpu_group, requested_minutes, extensions FROM leases
        WHERE status='queued' AND scheduled_at IS NOT NULL ORDER BY scheduled_at LIMIT 1""").fetchone()
    if not row or row["shared_run_id"] is not None:
        return None
    count, duplicate = db.execute("""SELECT count(*), max(gpu_group=?) FROM leases WHERE owner_uid=?
        AND status='queued' AND scheduled_at IS NULL""", (row["gpu_group"], row["owner_uid"])).fetchone()
    if duplicate or count >= policy["leases"]["max_queued_per_member"]:
        return None
    active, _, _, gaps = queue_windows(db, policy, now)
    startup, shutdown = reservation_padding(policy)
    ready = now + startup
    close = datetime.fromisoformat(row["scheduled_at"]) - shutdown
    if active or not gaps or gaps[0] != (ready, close):
        return None
    minutes = int((close - ready).total_seconds() // 60)
    if minutes < min(policy["leases"]["durations_minutes"]):
        return None
    # Move to the next whole minute, preserving the original end to the second.
    scheduled = datetime.fromisoformat(row["scheduled_at"])
    advance = int((scheduled - now).total_seconds() // 60)
    leases = policy["leases"]
    unit = leases["extension_minutes"]
    units = (advance + unit - 1) // unit
    earlier = scheduled - timedelta(minutes=advance)
    can_advance = (0 < units <= leases["max_extensions"] - row["extensions"]
                   and (row["requested_minutes"] != 480 or earlier.astimezone(KST).hour < 5)
                   and not others_waiting(db, row["owner_uid"]))
    return dict(id=row["id"], owner=row["owner_uid"], start=timestamp(ready), end=timestamp(close),
                advance=advance if can_advance else None, units=units if can_advance else None,
                minutes=min(minutes, max(policy["leases"]["durations_minutes"])))


def reservation_notice(db, lease_id, event):
    db.execute("""INSERT INTO discord_outbox(owner_uid, category, object_id, event)
        SELECT l.owner_uid, 'lease', l.id, ? FROM leases l
        JOIN notification_preferences p ON p.owner_uid=l.owner_uid AND p.lease_events=1
        JOIN discord_links d ON d.owner_uid=l.owner_uid WHERE l.id=?""", (event, lease_id))


def others_waiting(db, owner_uid):
    """One GPU, one FIFO line: an extension would push back everyone queued."""
    return db.execute("SELECT 1 FROM leases WHERE status='queued' AND scheduled_at IS NULL AND owner_uid<>? LIMIT 1", (owner_uid,)).fetchone() is not None


IDLE_AUTO_RETURN_REASONS = ("unused_auto_return", "idle_auto_return")


def idle_waiters_present(db, owner_uid, now):
    """Whether another member is waiting in the FIFO queue or has a due reservation."""
    return db.execute("""SELECT 1 FROM leases WHERE status='queued' AND owner_uid<>?
        AND (scheduled_at IS NULL OR scheduled_at<=?) LIMIT 1""",
        (owner_uid, timestamp(now))).fetchone() is not None


def cancel_stale_idle_notices(db, lease_id, now):
    db.execute("""UPDATE discord_outbox SET delivered_at=?, last_error='stale'
        WHERE category='lease' AND object_id=? AND delivered_at IS NULL
          AND event IN ('idle_warning', 'idle_final_warning')""",
        (timestamp(now), lease_id))


class IdleGraceRefused(ValueError):
    """An idle confirmation refusal safe to show to the requesting member."""


def confirm_lease_active(db, row, policy, now):
    if row["status"] != "ready":
        raise IdleGraceRefused("현재 사용 중인 사용권만 계속 사용을 확인할 수 있습니다.")
    if row["owner_uid"] == ORGANIZATION or row["shared_run_id"] is not None:
        raise IdleGraceRefused("공용 작업에는 미사용 유예를 적용할 수 없습니다.")
    expires = datetime.fromisoformat(row["expires_at"])
    if expires <= now:
        raise IdleGraceRefused("이미 만료된 사용권입니다.")
    if db.execute("SELECT 1 FROM gpu_lease_events WHERE lease_id=? AND event='release_requested'", (row["id"],)).fetchone():
        raise IdleGraceRefused("이미 반환 절차가 시작된 사용권입니다.")
    activity = db.execute("SELECT * FROM gpu_lease_activity WHERE lease_id=?", (row["id"],)).fetchone()
    if not activity:
        raise IdleGraceRefused("현재 확인 대기 중인 미사용 경고가 없습니다.")
    if activity["is_working"]:
        raise IdleGraceRefused("이미 실제 작업이 감지되어 경고가 해제되었습니다.")
    if (activity["grace_until"] and datetime.fromisoformat(activity["grace_until"]) > now
            and activity["warning_kind"] is None):
        raise IdleGraceRefused("이미 사용 의사 확인 유예가 적용되어 있습니다.")
    if activity["warning_kind"] is None:
        raise IdleGraceRefused("현재 확인 대기 중인 미사용 경고가 없습니다.")
    idle_cfg = policy["leases"]["idle"]
    if activity["grace_count"] >= idle_cfg["max_grace_extensions"]:
        raise IdleGraceRefused("실제 작업 없이는 추가 유예를 요청할 수 없습니다. 서비스에서 작업을 시작해 주세요.")
    grace_until_dt = now + timedelta(minutes=idle_cfg["grace_minutes"])
    grace_until = timestamp(min(grace_until_dt, expires))
    new_return_at = None
    if activity["return_at"]:
        candidate = max(datetime.fromisoformat(activity["return_at"]), grace_until_dt)
        if candidate < expires:
            new_return_at = timestamp(candidate)
    db.execute("""UPDATE gpu_lease_activity
        SET grace_count=grace_count+1, grace_at=?, grace_until=?, warning_kind=NULL, return_at=?
        WHERE lease_id=?""",
        (timestamp(now), grace_until, new_return_at, row["id"]))
    cancel_stale_idle_notices(db, row["id"], now)
    return {"action": "keep", "lease_id": row["id"], "grace_until": grace_until,
            "grace_minutes": idle_cfg["grace_minutes"], "return_at": new_return_at,
            "expires_at": row["expires_at"]}


def extension_choices(db, row, policy, now):
    """Return the same allowed units and refusal reason for web and Discord."""
    if not row:
        return [], None
    reason = extension_blocker(db, row, policy, now)
    if reason:
        return [], reason
    return [1] + [n for n in (2, 4) if not extension_blocker(db, row, policy, now, n)], None


def extension_blocker(db, row, policy, now, units=1):
    """Why this lease cannot be extended right now, or None.

    The web portal, Discord buttons and Discord notices all ask this one
    question so a notice never offers what the policy would refuse.
    """
    if row["gap_end"]:
        return "빈 구간에만 신청한 사용권은 연장할 수 없습니다."
    if row["owner_uid"] == ORGANIZATION:
        return "공용 작업은 연장할 수 없습니다."
    if row["status"] != "ready":
        return "사용 중인 사용권만 연장할 수 있습니다."
    if type(units) is not int or units not in (1, 2, 4):
        return "연장 시간을 확인하세요."
    if row["extensions"] >= policy["leases"]["max_extensions"]:
        return "연장 한도를 모두 사용했습니다."
    if row["extensions"] + units > policy["leases"]["max_extensions"]:
        return "남은 연장 한도를 초과합니다."
    if datetime.fromisoformat(row["expires_at"]) <= now:
        return "이미 만료된 사용권입니다."
    reservations = pending_reservations(db)
    _, shutdown = reservation_padding(policy)
    expiry = datetime.fromisoformat(row["expires_at"]) + timedelta(minutes=units * policy["leases"]["extension_minutes"])
    if reservations and expiry + shutdown > datetime.fromisoformat(reservations[0]["scheduled_at"]):
        return "다음 시간 지정 예약 또는 GPU 반환 여유 시간과 겹쳐 연장할 수 없습니다."
    if not policy["leases"]["extend_while_others_wait"]:
        if others_waiting(db, row["owner_uid"]):
            return "다른 사용자가 대기 중이어서 연장할 수 없습니다. 작업을 마치면 반납해 주세요."
        return None
    waiting = db.execute("""SELECT id, requested_minutes, minimum_minutes, duration_mode, gap_start, gap_end FROM leases
        WHERE status='queued' AND scheduled_at IS NULL ORDER BY id""").fetchall()
    if not waiting:
        return None
    before = forecast_allocations(waiting, reservations, row, policy, now)
    after = forecast_allocations(waiting, reservations, dict(row, expires_at=timestamp(expiry)), policy, now)
    for job in waiting:
        previous, updated = before.get(job["id"]), after.get(job["id"])
        if not previous or not updated:
            return "대기 중인 요청의 예상 배정을 확인할 수 없어 연장할 수 없습니다."
        if updated[1] < previous[1]:
            return "대기 중인 요청의 예상 할당 시간이 줄어들어 연장할 수 없습니다."
        if updated[0] > previous[0]:
            return "대기 중인 요청의 예상 시작이 늦어져 연장할 수 없습니다."
    return None


class ExtensionRefused(ValueError):
    """A policy refusal safe to show to the requesting member."""


def extend_ready_lease(db, row, policy, expected_extensions, now, units=1):
    if type(expected_extensions) is not int or expected_extensions < 0:
        raise ValueError("사용권의 현재 연장 횟수를 확인하세요.")
    if row["status"] != "ready":
        raise ValueError("사용 중인 사용권만 연장할 수 있습니다.")
    if row["extensions"] != expected_extensions:
        raise ValueError("이미 사용권이 연장되었습니다. 갱신된 사용권을 확인하세요.")
    blocked = extension_blocker(db, row, policy, now, units)
    if blocked:
        raise ExtensionRefused(blocked)
    expires = datetime.fromisoformat(row["expires_at"])
    new_expiry = timestamp(expires + timedelta(minutes=units * policy["leases"]["extension_minutes"]))
    db.execute("UPDATE leases SET expires_at=?, extensions=extensions+? WHERE id=?", (new_expiry, units, row["id"]))
    db.execute("""INSERT INTO discord_outbox(owner_uid, category, object_id, event)
        SELECT p.owner_uid, 'lease', ?, 'extended' FROM notification_preferences p
        JOIN discord_links d ON d.owner_uid=p.owner_uid
        WHERE p.owner_uid=? AND p.lease_events=1""", (row["id"], row["owner_uid"]))
    return new_expiry


class DeletionBlocked(Exception):
    """The service still has work that needs an explicit safe resolution."""


class ApiKeyRefused(ValueError):
    """An API key issuance limit refusal safe to show to the requesting member."""


class ApiKeyUnauthorized(Exception):
    """The supplied API key is missing, malformed, revoked, or expired."""


class ApiKeyForbidden(PermissionError):
    """The API key is valid, but membership or active lease access is not satisfied."""


class Store:
    """SQLite transactions protect registration and queue state across processes."""

    def __init__(self, path, policy):
        self.path = str(path)
        self.policy = validate_policy(policy)
        # Take the write lock before reading the schema version so concurrent
        # first starts cannot both attempt the migration.
        with self.transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in range(34):
                raise RuntimeError("Unsupported platform database version")
            if version == 0:
                db.execute("""CREATE TABLE services (
                    id TEXT PRIMARY KEY, owner_uid TEXT NOT NULL, spec TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending', 'approved', 'rejected')),
                    created_at TEXT NOT NULL, decided_at TEXT, decided_by TEXT
                )""")
                db.execute("""CREATE TABLE leases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, owner_uid TEXT NOT NULL,
                    service_id TEXT NOT NULL, gpu_group TEXT NOT NULL,
                    requested_minutes INTEGER NOT NULL, purpose TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('queued', 'starting', 'ready', 'draining',
                        'stopping', 'completed', 'failed', 'cancelled', 'blocked', 'recovery_required')),
                    created_at TEXT NOT NULL, started_at TEXT, expires_at TEXT,
                    extensions INTEGER NOT NULL DEFAULT 0, ended_at TEXT, reason TEXT
                )""")
                db.execute("""CREATE UNIQUE INDEX one_active_gpu ON leases ((1))
                    WHERE status IN ('starting', 'ready', 'draining', 'stopping', 'blocked', 'recovery_required')""")
                db.execute("""CREATE UNIQUE INDEX no_duplicate_request ON leases(owner_uid, gpu_group)
                    WHERE status IN ('queued', 'starting', 'ready', 'draining', 'stopping', 'blocked', 'recovery_required')""")
                db.execute("PRAGMA user_version=1")
                version = 1
            if version == 1:
                db.execute("""CREATE TABLE service_revisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL REFERENCES services(id),
                    spec TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending', 'approved', 'rejected')),
                    requested_by TEXT NOT NULL, created_at TEXT NOT NULL,
                    decided_at TEXT, decided_by TEXT
                )""")
                db.execute("""CREATE UNIQUE INDEX one_pending_revision ON service_revisions(service_id)
                    WHERE status='pending'""")
                db.execute("""INSERT INTO service_revisions(service_id, spec, status, requested_by, created_at, decided_at, decided_by)
                    SELECT id, spec, status, owner_uid, created_at, decided_at, decided_by FROM services""")
                db.execute("PRAGMA user_version=2")
                version = 2
            if version == 2:
                db.execute("""CREATE TABLE cpu_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_uid TEXT NOT NULL, request_key TEXT NOT NULL,
                    service_id TEXT NOT NULL REFERENCES services(id),
                    revision_id INTEGER NOT NULL REFERENCES service_revisions(id),
                    spec TEXT NOT NULL, memory_mib INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('queued','starting','running','completed','failed','cancelled','blocked','recovery_required')),
                    created_at TEXT NOT NULL, started_at TEXT, ended_at TEXT,
                    container_id TEXT, exit_code INTEGER, reason TEXT,
                    UNIQUE(owner_uid, request_key)
                )""")
                db.execute("CREATE INDEX cpu_runs_status_id ON cpu_runs(status, id)")
                db.execute("CREATE UNIQUE INDEX cpu_run_container_id ON cpu_runs(container_id) WHERE container_id IS NOT NULL")
                db.execute("PRAGMA user_version=3")
                version = 3
            if version == 3:
                db.execute("ALTER TABLE service_revisions ADD COLUMN cpu_verified_by TEXT")
                db.execute("ALTER TABLE service_revisions ADD COLUMN cpu_verified_at TEXT")
                db.execute("ALTER TABLE service_revisions ADD COLUMN cpu_verified_note TEXT")
                db.execute("PRAGMA user_version=4")
                version = 4
            if version == 4:
                db.execute("""CREATE TABLE cpu_recovery_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL UNIQUE REFERENCES cpu_runs(id),
                    actor_uid TEXT NOT NULL, recorded_at TEXT NOT NULL,
                    previous_reason TEXT NOT NULL, container_id TEXT NOT NULL,
                    exit_code INTEGER NOT NULL
                )""")
                db.execute("PRAGMA user_version=5")
                version = 5
            if version == 5:
                db.execute("ALTER TABLE services ADD COLUMN deleted_at TEXT")
                db.execute("""CREATE TABLE service_deletion_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL REFERENCES services(id),
                    requested_by TEXT NOT NULL, requested_at TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected','cancelled')),
                    decided_by TEXT, decided_at TEXT
                )""")
                db.execute("""CREATE UNIQUE INDEX one_pending_service_deletion ON service_deletion_requests(service_id)
                              WHERE status='pending'""")
                db.execute("PRAGMA user_version=6")
                version = 6
            if version == 6:
                db.execute("""CREATE TABLE cpu_retry_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL REFERENCES cpu_runs(id),
                    actor_uid TEXT NOT NULL, requested_at TEXT NOT NULL,
                    previous_reason TEXT NOT NULL
                )""")
                db.execute("CREATE INDEX cpu_retry_events_run ON cpu_retry_events(run_id, id)")
                db.execute("PRAGMA user_version=7")
                version = 7
            if version == 7:
                db.execute("""CREATE TABLE gpu_lease_bindings (
                    lease_id INTEGER PRIMARY KEY REFERENCES leases(id),
                    revision_id INTEGER NOT NULL REFERENCES service_revisions(id),
                    spec TEXT NOT NULL
                )""")
                db.execute("""CREATE TABLE gpu_lease_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    lease_id INTEGER NOT NULL REFERENCES leases(id),
                    actor_uid TEXT NOT NULL, recorded_at TEXT NOT NULL,
                    event TEXT NOT NULL CHECK(event IN ('release_requested'))
                )""")
                # Old requests have no trustworthy snapshot. Never infer one from
                # a service that might have changed since it was requested.
                db.execute("""UPDATE leases SET status='failed', reason='legacy_approval_unverified', ended_at=?
                              WHERE status='queued'""", (timestamp(utcnow()),))
                db.execute("""UPDATE leases SET status='recovery_required', reason='legacy_workload_unverified'
                              WHERE status IN ('starting','ready','draining','stopping','blocked')""")
                db.execute("PRAGMA user_version=8")
                version = 8
            if version == 8:
                db.execute("""CREATE TABLE notification_preferences (
                    owner_uid TEXT PRIMARY KEY, job_events INTEGER NOT NULL CHECK(job_events IN (0, 1)),
                    lease_events INTEGER NOT NULL CHECK(lease_events IN (0, 1)),
                    service_events INTEGER NOT NULL CHECK(service_events IN (0, 1)), updated_at TEXT NOT NULL
                )""")
                db.execute("PRAGMA user_version=9")
                version = 9
            if version == 9:
                db.execute("""CREATE TABLE discord_links (
                    owner_uid TEXT PRIMARY KEY, discord_id TEXT NOT NULL UNIQUE,
                    username TEXT NOT NULL, linked_at TEXT NOT NULL
                )""")
                db.execute("""CREATE TABLE discord_oauth_states (
                    state_hash TEXT PRIMARY KEY, browser_hash TEXT NOT NULL, owner_uid TEXT NOT NULL,
                    verifier TEXT NOT NULL, expires_at TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0 CHECK(used IN (0, 1))
                )""")
                db.execute("PRAGMA user_version=10")
                version = 10
            if version == 10:
                db.execute("""CREATE TABLE discord_interaction_receipts (
                    interaction_id TEXT PRIMARY KEY, discord_id TEXT NOT NULL, lease_id INTEGER NOT NULL,
                    action TEXT NOT NULL, response TEXT NOT NULL, created_at TEXT NOT NULL
                )""")
                db.execute("PRAGMA user_version=11")
                version = 11
            if version == 11:
                db.execute("""CREATE TABLE gpu_compatibility_checks (
                    revision_id INTEGER PRIMARY KEY REFERENCES service_revisions(id),
                    checked_by TEXT NOT NULL, checked_at TEXT NOT NULL,
                    cpu_evidence TEXT NOT NULL, gpu_evidence TEXT NOT NULL
                )""")
                db.execute("PRAGMA user_version=12")
                version = 12
            if version == 12:
                db.execute("""CREATE TABLE gpu_lease_workloads (
                    lease_id INTEGER PRIMARY KEY REFERENCES leases(id), container_id TEXT NOT NULL UNIQUE,
                    started_at TEXT NOT NULL, image_id TEXT NOT NULL, gpu_uuid TEXT NOT NULL,
                    work_status TEXT NOT NULL DEFAULT 'starting' CHECK(work_status IN ('starting','running','completed','failed')),
                    checked_at TEXT, exit_code INTEGER
                )""")
                db.execute("""CREATE TABLE gpu_lease_recovery_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, lease_id INTEGER NOT NULL UNIQUE REFERENCES leases(id),
                    actor_uid TEXT NOT NULL, recorded_at TEXT NOT NULL, previous_reason TEXT NOT NULL,
                    container_id TEXT NOT NULL, exit_code INTEGER NOT NULL
                )""")
                db.execute("PRAGMA user_version=13")
                version = 13
            if version == 13:
                db.execute("""CREATE TABLE discord_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, owner_uid TEXT NOT NULL,
                    category TEXT NOT NULL, object_id INTEGER NOT NULL, event TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    attempts INTEGER NOT NULL DEFAULT 0, next_attempt TEXT,
                    delivered_at TEXT, last_error TEXT
                )""")
                db.execute("""CREATE TRIGGER discord_lease_event AFTER UPDATE OF status ON leases
                    WHEN OLD.status != NEW.status AND NEW.status IN ('ready','completed','failed','draining')
                    BEGIN
                        INSERT INTO discord_outbox(owner_uid, category, object_id, event)
                        SELECT NEW.owner_uid, 'lease', NEW.id, CASE WHEN NEW.status='draining' AND NEW.reason='lease expired' THEN 'expired' ELSE NEW.status END
                        WHERE (NEW.status != 'draining' OR NEW.reason='lease expired')
                          AND EXISTS (SELECT 1 FROM notification_preferences p JOIN discord_links d ON d.owner_uid=p.owner_uid
                                      WHERE p.owner_uid=NEW.owner_uid AND p.lease_events=1);
                    END""")
                db.execute("""CREATE TRIGGER discord_cpu_event AFTER UPDATE OF status ON cpu_runs
                    WHEN OLD.status != NEW.status AND NEW.status IN ('running','completed','failed')
                    BEGIN
                        INSERT INTO discord_outbox(owner_uid, category, object_id, event)
                        SELECT NEW.owner_uid, 'cpu', NEW.id, NEW.status
                        WHERE EXISTS (SELECT 1 FROM notification_preferences p JOIN discord_links d ON d.owner_uid=p.owner_uid
                                      WHERE p.owner_uid=NEW.owner_uid AND p.job_events=1);
                    END""")
                db.execute("PRAGMA user_version=14")
                version = 14
            if version == 14:
                db.execute("""CREATE TABLE image_downloads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    revision_id INTEGER NOT NULL REFERENCES service_revisions(id),
                    owner_uid TEXT NOT NULL, spec TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('queued','downloading','completed','failed','recovery_required')),
                    created_at TEXT NOT NULL, finished_at TEXT, image_id TEXT, reason TEXT
                )""")
                db.execute("""CREATE UNIQUE INDEX image_download_active ON image_downloads ((1))
                    WHERE status IN ('downloading','recovery_required')""")
                db.execute("""CREATE UNIQUE INDEX image_download_duplicate ON image_downloads (revision_id)
                    WHERE status IN ('queued','downloading','recovery_required')""")
                db.execute("PRAGMA user_version=15")
                version = 15
            if version == 15:
                db.execute("""CREATE TABLE builtin_gpu_leases (
                    lease_id INTEGER PRIMARY KEY REFERENCES leases(id),
                    service TEXT NOT NULL, name TEXT NOT NULL,
                    workload TEXT, work_status TEXT, checked_at TEXT, exit_code INTEGER,
                    recovered_by TEXT, recovered_at TEXT
                )""")
                db.execute("PRAGMA user_version=16")
                version = 16
            if version == 16:
                db.execute("""CREATE TABLE member_web_operations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL REFERENCES services(id),
                    revision_id INTEGER REFERENCES service_revisions(id),
                    actor_uid TEXT NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('start','replace','stop')),
                    status TEXT NOT NULL CHECK(status IN ('pending','started','stop_requested','already_stopped','failed','interrupted')),
                    requested_at TEXT NOT NULL, finished_at TEXT
                )""")
                db.execute("CREATE INDEX member_web_operations_service ON member_web_operations(service_id, id DESC)")
                db.execute("PRAGMA user_version=17")
                version = 17
            if version == 17:
                db.execute("""CREATE TABLE gpu_lease_cleanup (
                    lease_id INTEGER PRIMARY KEY REFERENCES leases(id),
                    actor_uid TEXT NOT NULL, container_id TEXT NOT NULL, network_id TEXT,
                    requested_at TEXT NOT NULL, finished_at TEXT
                )""")
                db.execute("PRAGMA user_version=18")
                version = 18
            if version == 18:
                db.execute("""CREATE TABLE gpu_idle_recovery_events (
                    lease_id INTEGER PRIMARY KEY REFERENCES leases(id),
                    actor_uid TEXT NOT NULL, recorded_at TEXT NOT NULL,
                    previous_reason TEXT NOT NULL, recorded_container_id TEXT
                )""")
                db.execute("PRAGMA user_version=19")
                version = 19
            if version == 19:
                db.execute("""CREATE TABLE cpu_run_cleanup (
                    run_id INTEGER PRIMARY KEY REFERENCES cpu_runs(id), actor_uid TEXT NOT NULL,
                    requested_at TEXT NOT NULL, finished_at TEXT
                )""")
                db.execute("PRAGMA user_version=20")
                version = 20
            if version == 20:
                db.execute("""CREATE TABLE IF NOT EXISTS discord_lease_reminders (
                    lease_id INTEGER NOT NULL REFERENCES leases(id), expires_at TEXT NOT NULL,
                    threshold INTEGER NOT NULL CHECK(threshold IN (30, 10, 1)),
                    outbox_id INTEGER NOT NULL UNIQUE REFERENCES discord_outbox(id),
                    PRIMARY KEY(lease_id, expires_at, threshold)
                )""")
                db.execute("PRAGMA user_version=21")
                version = 21
            if version == 21:
                db.execute("""CREATE TRIGGER IF NOT EXISTS discord_lease_queued AFTER INSERT ON leases
                    WHEN NEW.status='queued'
                    BEGIN
                        INSERT INTO discord_outbox(owner_uid, category, object_id, event)
                        SELECT p.owner_uid, 'lease', NEW.id, 'queued' FROM notification_preferences p
                        JOIN discord_links d ON d.owner_uid=p.owner_uid
                        WHERE p.owner_uid=NEW.owner_uid AND p.lease_events=1;
                    END""")
                db.execute("""CREATE TRIGGER IF NOT EXISTS discord_lease_progress AFTER UPDATE OF status ON leases
                    WHEN OLD.status != NEW.status AND NEW.status IN ('starting','blocked','recovery_required')
                    BEGIN
                        INSERT INTO discord_outbox(owner_uid, category, object_id, event)
                        SELECT p.owner_uid, 'lease', NEW.id, NEW.status FROM notification_preferences p
                        JOIN discord_links d ON d.owner_uid=p.owner_uid
                        WHERE p.owner_uid=NEW.owner_uid AND p.lease_events=1;
                    END""")
                db.execute("PRAGMA user_version=22")
                version = 22
            if version == 22:
                # Display only: members coordinate by name, never by account ID.
                db.execute("""CREATE TABLE IF NOT EXISTS lease_owner_names (
                    lease_id INTEGER PRIMARY KEY REFERENCES leases(id), name TEXT NOT NULL
                )""")
                db.execute("PRAGMA user_version=23")
                version = 23
            if version == 23:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(leases)")}
                for column, definition in (("scheduled_at", "TEXT"), ("reservation_delay", "TEXT"),
                                           ("reservation_reminded", "INTEGER NOT NULL DEFAULT 0")):
                    if column not in columns:
                        db.execute(f"ALTER TABLE leases ADD COLUMN {column} {definition}")
                db.execute("DROP INDEX IF EXISTS no_duplicate_request")
                db.execute("""CREATE UNIQUE INDEX no_duplicate_request ON leases(owner_uid, gpu_group)
                    WHERE scheduled_at IS NULL AND status IN ('queued','starting','ready','draining','stopping','blocked','recovery_required')""")
                db.execute("""CREATE INDEX IF NOT EXISTS scheduled_leases ON leases(scheduled_at)
                    WHERE scheduled_at IS NOT NULL AND status='queued'""")
                db.execute("DROP TRIGGER IF EXISTS discord_lease_queued")
                db.execute("""CREATE TRIGGER discord_lease_queued AFTER INSERT ON leases WHEN NEW.status='queued'
                    BEGIN
                        INSERT INTO discord_outbox(owner_uid, category, object_id, event)
                        SELECT p.owner_uid, 'lease', NEW.id, CASE WHEN NEW.scheduled_at IS NULL THEN 'queued' ELSE 'reserved' END
                        FROM notification_preferences p JOIN discord_links d ON d.owner_uid=p.owner_uid
                        WHERE p.owner_uid=NEW.owner_uid AND p.lease_events=1;
                    END""")
                db.execute("PRAGMA user_version=24")
                version = 24
            if version == 24:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(leases)")}
                for column, definition in (("duration_mode", "TEXT NOT NULL DEFAULT 'fixed'"),
                                           ("minimum_minutes", "INTEGER"), ("allocated_minutes", "INTEGER")):
                    if column not in columns:
                        db.execute(f"ALTER TABLE leases ADD COLUMN {column} {definition}")
                db.execute("PRAGMA user_version=25")
                version = 25
            if version == 25:
                # An administrator's request to take a lease's workload down; the GPU worker runs it.
                db.execute("""CREATE TABLE IF NOT EXISTS gpu_admin_takedowns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    lease_id INTEGER NOT NULL REFERENCES leases(id),
                    actor_uid TEXT NOT NULL, force INTEGER NOT NULL CHECK(force IN (0, 1)),
                    requested_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
                    result TEXT CHECK(result IN ('done', 'refused', 'failed')), message TEXT
                )""")
                db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_pending_takedown
                    ON gpu_admin_takedowns(lease_id) WHERE finished_at IS NULL""")
                db.execute("PRAGMA user_version=26")
                version = 26
            if version == 26:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(gpu_admin_takedowns)")}
                if "operation" not in columns:
                    db.execute("""ALTER TABLE gpu_admin_takedowns ADD COLUMN operation
                        TEXT NOT NULL DEFAULT 'takedown' CHECK(operation IN ('takedown', 'restart'))""")
                db.execute("PRAGMA user_version=27")
                version = 27
            if version == 27:
                # A start that is re-checked and returned to the queue is still
                # the same start attempt; announce it only once.
                db.execute("DROP TRIGGER IF EXISTS discord_lease_progress")
                db.execute("""CREATE TRIGGER discord_lease_progress AFTER UPDATE OF status ON leases
                    WHEN OLD.status != NEW.status AND NEW.status IN ('starting','blocked','recovery_required')
                    BEGIN
                        INSERT INTO discord_outbox(owner_uid, category, object_id, event)
                        SELECT p.owner_uid, 'lease', NEW.id, NEW.status FROM notification_preferences p
                        JOIN discord_links d ON d.owner_uid=p.owner_uid
                        WHERE p.owner_uid=NEW.owner_uid AND p.lease_events=1
                          AND (NEW.status != 'starting' OR NOT EXISTS (
                              SELECT 1 FROM discord_outbox o WHERE o.category='lease'
                                AND o.object_id=NEW.id AND o.event='starting'));
                    END""")
                db.execute("PRAGMA user_version=28")
                version = 28
            if version == 28:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(leases)")}
                for column, definition in (
                    ("visibility", "TEXT NOT NULL DEFAULT 'members' CHECK (visibility IN ('private','members','accounts'))"),
                    ("shared_uids", "TEXT NOT NULL DEFAULT '[]'"),
                ):
                    if column not in columns:
                        db.execute(f"ALTER TABLE leases ADD COLUMN {column} {definition}")
                db.execute("PRAGMA user_version=29")
                version = 29
            if version == 29:
                db.execute("""CREATE TABLE IF NOT EXISTS shared_schedules (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL, service_id TEXT NOT NULL,
                    revision_id INTEGER REFERENCES service_revisions(id),
                    cron TEXT NOT NULL, start_day TEXT NOT NULL, end_day TEXT NOT NULL,
                    exclusions TEXT NOT NULL, mode TEXT NOT NULL CHECK(mode IN ('fixed','window','deadline')),
                    end_clock TEXT NOT NULL, minutes INTEGER NOT NULL, minimum INTEGER NOT NULL,
                    marker INTEGER NOT NULL, retries INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    after_id INTEGER REFERENCES shared_schedules(id),
                    created_by TEXT NOT NULL, created_at TEXT NOT NULL
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS shared_runs (
                    id INTEGER PRIMARY KEY, schedule_id INTEGER NOT NULL REFERENCES shared_schedules(id),
                    opens TEXT NOT NULL, closes TEXT NOT NULL, reserve_at TEXT,
                    state TEXT NOT NULL, reason TEXT, retry_at TEXT, manual INTEGER NOT NULL DEFAULT 0,
                    late INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(schedule_id,opens)
                )""")
                db.execute("""CREATE INDEX IF NOT EXISTS shared_pending ON shared_runs(state, opens)""")
                db.execute("""CREATE TABLE IF NOT EXISTS shared_audit (
                    id INTEGER PRIMARY KEY, schedule_id INTEGER NOT NULL REFERENCES shared_schedules(id),
                    action TEXT NOT NULL, actor_uid TEXT NOT NULL, recorded_at TEXT NOT NULL
                )""")
                columns = {row["name"] for row in db.execute("PRAGMA table_info(leases)")}
                if "shared_run_id" not in columns:
                    db.execute("ALTER TABLE leases ADD COLUMN shared_run_id INTEGER REFERENCES shared_runs(id)")
                    db.execute("ALTER TABLE leases ADD COLUMN shared_claimed_at TEXT")
                db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS shared_one_live_attempt ON leases(shared_run_id)
                    WHERE shared_run_id IS NOT NULL AND status NOT IN ('failed','completed','cancelled')""")
                db.execute("CREATE INDEX IF NOT EXISTS shared_attempts ON leases(shared_run_id, id)")
                db.execute("PRAGMA user_version=30")
                version = 30
            if version == 30:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(leases)")}
                for column in ("gap_start", "gap_end"):
                    if column not in columns:
                        db.execute(f"ALTER TABLE leases ADD COLUMN {column} TEXT")
                db.execute("""CREATE INDEX IF NOT EXISTS queued_gap_deadlines ON leases(gap_end)
                            WHERE status='queued' AND gap_end IS NOT NULL""")
                db.execute("PRAGMA user_version=31")
                version = 31
            if version == 31:
                db.execute("""CREATE TABLE IF NOT EXISTS gpu_lease_activity (
                    lease_id INTEGER PRIMARY KEY REFERENCES leases(id),
                    ready_at TEXT NOT NULL,
                    first_used_at TEXT,
                    last_used_at TEXT,
                    is_working INTEGER NOT NULL DEFAULT 0 CHECK(is_working IN (0, 1)),
                    is_job INTEGER NOT NULL DEFAULT 0 CHECK(is_job IN (0, 1)),
                    work_counts TEXT NOT NULL DEFAULT '{}',
                    checked_at TEXT,
                    warning_kind TEXT CHECK(warning_kind IN ('unused', 'idle', 'suggest', 'final')),
                    warned_at TEXT,
                    final_warned_at TEXT,
                    final_warned_for TEXT,
                    return_at TEXT,
                    grace_count INTEGER NOT NULL DEFAULT 0,
                    grace_until TEXT,
                    grace_at TEXT
                )""")
                # Pre-existing ready leases start their unused clock from upgrade time,
                # never retroactively penalizing untracked time before migration.
                db.execute("""INSERT OR IGNORE INTO gpu_lease_activity(lease_id, ready_at)
                    SELECT id, ? FROM leases WHERE status='ready'""", (timestamp(utcnow()),))
                db.execute("PRAGMA user_version=32")
                version = 32
            if version == 32:
                db.execute("""CREATE TABLE IF NOT EXISTS api_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_uid TEXT NOT NULL,
                    name TEXT NOT NULL,
                    key_prefix TEXT NOT NULL,
                    key_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT,
                    last_used_at TEXT,
                    revoked_at TEXT
                )""")
                db.execute("CREATE INDEX IF NOT EXISTS api_keys_owner ON api_keys(owner_uid, id)")
                db.execute("PRAGMA user_version=33")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=5000")
        return db

    def notification_preferences(self, principal):
        role(principal, self.policy)
        with closing(self.connect()) as db:
            row = db.execute("SELECT lease_events, service_events FROM notification_preferences WHERE owner_uid=?", (principal.uid,)).fetchone()
        return {key: bool(row[key]) if row else False for key in ("lease_events", "service_events")}

    def set_notification_preferences(self, principal, values):
        role(principal, self.policy)
        keys = {"lease_events", "service_events"}
        if not isinstance(values, dict) or set(values) != keys or any(type(values[key]) is not bool for key in keys):
            raise ValueError("알림 설정을 확인하세요.")
        with self.transaction() as db:
            db.execute("""INSERT INTO notification_preferences(owner_uid, job_events, lease_events, service_events, updated_at)
                          VALUES (?, 0, ?, ?, ?) ON CONFLICT(owner_uid) DO UPDATE SET lease_events=excluded.lease_events,
                          service_events=excluded.service_events, updated_at=excluded.updated_at""",
                       (principal.uid, int(values["lease_events"]), int(values["service_events"]), timestamp(utcnow())))

    @contextmanager
    def transaction(self):
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _queue_service_notice(db, service_id, object_id, event):
        db.execute("""INSERT INTO discord_outbox(owner_uid, category, object_id, event)
            SELECT s.owner_uid, 'service', ?, ? FROM services s
            JOIN notification_preferences p ON p.owner_uid=s.owner_uid AND p.service_events=1
            JOIN discord_links d ON d.owner_uid=s.owner_uid WHERE s.id=?""",
            (object_id, event, service_id))

    def register(self, principal, raw):
        role(principal, self.policy)
        spec = require_gpu(validate_spec(raw, self.policy))
        with self.transaction() as db:
            created = timestamp(utcnow())
            encoded = json.dumps(spec, ensure_ascii=False, sort_keys=True)
            db.execute("INSERT INTO services(id, owner_uid, spec, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
                       (spec["id"], principal.uid, encoded, created))
            db.execute("INSERT INTO service_revisions(service_id, spec, status, requested_by, created_at) VALUES (?, ?, 'pending', ?, ?)",
                       (spec["id"], encoded, principal.uid, created))
        return spec

    def decide(self, principal, service_id, approved):
        if role(principal, self.policy) != "admin":
            raise PermissionError("관리자 승인이 필요합니다.")
        if type(approved) is not bool:
            raise ValueError("승인 여부를 확인하세요.")
        with self.transaction() as db:
            if approved:
                row = db.execute("SELECT spec FROM services WHERE id=? AND status='pending' AND deleted_at IS NULL", (service_id,)).fetchone()
                if not row:
                    raise ValueError("승인 대기 중인 서비스가 아닙니다.")
                spec = require_gpu(validate_spec(json.loads(row["spec"]), self.policy))
                if spec["id"] != service_id:
                    raise ValueError("서비스 명세가 일치하지 않습니다.")
            updated = db.execute("UPDATE services SET status=?, decided_at=?, decided_by=? WHERE id=? AND status='pending' AND deleted_at IS NULL",
                                 ("approved" if approved else "rejected", timestamp(utcnow()), principal.uid, service_id))
            if updated.rowcount != 1:
                raise ValueError("승인 대기 중인 서비스가 아닙니다.")
            revision = db.execute("UPDATE service_revisions SET status=?, decided_at=?, decided_by=? WHERE service_id=? AND status='pending'",
                                  ("approved" if approved else "rejected", timestamp(utcnow()), principal.uid, service_id))
            if revision.rowcount != 1:
                raise RuntimeError("Initial service revision is inconsistent")
            revision_id = db.execute("SELECT id FROM service_revisions WHERE service_id=? ORDER BY id LIMIT 1", (service_id,)).fetchone()[0]
            self._queue_service_notice(db, service_id, revision_id, "registration_approved" if approved else "registration_rejected")

    def request_image_update(self, principal, service_id, image):
        return self.request_spec_update(principal, service_id, {"image": image})

    def request_spec_update(self, principal, service_id, changes):
        actor_role = role(principal, self.policy)
        allowed = {"name", "description", "image", "cpus", "memory_mib", "pids", "environment"}
        if not isinstance(changes, dict) or not changes or set(changes) - allowed:
            raise ValueError("변경할 수 없는 설정입니다.")
        with self.transaction() as db:
            service = db.execute("SELECT * FROM services WHERE id=?", (service_id,)).fetchone()
            if not service or (service["owner_uid"] != principal.uid and actor_role != "admin"):
                raise PermissionError("서비스를 관리할 권한이 없습니다.")
            if service["deleted_at"] is not None or service["status"] != "approved":
                raise ValueError("승인된 서비스만 이미지를 변경할 수 있습니다.")
            old = require_gpu(json.loads(service["spec"]))
            spec = validate_spec({**old, **changes}, self.policy)
            if spec == old:
                raise ValueError("현재 승인된 설정과 같습니다.")
            if db.execute("SELECT 1 FROM service_revisions WHERE service_id=? AND status='pending'", (service_id,)).fetchone():
                raise ValueError("이미 검토 중인 변경 요청이 있습니다.")
            cursor = db.execute("""INSERT INTO service_revisions(service_id, spec, status, requested_by, created_at)
                                   VALUES (?, ?, 'pending', ?, ?)""",
                                (service_id, json.dumps(spec, ensure_ascii=False, sort_keys=True), principal.uid, timestamp(utcnow())))
            return cursor.lastrowid

    def decide_image_update(self, principal, revision_id, approved):
        if role(principal, self.policy) != "admin":
            raise PermissionError("관리자 승인이 필요합니다.")
        if type(revision_id) is not int or revision_id < 1 or type(approved) is not bool:
            raise ValueError("요청을 확인하세요.")
        with self.transaction() as db:
            row = db.execute("""SELECT r.*, s.status AS service_status, s.deleted_at AS service_deleted_at FROM service_revisions r
                                JOIN services s ON s.id=r.service_id WHERE r.id=?""", (revision_id,)).fetchone()
            if not row or row["status"] != "pending" or row["service_status"] != "approved" or row["service_deleted_at"] is not None:
                raise ValueError("검토 대기 중인 이미지 변경이 아닙니다.")
            if approved:
                spec = require_gpu(validate_spec(json.loads(row["spec"]), self.policy))
                if spec["id"] != row["service_id"]:
                    raise ValueError("서비스 명세가 일치하지 않습니다.")
                db.execute("UPDATE services SET spec=? WHERE id=?", (json.dumps(spec, ensure_ascii=False, sort_keys=True), row["service_id"]))
            db.execute("UPDATE service_revisions SET status=?, decided_at=?, decided_by=? WHERE id=? AND status='pending'",
                       ("approved" if approved else "rejected", timestamp(utcnow()), principal.uid, revision_id))
            self._queue_service_notice(db, row["service_id"], revision_id, "revision_approved" if approved else "revision_rejected")

    def attest_gpu_compatibility(self, principal, revision_id, cpu_evidence, gpu_evidence):
        """Record manual CPU and V100 checks for the currently approved revision."""
        if role(principal, self.policy) != "admin":
            raise PermissionError("관리자만 호환성 검증을 기록할 수 있습니다.")
        if type(revision_id) is not int or revision_id < 1:
            raise ValueError("서비스 버전을 확인하세요.")
        for evidence in (cpu_evidence, gpu_evidence):
            if (not isinstance(evidence, str) or not 10 <= len(evidence.strip()) <= 500
                    or any(ord(c) < 32 or ord(c) == 127 for c in evidence)):
                raise ValueError("각 호환성 확인 근거를 10~500자로 입력하세요.")
        with self.transaction() as db:
            row = db.execute("""SELECT r.spec, r.status, s.spec AS current_spec, s.status AS service_status,
                                       s.deleted_at FROM service_revisions r JOIN services s ON s.id=r.service_id
                                       WHERE r.id=?""", (revision_id,)).fetchone()
            if not row or row["status"] != "approved" or row["service_status"] != "approved" or row["deleted_at"] is not None:
                raise ValueError("승인된 현재 버전이 아닙니다.")
            spec = validate_spec(json.loads(row["spec"]), self.policy)
            if spec != json.loads(row["current_spec"]) or not spec["gpu"]:
                raise ValueError("현재 승인된 GPU 서비스만 검증할 수 있습니다.")
            db.execute("""INSERT INTO gpu_compatibility_checks(revision_id, checked_by, checked_at, cpu_evidence, gpu_evidence)
                          VALUES (?, ?, ?, ?, ?) ON CONFLICT(revision_id) DO UPDATE SET checked_by=excluded.checked_by,
                          checked_at=excluded.checked_at, cpu_evidence=excluded.cpu_evidence, gpu_evidence=excluded.gpu_evidence""",
                       (revision_id, principal.uid, timestamp(utcnow()), cpu_evidence.strip(), gpu_evidence.strip()))

    def request_service_deletion(self, principal, service_id, reason):
        actor = role(principal, self.policy)
        if (not isinstance(service_id, str) or not SERVICE_ID.fullmatch(service_id)
                or not isinstance(reason, str) or len(reason) > 300
                or any(ord(c) < 32 or ord(c) == 127 for c in reason)):
            raise ValueError("삭제 요청을 확인하세요.")
        with self.transaction() as db:
            service = db.execute("SELECT owner_uid, deleted_at FROM services WHERE id=?", (service_id,)).fetchone()
            if not service or (service["owner_uid"] != principal.uid and actor != "admin"):
                raise PermissionError("서비스를 관리할 권한이 없습니다.")
            if service["deleted_at"] is not None:
                raise ValueError("이미 삭제된 서비스입니다.")
            if db.execute("SELECT 1 FROM service_deletion_requests WHERE service_id=? AND status='pending'", (service_id,)).fetchone():
                raise ValueError("이미 검토 중인 삭제 요청이 있습니다.")
            return db.execute("""INSERT INTO service_deletion_requests(service_id, requested_by, requested_at, reason, status)
                                 VALUES (?, ?, ?, ?, 'pending')""",
                              (service_id, principal.uid, timestamp(utcnow()), reason.strip())).lastrowid

    def cancel_service_deletion(self, principal, request_id):
        actor = role(principal, self.policy)
        if type(request_id) is not int or request_id < 1:
            raise ValueError("삭제 요청 번호를 확인하세요.")
        with self.transaction() as db:
            row = db.execute("""SELECT d.status, s.owner_uid FROM service_deletion_requests d
                                JOIN services s ON s.id=d.service_id WHERE d.id=?""", (request_id,)).fetchone()
            if not row or (row["owner_uid"] != principal.uid and actor != "admin"):
                raise PermissionError("삭제 요청을 관리할 권한이 없습니다.")
            if row["status"] != "pending":
                raise ValueError("검토 중인 삭제 요청만 취소할 수 있습니다.")
            db.execute("UPDATE service_deletion_requests SET status='cancelled', decided_by=?, decided_at=? WHERE id=?",
                       (principal.uid, timestamp(utcnow()), request_id))

    def decide_service_deletion(self, principal, request_id, approved, *, verify_legacy_stopped=None):
        if role(principal, self.policy) != "admin":
            raise PermissionError("관리자 승인이 필요합니다.")
        if type(request_id) is not int or request_id < 1 or type(approved) is not bool:
            raise ValueError("삭제 승인을 확인하세요.")
        with self.transaction() as db:
            row = db.execute("""SELECT d.service_id, d.status, s.deleted_at, s.spec FROM service_deletion_requests d
                                JOIN services s ON s.id=d.service_id WHERE d.id=?""", (request_id,)).fetchone()
            if not row or row["status"] != "pending" or row["deleted_at"] is not None:
                raise ValueError("검토 중인 삭제 요청이 아닙니다.")
            now = timestamp(utcnow())
            if approved:
                service_id = row["service_id"]
                gpu_active = db.execute("""SELECT 1 FROM leases WHERE service_id=?
                    AND status IN ('queued','starting','ready','draining','stopping','blocked','recovery_required') LIMIT 1""", (service_id,)).fetchone()
                if gpu_active:
                    raise DeletionBlocked("대기·실행·복구 중인 작업이나 사용권이 있어 삭제할 수 없습니다. 먼저 안전하게 처리해 주세요.")
                downloading = db.execute("""SELECT 1 FROM image_downloads i JOIN service_revisions r ON r.id=i.revision_id
                    WHERE r.service_id=? AND i.status IN ('downloading','recovery_required') LIMIT 1""", (service_id,)).fetchone()
                if downloading:
                    raise DeletionBlocked("이미지 다운로드가 진행 중이거나 복구 대기 중입니다.")
                if not json.loads(row["spec"])["gpu"]:
                    # Nothing can start these any more, but a container from before
                    # the CPU features were removed may still be running.
                    runs = [item[0] for item in db.execute("""SELECT id FROM cpu_runs WHERE service_id=?
                        AND status IN ('starting','running','blocked','recovery_required') ORDER BY id""", (service_id,))]
                    used_web = db.execute("SELECT 1 FROM member_web_operations WHERE service_id=? LIMIT 1",
                                          (service_id,)).fetchone()
                    if runs or used_web:
                        try:
                            stopped = verify_legacy_stopped is not None and verify_legacy_stopped(service_id, runs)
                        except Exception as exc:
                            raise DeletionBlocked("이전 CPU 컨테이너의 종료 상태를 확인할 수 없습니다.") from exc
                        if stopped is not True:
                            raise DeletionBlocked("이전 CPU 컨테이너가 종료된 것을 확인한 뒤 삭제를 승인해 주세요.")
                db.execute("""UPDATE image_downloads SET status='failed', reason='service archived', finished_at=?
                    WHERE status='queued' AND revision_id IN (SELECT id FROM service_revisions WHERE service_id=?)""",
                    (now, service_id))
                db.execute("UPDATE services SET deleted_at=? WHERE id=? AND deleted_at IS NULL", (now, service_id))
                db.execute("""UPDATE service_revisions SET status='rejected', decided_at=?, decided_by=?
                              WHERE service_id=? AND status='pending'""", (now, principal.uid, service_id))
            db.execute("UPDATE service_deletion_requests SET status=?, decided_by=?, decided_at=? WHERE id=?",
                       ('approved' if approved else 'rejected', principal.uid, now, request_id))
            self._queue_service_notice(db, row["service_id"], request_id, "deletion_approved" if approved else "deletion_rejected")

    def lease_revision(self, db, principal, service_id, *, allowed_modes=None):
        service = db.execute("SELECT owner_uid FROM services WHERE id=?", (service_id,)).fetchone()
        if service and service["owner_uid"] != principal.uid and role(principal, self.policy) != "admin":
            raise PermissionError("서비스 소유자 또는 관리자만 요청할 수 있습니다.")
        return self.approved_gpu_revision(db, service_id, allowed_modes=allowed_modes)

    def approved_gpu_revision(self, db, service_id, *, allowed_modes):
        service = db.execute("SELECT * FROM services WHERE id=?", (service_id,)).fetchone()
        if not service or service["deleted_at"] is not None or service["status"] != "approved" or not json.loads(service["spec"])["gpu"]:
            raise ValueError("승인된 GPU 서비스가 아닙니다.")
        if allowed_modes is not None and json.loads(service["spec"])["mode"] not in allowed_modes:
            raise ValueError("현재는 GPU 일회성 작업만 요청할 수 있습니다.")
        revision = db.execute("""SELECT id, spec FROM service_revisions WHERE service_id=? AND status='approved' AND spec=?
                                 ORDER BY id DESC LIMIT 1""", (service_id, service["spec"])).fetchone()
        if not revision:
            raise ValueError("현재 승인된 서비스 버전을 확인할 수 없습니다.")
        validate_spec(json.loads(revision["spec"]), self.policy)
        check = db.execute("""SELECT checked_by, checked_at, cpu_evidence, gpu_evidence FROM gpu_compatibility_checks
                              WHERE revision_id=?""", (revision["id"],)).fetchone()
        if not check or not all(check[key] for key in ("checked_by", "checked_at", "cpu_evidence", "gpu_evidence")):
            raise ValueError("운영진의 CPU 및 V100 호환성 검증이 필요합니다.")
        return revision

    def request_lease(self, principal, service_id, gpu_group, minutes, purpose="", *, allowed_modes=None,
                      scheduled_at=None, duration_mode="fixed", minimum_minutes=None, gap=None,
                      visibility="private", shared_uids="[]"):
        role(principal, self.policy)
        if not isinstance(gpu_group, str) or not SERVICE_ID.fullmatch(gpu_group) or gpu_group != service_id:
            raise ValueError("서비스의 GPU 그룹이 일치하지 않습니다.")
        if not isinstance(purpose, str) or len(purpose) > 500:
            raise ValueError("작업 목적은 500자 이하여야 합니다.")
        with self.transaction() as db:
            revision = self.lease_revision(db, principal, service_id, allowed_modes=allowed_modes)
            now = utcnow()
            minutes, minimum, opens, closes = request_duration(db, self.policy, minutes, duration_mode, minimum_minutes, scheduled_at, now, gap)
            scheduled = lease_request_time(db, principal, minutes, scheduled_at, self.policy, now)
            cursor = db.execute("""INSERT INTO leases(owner_uid, service_id, gpu_group, requested_minutes, purpose, status,
                                created_at, scheduled_at, duration_mode, minimum_minutes, gap_start, gap_end, visibility, shared_uids)
                                VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?)""",
                                (principal.uid, service_id, gpu_group, minutes, purpose, timestamp(now), scheduled,
                                 duration_mode, minimum, opens, closes, visibility, shared_uids))
            db.execute("INSERT INTO gpu_lease_bindings(lease_id, revision_id, spec) VALUES (?, ?, ?)",
                       (cursor.lastrowid, revision["id"], revision["spec"]))
            return cursor.lastrowid

    def record_lease_owner_name(self, principal, lease_id, name):
        """Remember how to show the requester to other members. Never used for authorization."""
        if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 48
                or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in name)):
            return
        with self.transaction() as db:
            db.execute("""INSERT OR IGNORE INTO lease_owner_names(lease_id, name)
                SELECT id, ? FROM leases WHERE id=? AND owner_uid=?""", (name.strip(), lease_id, principal.uid))

    def cancel(self, principal, lease_id):
        actor_role = role(principal, self.policy)
        with self.transaction() as db:
            row = db.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()
            if not row or (row["owner_uid"] != principal.uid and actor_role != "admin"):
                raise PermissionError("작업을 관리할 권한이 없습니다.")
            if row["status"] != "queued":
                raise ValueError("대기 중인 작업만 취소할 수 있습니다.")
            db.execute("UPDATE leases SET status='cancelled', ended_at=?, reason='cancelled' WHERE id=?",
                       (timestamp(utcnow()), lease_id))
            if row["scheduled_at"]:
                reservation_notice(db, lease_id, "reservation_cancelled")

    def extend(self, principal, lease_id, *, expected_extensions, now=None, units=1):
        actor_role = role(principal, self.policy)
        with self.transaction() as db:
            row = db.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()
            if not row or (row["owner_uid"] != principal.uid and actor_role != "admin"):
                raise PermissionError("사용권을 관리할 권한이 없습니다.")
            return extend_ready_lease(db, row, self.policy, expected_extensions, now or utcnow(), units)

    def keep_lease(self, principal, lease_id, *, now=None):
        actor_role = role(principal, self.policy)
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError("사용권 번호를 확인하세요.")
        with self.transaction() as db:
            row = db.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()
            if not row or (row["owner_uid"] != principal.uid and actor_role != "admin"):
                raise PermissionError("사용권을 관리할 권한이 없습니다.")
            return confirm_lease_active(db, row, self.policy, now or utcnow())

    def release(self, principal, lease_id):
        """Request a graceful return; the scheduler must still verify drain and stop."""
        actor_role = role(principal, self.policy)
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError("사용권 번호를 확인하세요.")
        now = utcnow()
        with self.transaction() as db:
            row = db.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()
            if not row or (row["owner_uid"] != principal.uid and actor_role != "admin"):
                raise PermissionError("사용권을 관리할 권한이 없습니다.")
            if row["status"] != "ready":
                raise ValueError("사용 중인 사용권만 반환할 수 있습니다.")
            db.execute("UPDATE leases SET status='draining', reason='released early' WHERE id=? AND status='ready'", (lease_id,))
            db.execute("INSERT INTO gpu_lease_events(lease_id, actor_uid, recorded_at, event) VALUES (?, ?, ?, 'release_requested')",
                       (lease_id, principal.uid, timestamp(now)))
            db.execute("UPDATE gpu_lease_activity SET warning_kind=NULL, return_at=NULL WHERE lease_id=?", (lease_id,))
            cancel_stale_idle_notices(db, lease_id, now)

    def list_api_keys(self, principal, *, now=None):
        role(principal, self.policy)
        now_ts = timestamp(now or utcnow())
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT id, name, key_prefix, created_at, expires_at, last_used_at
                FROM api_keys WHERE owner_uid=? AND revoked_at IS NULL ORDER BY id DESC""",
                (principal.uid,)).fetchall()
        return [{
            "id": row["id"],
            "name": row["name"],
            "key_prefix": row["key_prefix"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "last_used_at": row["last_used_at"],
            "expired": bool(row["expires_at"] and row["expires_at"] <= now_ts),
        } for row in rows]

    def create_api_key(self, principal, name, *, expires_days=90, now=None):
        role(principal, self.policy)
        if not isinstance(name, str):
            raise ValueError("API 키 이름을 1~64자로 입력하세요.")
        clean = name.strip()
        if not 1 <= len(clean) <= 64 or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in clean):
            raise ValueError("API 키 이름을 1~64자로 입력하세요.")
        if expires_days is not None and (type(expires_days) is not int or expires_days not in API_KEY_EXPIRY_DAYS):
            raise ValueError("API 키 유효 기간을 확인하세요.")
        raw_key = API_KEY_PREFIX + secrets.token_urlsafe(32)
        if not API_KEY_PATTERN.fullmatch(raw_key):
            raise RuntimeError("Generated API key does not match pattern")
        digest = hashlib.sha256(raw_key.encode("ascii")).hexdigest()
        prefix = raw_key[:12]
        current = now or utcnow()
        now_ts = timestamp(current)
        expires_ts = timestamp(current + timedelta(days=expires_days)) if expires_days is not None else None
        with self.transaction() as db:
            count = db.execute("SELECT count(*) FROM api_keys WHERE owner_uid=? AND revoked_at IS NULL",
                               (principal.uid,)).fetchone()[0]
            if count >= MAX_API_KEYS_PER_MEMBER:
                raise ApiKeyRefused(f"개인 API 키는 최대 {MAX_API_KEYS_PER_MEMBER}개까지 보유할 수 있습니다. 사용하지 않는 키를 먼저 폐기하세요.")
            db.execute("""DELETE FROM api_keys WHERE owner_uid=? AND revoked_at IS NOT NULL
                AND id NOT IN (SELECT id FROM api_keys WHERE owner_uid=? AND revoked_at IS NOT NULL ORDER BY id DESC LIMIT 20)""",
                (principal.uid, principal.uid))
            cursor = db.execute("""INSERT INTO api_keys(owner_uid, name, key_prefix, key_hash, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (principal.uid, clean, prefix, digest, now_ts, expires_ts))
            return {
                "id": cursor.lastrowid,
                "name": clean,
                "key": raw_key,
                "key_prefix": prefix,
                "created_at": now_ts,
                "expires_at": expires_ts,
            }

    def revoke_api_key(self, principal, key_id, *, now=None):
        role(principal, self.policy)
        if type(key_id) is not int or not 0 < key_id < 2**63:
            raise ValueError("API 키 번호를 확인하세요.")
        with self.transaction() as db:
            updated = db.execute("UPDATE api_keys SET revoked_at=? WHERE id=? AND owner_uid=? AND revoked_at IS NULL",
                                 (timestamp(now or utcnow()), key_id, principal.uid))
            if updated.rowcount != 1:
                raise ValueError("폐기할 API 키를 찾을 수 없습니다.")

    def authenticate_api_key(self, raw_key, *, now=None):
        if not isinstance(raw_key, str) or not API_KEY_PATTERN.fullmatch(raw_key):
            raise ApiKeyUnauthorized("유효하지 않은 API 키입니다.")
        digest = hashlib.sha256(raw_key.encode("ascii")).hexdigest()
        now_ts = timestamp(now or utcnow())
        with closing(self.connect()) as db:
            row = db.execute("""SELECT id, owner_uid, key_hash, expires_at, revoked_at, last_used_at
                FROM api_keys WHERE key_hash=?""", (digest,)).fetchone()
        if (row is None or not hmac.compare_digest(row["key_hash"], digest)
                or row["revoked_at"] is not None
                or (row["expires_at"] is not None and row["expires_at"] <= now_ts)):
            raise ApiKeyUnauthorized("유효하지 않거나 만료된 API 키입니다.")
        return {"id": row["id"], "owner_uid": row["owner_uid"], "last_used_at": row["last_used_at"]}

    def touch_api_key(self, key_id, last_used_at=None, *, now=None):
        current = now or utcnow()
        if last_used_at:
            try:
                if (current - datetime.fromisoformat(last_used_at)).total_seconds() < 60:
                    return
            except ValueError:
                pass
        with self.transaction() as db:
            db.execute("UPDATE api_keys SET last_used_at=? WHERE id=? AND revoked_at IS NULL",
                       (timestamp(current), key_id))
