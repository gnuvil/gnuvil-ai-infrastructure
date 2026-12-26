"""Member-facing GPU queue views and controls, independent of its runtime."""
from contextlib import closing
from datetime import date, datetime, time, timedelta
import json
from math import ceil
import re
import sqlite3

from platform_lease_access import can_access, sharing_values
from platform_state import (GPU_ACTIVE, KST, ReservationRefused, early_opening, extension_choices, forecast_allocations, gpu_drain_overdue, lease_request_time,
                            queue_windows, reservation_block, reservation_constraints, reservation_end, reservation_padding,
                            request_duration, role, timestamp, utcnow)


def _booking_rank(start, end, constraints, step, minimum, shutdown):
    """Prefer edges of free intervals that preserve usable, grid-aligned time."""
    earliest, _, intervals, _ = constraints
    left = max([earliest, *(finish for _, finish in intervals if finish <= start)])
    right = min((begin for begin, _ in intervals if begin >= end), default=None)
    grid = timedelta(minutes=step)
    # Round the left opening up and the next possible start after this booking
    # up to the same grid. The preceding reservation already includes teardown.
    before = (start - left) // grid * grid
    after = (right - end - shutdown) // grid * grid if right else None
    sides = [before] if after is None else [before, after]
    turn = -(-shutdown // grid) * grid
    usable = timedelta(minutes=minimum) + turn
    fragments = sum(timedelta() < room < usable for room in sides)
    return fragments, min(sides), start


class GpuQueueUnavailable(Exception):
    pass


class GpuQueue:
    def __init__(self, store, *, available=False, builtins=None, web_services=()):
        self.store, self.available = store, available is True
        self.builtins = dict(builtins or {})
        self.web_services = tuple(sorted(web_services))

    def snapshot(self, principal, preview=None):
        actor = role(principal, self.store.policy)
        now = utcnow()
        with closing(self.store.connect()) as db:
            db.execute("BEGIN")
            rows = db.execute("""SELECT l.id, l.owner_uid, l.shared_run_id, l.service_id, l.status, l.requested_minutes,
                       l.created_at, l.started_at, l.expires_at, l.extensions, l.reason, l.scheduled_at, l.reservation_delay, s.spec,
                       l.duration_mode, l.minimum_minutes, l.gap_start, l.gap_end, l.allocated_minutes, l.visibility, l.shared_uids,
                       (SELECT min(e.recorded_at) FROM gpu_lease_events e
                        WHERE e.lease_id=l.id AND e.event='release_requested') AS release_requested_at,
                       coalesce(b.work_status,w.work_status) AS work_status, coalesce(a.checked_at,b.checked_at,w.checked_at) AS checked_at,
                       coalesce(b.exit_code,w.exit_code) AS exit_code, b.name AS builtin_name, (b.lease_id IS NOT NULL) AS builtin,
                       b.service AS builtin_key, n.name AS holder_name,
                       (w.lease_id IS NOT NULL OR b.workload IS NOT NULL) AS has_workload,
                       a.lease_id AS activity_lease_id, a.ready_at AS activity_ready_at,
                       a.first_used_at, a.last_used_at, a.is_working, a.is_job,
                       a.warning_kind AS idle_warning, a.return_at AS idle_return_at,
                       a.grace_count AS idle_grace_count, a.grace_until AS idle_grace_until
                       FROM leases l LEFT JOIN services s ON s.id=l.service_id LEFT JOIN gpu_lease_workloads w ON w.lease_id=l.id
                       LEFT JOIN builtin_gpu_leases b ON b.lease_id=l.id
                       LEFT JOIN gpu_lease_activity a ON a.lease_id=l.id
                       LEFT JOIN lease_owner_names n ON n.lease_id=l.id
                       WHERE l.status IN ('queued','starting','ready','draining','stopping','blocked','recovery_required')
                       ORDER BY CASE WHEN l.status='queued' THEN 1 ELSE 0 END, l.scheduled_at, l.id""").fetchall()
            windows = db.execute("""SELECT s.service_id, r.opens, coalesce(r.reserve_at,r.closes) AS until_at,
                    json_extract(v.spec,'$.name') AS name
                FROM shared_runs r JOIN shared_schedules s ON s.id=r.schedule_id
                LEFT JOIN services v ON v.id=s.service_id
                WHERE s.enabled=1 AND r.opens<? AND coalesce(r.reserve_at,r.closes)>?
                  AND (r.state='waiting' OR (s.mode='deadline' AND r.state='booked' AND EXISTS
                      (SELECT 1 FROM leases l WHERE l.shared_run_id=r.id AND l.status='queued')))
                ORDER BY r.opens,r.id LIMIT 10""", (timestamp(now + timedelta(hours=24)), timestamp(now))).fetchall()
            current = next((row for row in rows if row["status"] != "queued"), None)
            options, extend_block = extension_choices(db, current, self.store.policy, now)
            opening = early_opening(db, self.store.policy, now) if self.available and not current else None
            candidate = self._preview_request(db, principal, now, **preview) if preview is not None else None
        active, waiting, reservations = None, [], []
        for row in rows:
            own = row['owner_uid'] == principal.uid
            can_manage = own or actor == 'admin'
            name = row['builtin_name'] or (json.loads(row['spec'])['name'] if row['spec'] else row['service_id'])
            item = {'id': row['id'], 'service_id': row['service_id'], 'service_name': name,
                    'status': row['status'], 'requested_minutes': row['requested_minutes'],
                    'created_at': row['created_at'], 'started_at': row['started_at'],
                    'gap_start': row['gap_start'], 'gap_end': row['gap_end'], 'duration_mode': row['duration_mode'], 'minimum_minutes': row['minimum_minutes'],
                    'allocated_minutes': row['allocated_minutes'],
                    'expires_at': row['expires_at'], 'extensions': row['extensions'],
                    'can_manage': can_manage, 'own': own, 'has_workload': bool(row['has_workload']),
                    'work_status': row['work_status'], 'work_checked_at': row['checked_at'], 'builtin': bool(row['builtin']),
                    'builtin_key': row['builtin_key'], 'holder_name': row['holder_name']}
            item["organization"] = row["shared_run_id"] is not None
            if item["organization"]:
                item["holder_name"] = "동아리 공용"
            item["visibility"] = row["visibility"]
            item["can_access"] = can_access(row, principal, self.store.policy)
            if own:
                item["shared_accounts"] = ", ".join(json.loads(row["shared_uids"]))
            if can_manage: item['reason'] = row['reason']
            if can_manage: item['exit_code'] = row['exit_code']
            if actor == "admin":
                item["owner_uid"] = row["owner_uid"]
                item["drain_overdue"] = gpu_drain_overdue(row, self.store.policy["gpu_jobs"]["drain_warning_seconds"], utcnow())
            if row["scheduled_at"]:
                item["scheduled_at"] = row["scheduled_at"]
                item["scheduled_end"] = timestamp(reservation_end(row))
                item["reservation_delay"] = row["reservation_delay"]
                if row["status"] == "queued" and not self.available and datetime.fromisoformat(row["scheduled_at"]) <= now:
                    item["reservation_delay"] = "GPU 사용권 실행기 응답을 기다리는 중입니다."
            if row["status"] != "queued":
                spec_mode = json.loads(row["spec"]).get("mode") if row["spec"] else None
                idle_exempt = bool(row["is_job"] or row["shared_run_id"] is not None or spec_mode == "job"
                                   or row["builtin_key"] in {"gpu-smoke", "gpu-heater"})
                if (not item["builtin"] and not idle_exempt and item["work_status"] == "running"
                        and row["activity_lease_id"] is not None):
                    item["work_status"] = "busy" if row["is_working"] else "idle"
                item["idle_exempt"] = idle_exempt
                item["first_used_at"] = row["first_used_at"]
                item["last_used_at"] = row["last_used_at"]
                is_working = bool(row["is_working"]) if row["activity_lease_id"] is not None else item["work_status"] in {"busy", "running"}
                item["is_working"] = is_working
                idle_state = None
                idle_minutes = None
                if not idle_exempt and row["status"] == "ready" and (row["activity_lease_id"] is not None or row["started_at"]):
                    if is_working:
                        idle_state = "working"
                    elif row["first_used_at"] is None:
                        idle_state = "unused"
                        anchor = datetime.fromisoformat(row["activity_ready_at"] or row["started_at"])
                        idle_minutes = max(0, int((now - anchor).total_seconds() // 60))
                    else:
                        idle_state = "idle"
                        anchor = datetime.fromisoformat(row["last_used_at"])
                        idle_minutes = max(0, int((now - anchor).total_seconds() // 60))
                item["idle_state"] = idle_state
                item["idle_minutes"] = idle_minutes
                warning = row["idle_warning"] if row["status"] == "ready" and not is_working and not idle_exempt else None
                return_at = row["idle_return_at"] if row["status"] == "ready" and not is_working and not idle_exempt else None
                max_grace = self.store.policy["leases"]["idle"]["max_grace_extensions"]
                grace_used = row["idle_grace_count"] or 0
                grace_until = row["idle_grace_until"]
                grace_active = bool(grace_until and datetime.fromisoformat(grace_until) > now and not is_working and row["status"] == "ready")
                item["idle_warning"] = warning if can_manage else None
                item["idle_return_at"] = return_at if can_manage else None
                item["idle_return_remaining_minutes"] = (
                    max(0, ceil((datetime.fromisoformat(return_at) - now).total_seconds() / 60))
                    if can_manage and return_at else None
                )
                if can_manage:
                    item["idle_grace_until"] = grace_until
                    item["idle_grace_active"] = grace_active
                    item["idle_grace_used"] = grace_used
                    item["idle_max_grace"] = max_grace
                    item["can_idle_keep"] = bool(row["status"] == "ready" and warning and grace_used < max_grace)
                    item["idle_grace_exhausted"] = bool(warning and grace_used >= max_grace)
                active = item
            elif row["scheduled_at"]:
                if own and opening and opening["id"] == row["id"] and opening["advance"]:
                    item["advance_minutes"] = opening["advance"]
                    item["advance_cost"] = opening["units"] * self.store.policy["leases"]["extension_minutes"]
                reservations.append(item)
            else:
                waiting.append(item)
        scheduling = self.store.policy["leases"]["reservations"]
        projected, planned = [*reservations], [*waiting]
        if candidate:
            (projected if candidate["scheduled_at"] else planned).append(candidate)
        forecast = forecast_allocations(planned, projected, active, self.store.policy, now,
                                        available=self.available, include_idle=candidate is not None)
        for item in planned:
            item["estimated_start_at"] = None
            if slot := forecast.get(item["id"]):
                start, minutes, after_reservation, fallback = slot
                item.update(estimated_start_at=timestamp(start),
                            estimated_end_at=timestamp(start + timedelta(minutes=minutes)),
                            estimated_minutes=minutes)
                if item is candidate:
                    item.update(after_reservation=after_reservation, fallback=fallback)
        if candidate:
            beginning = candidate.get("estimated_start_at")
            candidate["wait_minutes"] = max(0, int((datetime.fromisoformat(beginning) - now).total_seconds() // 60)) if beginning else None
        if active and actor == "admin":
            with closing(self.store.connect()) as db:
                for operation in ("takedown", "restart"):
                    request = db.execute("""SELECT force, requested_at, started_at, finished_at, result, message
                        FROM gpu_admin_takedowns WHERE lease_id=? AND operation=? ORDER BY id DESC LIMIT 1""",
                        (active["id"], operation)).fetchone()
                    active[operation] = dict(request) if request else None
        if active:
            active["extension_options"] = options
            active["extend_block_reason"] = extend_block
            if not extend_block:
                active["extend_block"] = None
            elif active["extensions"] >= self.store.policy["leases"]["max_extensions"]:
                active["extend_block"] = "limit"
            elif "대기 중" in extend_block:
                active["extend_block"] = "waiting"
            else:
                active["extend_block"] = "unavailable"
        shared_windows = [{"start": w["opens"], "end": w["until_at"],
                           "service": w["name"] or self.builtins.get(w["service_id"].removeprefix("builtin:"), w["service_id"])}
                          for w in windows] if self.store.policy["shared_schedules"]["enabled"] else []
        return {"shared_windows": shared_windows, "available": self.available, "builtins": self.builtins, "web_services": self.web_services,
                "active": active, "preview": candidate, "waiting": waiting[:101], "reservations": [item for index, item in enumerate(reservations) if index < 150 or item["own"]],
                "reservations_truncated": len(reservations) > 150, "reservation_policy": scheduling,
                "reservation_from": now.astimezone(KST).date().isoformat(),
                "reservation_until": (now.astimezone(KST) + timedelta(days=scheduling["horizon_days"])).date().isoformat(),
                "truncated": len(waiting) > 101, "max_extensions": self.store.policy["leases"]["max_extensions"],
                "extension_minutes": self.store.policy["leases"]["extension_minutes"],
                "idle_grace_minutes": self.store.policy["leases"]["idle"]["grace_minutes"],
                "idle_auto_return_enabled": self.store.policy["leases"]["idle"]["auto_return_enabled"]}

    def _preview_request(self, db, principal, now, service_id, minutes, *, scheduled_at=None,
                         duration_mode="fixed", minimum_minutes=None, gap=None):
        if not self.available:
            raise GpuQueueUnavailable("GPU 사용권 실행기가 연결되지 않았습니다.")
        if not isinstance(service_id, str):
            raise ReservationRefused("서비스를 선택하세요.")
        if service_id.startswith("builtin:"):
            name = self.builtins.get(service_id.removeprefix("builtin:"))
            if not name:
                raise ReservationRefused("신청할 수 있는 내장 서비스를 선택하세요.")
        else:
            modes = {"job", "service"} if service_id in self.web_services else {"job"}
            revision = self.store.lease_revision(db, principal, service_id, allowed_modes=modes)
            name = json.loads(revision["spec"])["name"]
        minutes, minimum, opens, closes = request_duration(db, self.store.policy, minutes, duration_mode, minimum_minutes, scheduled_at, now, gap)
        scheduled = lease_request_time(db, principal, minutes, scheduled_at, self.store.policy, now)
        if not scheduled and db.execute("""SELECT 1 FROM leases WHERE owner_uid=? AND gpu_group=? AND scheduled_at IS NULL
                      AND status IN ('queued','starting','ready','draining','stopping','blocked','recovery_required')""",
                                        (principal.uid, service_id)).fetchone():
            raise ReservationRefused("이미 해당 서비스에 대한 대기 또는 사용권이 있습니다.")
        item = {"id": None, "service_name": name, "requested_minutes": minutes, "minimum_minutes": minimum,
                "duration_mode": duration_mode, "scheduled_at": scheduled, "gap_start": opens, "gap_end": closes}
        if scheduled:
            item.update(estimated_start_at=scheduled, estimated_end_at=timestamp(reservation_end(item)),
                        estimated_minutes=minutes, scheduled_end=timestamp(reservation_end(item)))
        return item

    def availability(self, principal, day, minutes):
        role(principal, self.store.policy)
        if not self.available:
            raise GpuQueueUnavailable("GPU 사용권 실행기가 연결되지 않았습니다.")
        if (type(minutes) is not int or minutes not in self.store.policy["leases"]["durations_minutes"]
                or not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day)):
            raise ReservationRefused("예약 날짜와 사용 시간을 확인하세요.")
        now = utcnow()
        try:
            midnight = datetime.combine(date.fromisoformat(day), time.min, KST)
        except ValueError as exc:
            raise ReservationRefused("예약 날짜를 확인하세요.") from exc
        horizon = self.store.policy["leases"]["reservations"]["horizon_days"]
        if not now.astimezone(KST).date() <= midnight.date() <= (now.astimezone(KST) + timedelta(days=horizon)).date():
            raise ReservationRefused("예약 가능 기간을 벗어났습니다.")
        with closing(self.store.connect()) as db:
            db.execute("BEGIN")
            constraints = reservation_constraints(db, principal, self.store.policy, now)
            active, bookings, forecast, gaps = queue_windows(db, self.store.policy, now)
        options, reasons = [], set()
        startup, shutdown = reservation_padding(self.store.policy)
        minimum = min(self.store.policy["leases"]["durations_minutes"])
        best = None
        recommended = None
        step = self.store.policy["leases"]["reservations"]["slot_minutes"]
        for offset in range(0, 1440, step):
            start = midnight + timedelta(minutes=offset)
            reason = reservation_block(start, minutes, self.store.policy, constraints)
            if reason:
                reasons.add(reason)
            else:
                end = start + timedelta(minutes=minutes)
                options.append({"start": start.isoformat(timespec="minutes")[:16],
                                "end": end.isoformat(timespec="minutes")[:16]})
                rank = _booking_rank(start, end, constraints, step, minimum, shutdown)
                if best is None or rank < best:
                    best = rank
                    recommended = options[-1]["start"]
        # Only timestamps leave this endpoint, never owners or service names.
        segments = []
        tomorrow = midnight + timedelta(days=1)

        next_start = None
        _, latest, _, at_limit = constraints
        if not options and not at_limit and timedelta(minutes=minutes) > startup:
            candidate = tomorrow
            while candidate <= latest:
                if not reservation_block(candidate, minutes, self.store.policy, constraints):
                    next_start = candidate.isoformat(timespec="minutes")[:16]
                    break
                candidate += timedelta(minutes=step)

        def add(kind, start, end):
            if end > midnight and start < tomorrow and end > start:
                segments.append(dict(kind=kind, start=timestamp(start), end=timestamp(end)))

        def busy(kind, start, end):
            add(kind, start, end)
            add("buffer", end, end + shutdown)

        for booking in bookings:
            busy("reserved", datetime.fromisoformat(booking["scheduled_at"]), reservation_end(booking))
        if active and active["expires_at"]:
            busy("active", now, datetime.fromisoformat(active["expires_at"]))
        for ready, length, _, _ in forecast.values():
            if bookings:
                add("buffer", ready - startup, ready)
            busy("waiting", ready, ready + timedelta(minutes=length))

        choices = []
        for ready, close in gaps:
            if bookings:
                add("buffer", ready - startup, ready)
            if close:
                add("buffer", close, close + shutdown)
            if ready >= tomorrow or (close and close <= midnight):
                continue
            length = int((close - ready).total_seconds() // 60) if close else None
            if length is not None and length < minimum:
                continue
            choices.append(dict(start=timestamp(ready), end=timestamp(close) if close else None,
                                minutes=length, fits=length is None or length >= minutes))
        return {"slots": options, "recommended": recommended, "step": step,
                "next_start": next_start,
                "reasons": sorted(reasons), "segments": segments,
                "gaps": choices, "now": timestamp(now), "minimum": minimum}

    def request(self, principal, service_id, minutes, *, name=None, scheduled_at=None,
                duration_mode="fixed", minimum_minutes=None, gap=None, visibility="private", accounts=""):
        visibility, shared_uids = sharing_values(visibility, accounts)
        lease_id = self._enqueue(principal, service_id, minutes, scheduled_at, duration_mode, minimum_minutes, gap,
                                 visibility, shared_uids)
        self.store.record_lease_owner_name(principal, lease_id, name)
        return lease_id

    def update_sharing(self, principal, lease_id, visibility, accounts):
        role(principal, self.store.policy)
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError("사용권 번호를 확인하세요.")
        visibility, shared_uids = sharing_values(visibility, accounts)
        with self.store.transaction() as db:
            row = db.execute("""SELECT service_id FROM leases WHERE id=? AND owner_uid=?
                AND status IN ('ready','recovery_required') AND expires_at>?
                AND NOT EXISTS (SELECT 1 FROM gpu_lease_events WHERE lease_id=leases.id AND event='release_requested')""",
                (lease_id, principal.uid, timestamp(utcnow()))).fetchone()
            if not row:
                raise PermissionError("사용 중인 사용권의 소유자만 공개 범위를 변경할 수 있습니다.")
            db.execute("UPDATE leases SET visibility=?, shared_uids=? WHERE id=?", (visibility, shared_uids, lease_id))

    def _enqueue(self, principal, service_id, minutes, scheduled_at, duration_mode, minimum_minutes, gap,
                 visibility, shared_uids):
        if not self.available:
            raise GpuQueueUnavailable("GPU 사용권 실행기가 연결되지 않았습니다.")
        try:
            if isinstance(service_id, str) and service_id.startswith("builtin:"):
                key = service_id.removeprefix("builtin:")
                role(principal, self.store.policy)
                if key not in self.builtins:
                    raise ValueError("내장 서비스 또는 사용 시간을 확인하세요.")
                with self.store.transaction() as db:
                    now = utcnow()
                    minutes, minimum, opens, closes = request_duration(db, self.store.policy, minutes, duration_mode, minimum_minutes, scheduled_at, now, gap)
                    scheduled = lease_request_time(db, principal, minutes, scheduled_at, self.store.policy, now)
                    cursor = db.execute("""INSERT INTO leases(owner_uid,service_id,gpu_group,requested_minutes,purpose,status,
                        created_at,scheduled_at,duration_mode,minimum_minutes,gap_start,gap_end,visibility,shared_uids)
                        VALUES (?,?,?,?, '', 'queued', ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (principal.uid, service_id, service_id, minutes, timestamp(now), scheduled, duration_mode, minimum, opens, closes,
                         visibility, shared_uids))
                    db.execute("INSERT INTO builtin_gpu_leases(lease_id,service,name) VALUES (?,?,?)",
                               (cursor.lastrowid, key, self.builtins[key]))
                    return cursor.lastrowid
            modes = {"job", "service"} if isinstance(service_id, str) and service_id in self.web_services else {"job"}
            return self.store.request_lease(principal, service_id, service_id, minutes, allowed_modes=modes, scheduled_at=scheduled_at,
                                            duration_mode=duration_mode, minimum_minutes=minimum_minutes, gap=gap,
                                            visibility=visibility, shared_uids=shared_uids)
        except sqlite3.IntegrityError as exc:
            raise ValueError("이미 해당 서비스에 대한 대기 또는 사용권이 있습니다.") from exc

    def cancel(self, principal, lease_id):
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError('사용권 번호를 확인하세요.')
        self.store.cancel(principal, lease_id)

    def owned(self, principal, lease_id):
        actor = role(principal, self.store.policy)
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError('사용권 번호를 확인하세요.')
        with closing(self.store.connect()) as db:
            row = db.execute('SELECT id, owner_uid, service_id FROM leases WHERE id=?', (lease_id,)).fetchone()
        if not row or (row['owner_uid'] != principal.uid and actor != 'admin'):
            raise PermissionError('작업을 볼 권한이 없습니다.')
        return dict(row)

    def history(self, principal, page, *, service="", status="", start="", end=""):
        actor = role(principal, self.store.policy)
        states = {"", "queued", "starting", "ready", "draining", "stopping", "completed",
                  "failed", "cancelled", "blocked", "recovery_required"}
        if (type(page) is not int or not 1 <= page <= 10000
                or not isinstance(service, str) or len(service) > 64
                or any(ord(c) < 32 or ord(c) == 127 for c in service)
                or not isinstance(status, str) or status not in states):
            raise ValueError("GPU 이력 검색 조건을 확인하세요.")
        for value in (start, end):
            if not isinstance(value, str) or (value and (len(value) != 10 or date.fromisoformat(value).isoformat() != value)):
                raise ValueError("GPU 이력 검색 날짜를 확인하세요.")
        if start and end and start > end:
            raise ValueError("GPU 이력 검색 날짜를 확인하세요.")

        query = """SELECT l.id, l.owner_uid, l.service_id, l.status, l.created_at, l.started_at,
                          l.ended_at, l.reason, l.scheduled_at, l.allocated_minutes, CASE WHEN r.lease_id IS NULL THEN coalesce(b.exit_code,w.exit_code) END AS exit_code,
                          coalesce(b.name,json_extract(s.spec,'$.name'),l.service_id) AS service_name,
                          n.name AS owner_name,
                          CASE WHEN r.lease_id IS NULL THEN coalesce(b.work_status,w.work_status) END AS work_status,
                          ((w.lease_id IS NOT NULL OR b.workload IS NOT NULL) AND c.lease_id IS NULL AND r.lease_id IS NULL) AS has_workload,
                          (w.lease_id IS NOT NULL AND l.status IN ('completed','failed') AND l.ended_at IS NOT NULL
                            AND c.finished_at IS NULL AND r.lease_id IS NULL) AS cleanup_allowed,
                          c.requested_at AS cleanup_requested_at, c.finished_at AS cleaned_at, r.recorded_at AS idle_recovered_at
                   FROM leases l LEFT JOIN gpu_lease_workloads w ON w.lease_id=l.id
                   LEFT JOIN services s ON s.id=l.service_id
                   LEFT JOIN builtin_gpu_leases b ON b.lease_id=l.id
                   LEFT JOIN gpu_lease_cleanup c ON c.lease_id=l.id
                   LEFT JOIN gpu_idle_recovery_events r ON r.lease_id=l.id
                   LEFT JOIN lease_owner_names n ON n.lease_id=l.id"""
        clauses, params = [], []
        if actor != "admin":
            clauses.append("l.owner_uid=?")
            params.append(principal.uid)
        if service:
            clauses.append("(instr(lower(l.service_id),lower(?))>0 OR instr(lower(coalesce(b.name,json_extract(s.spec,'$.name'),'')),lower(?))>0)")
            params.extend((service, service))
        if status:
            clauses.append("l.status=?")
            params.append(status)
        if start:
            clauses.append("substr(l.created_at,1,10)>=?")
            params.append(start)
        if end:
            clauses.append("substr(l.created_at,1,10)<=?")
            params.append(end)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        with closing(self.store.connect()) as db:
            rows = db.execute(query + " ORDER BY l.id DESC LIMIT 21 OFFSET ?", (*params, (page - 1) * 20)).fetchall()
        items = [dict(row) for row in rows[:20]]
        if actor != "admin":
            for item in items:
                item.pop("owner_uid")
        return {"items": items, "page": page, "has_next": len(rows) > 20}

    def advance(self, principal, lease_id):
        role(principal, self.store.policy)
        if not self.available:
            raise GpuQueueUnavailable("GPU 사용권 실행기가 연결되지 않았습니다.")
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError("사용권 번호를 확인하세요.")
        with self.store.transaction() as db:
            opening = early_opening(db, self.store.policy, utcnow())
            if not opening or opening["id"] != lease_id or not opening["advance"]:
                raise ReservationRefused("지금은 앞당길 수 없습니다. 기존 예약을 확인하세요.")
            if opening["owner"] != principal.uid:
                raise PermissionError("본인의 예약만 앞당길 수 있습니다.")
            row = db.execute("SELECT scheduled_at FROM leases WHERE id=?", (lease_id,)).fetchone()
            start = datetime.fromisoformat(row["scheduled_at"]) - timedelta(minutes=opening["advance"])
            db.execute("""UPDATE leases SET scheduled_at=?, requested_minutes=requested_minutes+?,
                          extensions=extensions+?, reservation_reminded=1 WHERE id=? AND status='queued'""",
                       (timestamp(start), opening["advance"], opening["units"], lease_id))

    def extend(self, principal, lease_id, expected_extensions, units=1):
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError('사용권 번호를 확인하세요.')
        if not self.available:
            raise GpuQueueUnavailable('GPU 사용권 실행기가 연결되지 않았습니다.')
        return self.store.extend(principal, lease_id, expected_extensions=expected_extensions, units=units)

    def keep(self, principal, lease_id):
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError('사용권 번호를 확인하세요.')
        if not self.available:
            raise GpuQueueUnavailable('GPU 사용권 실행기가 연결되지 않았습니다.')
        return self.store.keep_lease(principal, lease_id)

    def release(self, principal, lease_id):
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError('사용권 번호를 확인하세요.')
        if not self.available:
            raise GpuQueueUnavailable('GPU 사용권 실행기가 연결되지 않았습니다.')
        self.store.release(principal, lease_id)

    def cleanup(self, principal, lease_id, runtime):
        """Remove only an exited member workload and its empty private network."""
        from platform_sandbox import RuntimeRefused
        from service_runtime import ControlRefused

        if role(principal, self.store.policy) != "admin":
            raise PermissionError("운영진 권한이 필요합니다.")
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError("사용권 번호를 확인하세요.")
        if not callable(getattr(runtime, "cleanup_exited", None)):
            raise GpuQueueUnavailable("GPU 작업 실행기를 확인할 수 없습니다.")
        try:
            with runtime.exclusive():
                with closing(self.store.connect()) as db:
                    row = db.execute("""SELECT l.service_id, l.status, l.ended_at, w.container_id AS recorded,
                        c.container_id, c.network_id, c.finished_at FROM leases l
                        JOIN gpu_lease_workloads w ON w.lease_id=l.id
                        LEFT JOIN gpu_lease_cleanup c ON c.lease_id=l.id
                        WHERE l.id=? AND NOT EXISTS (SELECT 1 FROM gpu_idle_recovery_events r WHERE r.lease_id=l.id)""", (lease_id,)).fetchone()
                if not row or row["status"] not in {"completed", "failed"} or not row["ended_at"]:
                    raise GpuQueueUnavailable("종료가 기록된 회원 GPU 작업만 정리할 수 있습니다.")
                if row["finished_at"]:
                    return
                if row["container_id"] is None:
                    container_id, network_id = runtime.cleanup_plan(row["service_id"], lease_id)
                    if container_id != row["recorded"]:
                        raise RuntimeRefused("recorded workload changed")
                    with self.store.transaction() as db:
                        db.execute("""INSERT INTO gpu_lease_cleanup(lease_id,actor_uid,container_id,network_id,requested_at)
                            VALUES (?,?,?,?,?)""", (lease_id, principal.uid, container_id, network_id, timestamp(utcnow())))
                else:
                    container_id, network_id = row["container_id"], row["network_id"]
                runtime.cleanup_exited(row["service_id"], lease_id, container_id, network_id)
                with self.store.transaction() as db:
                    db.execute("UPDATE gpu_lease_cleanup SET finished_at=? WHERE lease_id=?", (timestamp(utcnow()), lease_id))
        except (BlockingIOError, ControlRefused) as exc:
            raise GpuQueueUnavailable("다른 GPU 작업이 처리 중입니다. 잠시 후 다시 시도하세요.") from exc
        except (RuntimeRefused, ValueError, KeyError, TypeError) as exc:
            raise GpuQueueUnavailable("컨테이너 또는 네트워크 상태를 확인할 수 없습니다. 정리 이력을 확인하세요.") from exc

    def recover_absent(self, principal, lease_id, runtime):
        """Close a failed lease only after Docker confirms absence and GPU idle."""
        from platform_sandbox import RuntimeRefused
        from service_runtime import ControlRefused

        if role(principal, self.store.policy) != "admin":
            raise PermissionError("운영진 권한이 필요합니다.")
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError("사용권 번호를 확인하세요.")
        verify = getattr(runtime, "verify_absent_lease", None)
        if not callable(verify):
            raise GpuQueueUnavailable("GPU 작업 실행기를 확인할 수 없습니다.")
        try:
            with runtime.exclusive():
                with closing(self.store.connect()) as db:
                    row = db.execute("""SELECT l.status, l.reason, w.container_id, b.lease_id AS builtin
                        FROM leases l LEFT JOIN gpu_lease_workloads w ON w.lease_id=l.id
                        LEFT JOIN builtin_gpu_leases b ON b.lease_id=l.id WHERE l.id=?""", (lease_id,)).fetchone()
                if not row or row["status"] != "recovery_required" or row["builtin"] is not None:
                    raise GpuQueueUnavailable("복구 대기 중인 회원 GPU 작업만 처리할 수 있습니다.")
                if verify(lease_id, row["container_id"]) is not True:
                    raise GpuQueueUnavailable("관련 컨테이너가 남아 있거나 GPU 유휴 상태를 확인할 수 없습니다.")
                now = timestamp(utcnow())
                with self.store.transaction() as db:
                    changed = db.execute("""UPDATE leases SET status='failed', ended_at=?, reason='recovered_absent'
                        WHERE id=? AND status='recovery_required'""", (now, lease_id))
                    if changed.rowcount != 1:
                        raise GpuQueueUnavailable("사용권 상태가 바뀌었습니다. 다시 확인하세요.")
                    db.execute("""INSERT INTO gpu_idle_recovery_events
                        (lease_id,actor_uid,recorded_at,previous_reason,recorded_container_id) VALUES (?,?,?,?,?)""",
                        (lease_id, principal.uid, now, row["reason"] or "unknown", row["container_id"]))
        except (BlockingIOError, ControlRefused) as exc:
            raise GpuQueueUnavailable("다른 GPU 제어가 진행 중입니다. 잠시 후 다시 시도하세요.") from exc
        except (RuntimeRefused, OSError, ValueError, KeyError, TypeError) as exc:
            raise GpuQueueUnavailable("Docker 상태와 GPU 유휴 상태를 확인할 수 없습니다.") from exc

    def request_takedown(self, principal, lease_id, force):
        """Queue an administrator's takedown; the GPU worker stops the workload and ends the lease."""
        if role(principal, self.store.policy) != "admin":
            raise PermissionError("운영진 권한이 필요합니다.")
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError("사용권 번호를 확인하세요.")
        if type(force) is not bool:
            raise ValueError("강제 종료 선택을 확인하세요.")
        if not self.available:
            raise GpuQueueUnavailable("GPU 실행기가 멈춰 있어 웹에서 내릴 수 없습니다. 서버에서 "
                                      f"배포 폴더에서 `sudo python3 scripts/gpu-switch.py takedown --lease {lease_id}`를 실행하세요.")
        with self.store.transaction() as db:
            lease = db.execute("SELECT status FROM leases WHERE id=?", (lease_id,)).fetchone()
            if not lease or lease["status"] not in GPU_ACTIVE:
                raise GpuQueueUnavailable("진행 중인 사용권만 내릴 수 있습니다.")
            pending = db.execute("SELECT id, force, operation FROM gpu_admin_takedowns WHERE lease_id=? AND finished_at IS NULL",
                                 (lease_id,)).fetchone()
            if pending:
                if pending["operation"] == "restart":
                    raise GpuQueueUnavailable("서비스 재시작 요청을 처리 중입니다.")
                if force and not pending["force"]:
                    db.execute("UPDATE gpu_admin_takedowns SET force=1 WHERE id=? AND started_at IS NULL", (pending["id"],))
                return
            db.execute("INSERT INTO gpu_admin_takedowns(lease_id, actor_uid, force, requested_at) VALUES (?, ?, ?, ?)",
                       (lease_id, principal.uid, int(force), timestamp(utcnow())))

    def request_restart(self, principal, lease_id, runtime):
        if role(principal, self.store.policy) != "admin":
            raise PermissionError("운영진 권한이 필요합니다.")
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError("사용권 번호를 확인하세요.")
        if not self.available or not callable(getattr(runtime, "restart_llamacpp", None)):
            raise GpuQueueUnavailable("llama.cpp 재시작 실행기가 연결되지 않았습니다.")
        now = timestamp(utcnow())
        with self.store.transaction() as db:
            lease = db.execute("""SELECT l.status, l.expires_at, b.service, b.workload FROM leases l
                JOIN builtin_gpu_leases b ON b.lease_id=l.id WHERE l.id=?""", (lease_id,)).fetchone()
            if (not lease or lease["service"] != "llamacpp" or lease["status"] != "ready"
                    or not lease["workload"] or not lease["expires_at"] or lease["expires_at"] <= now):
                raise GpuQueueUnavailable("사용 중인 llama.cpp 사용권만 재시작할 수 있습니다.")
            pending = db.execute("""SELECT operation FROM gpu_admin_takedowns
                WHERE lease_id=? AND finished_at IS NULL""", (lease_id,)).fetchone()
            if pending:
                if pending["operation"] == "restart":
                    return
                raise GpuQueueUnavailable("서비스 내리기 요청을 처리 중입니다.")
            db.execute("""INSERT INTO gpu_admin_takedowns(lease_id, actor_uid, force, requested_at, operation)
                          VALUES (?, ?, 0, ?, 'restart')""", (lease_id, principal.uid, now))

    def recover(self, principal, lease_id, runtime):
        """Resolve a confirmed exited GPU job without signalling or deleting it."""
        from platform_sandbox import RuntimeRefused
        from service_runtime import ControlRefused
        if role(principal, self.store.policy) != 'admin':
            raise PermissionError('운영진 권한이 필요합니다.')
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError('사용권 번호를 확인하세요.')
        if runtime is None:
            raise GpuQueueUnavailable('GPU 작업 실행기가 연결되지 않았습니다.')
        try:
            with runtime.exclusive():
                builtin = getattr(runtime, "recover_builtin", None)
                if callable(builtin):
                    code = builtin(principal, lease_id)
                    if code is not None:
                        return code
                with closing(self.store.connect()) as db:
                    row = db.execute('''SELECT l.*, b.spec AS bound_spec, w.container_id FROM leases l
                        JOIN gpu_lease_bindings b ON b.lease_id=l.id
                        LEFT JOIN gpu_lease_workloads w ON w.lease_id=l.id WHERE l.id=?''', (lease_id,)).fetchone()
                if not row or row['status'] != 'recovery_required' or not row['reason']:
                    raise GpuQueueUnavailable('복구 대기 중인 사용권이 아닙니다.')
                lease = {'id': lease_id, 'service_id': row['service_id'], 'spec': json.loads(row['bound_spec']),
                         'container_id': row['container_id']}
                observation = runtime.recovery_observation(lease)
                if (not isinstance(observation, dict) or set(observation) != {'container_id', 'started_at', 'image_id', 'gpu_uuid', 'exit_code'}
                        or not isinstance(observation['container_id'], str) or not re.fullmatch(r'[a-f0-9]{64}', observation['container_id'])
                        or not isinstance(observation['image_id'], str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', observation['image_id'])
                        or not isinstance(observation['gpu_uuid'], str) or not re.fullmatch(r'GPU-[a-fA-F0-9-]{36}', observation['gpu_uuid'])
                        or not isinstance(observation['started_at'], str)
                        or type(observation['exit_code']) is not int or not 0 <= observation['exit_code'] <= 255):
                    raise GpuQueueUnavailable('작업 종료 상태를 확인할 수 없습니다.')
                if runtime.gpu_idle() is not True:
                    raise GpuQueueUnavailable('GPU 반환을 확인할 수 없습니다. 작업은 복구 대기 상태로 유지됩니다.')
                code, now = observation['exit_code'], timestamp(utcnow())
                with self.store.transaction() as db:
                    current = db.execute('SELECT status, reason FROM leases WHERE id=?', (lease_id,)).fetchone()
                    if not current or current['status'] != 'recovery_required' or current['reason'] != row['reason']:
                        raise GpuQueueUnavailable('사용권 상태가 변경되었습니다. 다시 확인하세요.')
                    old = db.execute('SELECT container_id, started_at, image_id, gpu_uuid FROM gpu_lease_workloads WHERE lease_id=?', (lease_id,)).fetchone()
                    identity = tuple(observation[key] for key in ('container_id', 'started_at', 'image_id', 'gpu_uuid'))
                    if old and tuple(old) != identity:
                        raise GpuQueueUnavailable('작업 식별 정보가 변경되었습니다.')
                    if not old:
                        db.execute('''INSERT INTO gpu_lease_workloads
                            (lease_id, container_id, started_at, image_id, gpu_uuid, work_status, checked_at, exit_code)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)''', (lease_id, *identity, 'completed' if code == 0 else 'failed', now, code))
                    else:
                        db.execute('UPDATE gpu_lease_workloads SET work_status=?, checked_at=?, exit_code=? WHERE lease_id=?',
                                   ('completed' if code == 0 else 'failed', now, code, lease_id))
                    db.execute("UPDATE leases SET status=?, ended_at=?, reason='recovered_exit' WHERE id=?",
                               ('completed' if code == 0 else 'failed', now, lease_id))
                    db.execute('''INSERT INTO gpu_lease_recovery_events
                        (lease_id, actor_uid, recorded_at, previous_reason, container_id, exit_code) VALUES (?, ?, ?, ?, ?, ?)''',
                        (lease_id, principal.uid, now, row['reason'], observation['container_id'], code))
                return code
        except (BlockingIOError, ControlRefused) as exc:
            raise GpuQueueUnavailable('다른 GPU 제어가 진행 중입니다. 잠시 후 다시 시도하세요.') from exc
        except (RuntimeRefused, ValueError, KeyError, TypeError) as exc:
            raise GpuQueueUnavailable("서비스가 아직 실행 중이거나 GPU가 비지 않아 복구하지 않았습니다. "
                                      "아래 '서비스 내리기'로 서비스를 내리면 사용권도 함께 끝납니다.") from exc
