"""Administrator-defined KST recurrences. Only the existing GPU worker starts workloads."""
from contextlib import closing
from datetime import date, datetime, time, timedelta
from functools import lru_cache
import json
import math
import re

from platform_sandbox import RuntimeRefused
from platform_state import (KST, ORGANIZATION, ReservationRefused, reservation_constraints,
                            reservation_end, reservation_padding, role, timestamp, utcnow)

DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
instant = datetime.fromisoformat


def clock(value):
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
        raise ReservationRefused("시각은 HH:MM으로 입력하세요.")
    return time.fromisoformat(value)


def cron_values(field, low, high):
    values = set()
    for part in field.split(","):
        if not re.fullmatch(r"(?:\*|[0-9]{1,2}(?:-[0-9]{1,2})?)(?:/[0-9]{1,2})?", part):
            raise ReservationRefused("Cron 숫자, 범위, 목록과 간격을 확인하세요.")
        base, _, step = part.partition("/")
        if base == "*":
            start, end = low, high
        else:
            left, _, right = base.partition("-")
            start, end = int(left), int(right or (high if step else left))
        if not low <= start <= end <= high or (step and not int(step)):
            raise ReservationRefused("Cron 값이 허용 범위를 벗어났습니다.")
        values.update(range(start, end + 1, int(step or 1)))
    return values


@lru_cache(maxsize=128)
def parse_cron(expression):
    fields = expression.split()
    if len(fields) != 5 or len(expression) > 100:
        raise ReservationRefused("Cron은 분 시 일 월 요일 순서로 입력하세요.")
    minute, hour, dom, month, dow = fields
    if not all(re.fullmatch(r"[0-9]{1,2}", value) for value in (hour, minute)):
        raise ReservationRefused("일정마다 하루 한 번 실행합니다. 분과 시에는 숫자 하나씩 입력하세요.")
    at = time(int(hour), int(minute))
    return (at, cron_values(dom, 1, 31), cron_values(month, 1, 12),
            {day % 7 for day in cron_values(dow, 0, 7)}, dom != "*" and dow != "*")


def occurrences(rule, first, last, shutdown):
    at, days, months, weekdays, either = parse_cron(rule["cron"])
    day = max(first, date.fromisoformat(rule["start_day"]))
    last = min(last, date.fromisoformat(rule["end_day"]))
    excluded = set(rule["exclusions"].split(","))
    while day <= last:
        tests = (day.day in days, day.isoweekday() % 7 in weekdays)
        if day.month in months and (any(tests) if either else all(tests)) and day.isoformat() not in excluded:
            opens = datetime.combine(day, at, KST)
            length = rule["minutes"] * MINUTE
            if rule["mode"] == "fixed":
                closes, reserve = opens + length, opens
            else:
                closes = datetime.combine(day, clock(rule["end_clock"]), KST)
                if closes <= opens:
                    closes += DAY
                closes -= shutdown
                reserve = closes - length if rule["mode"] == "deadline" else None
            yield opens, closes, reserve
        day += DAY


def split_usage(start, end):
    """Split occupancy at Korean midnights, including Monday's weekly reset."""
    start = start.astimezone(KST)
    while start < end:
        day = start.date()
        stop = min(end, datetime.combine(day + DAY, time.min, KST))
        yield day, (stop - start).total_seconds()
        start = stop


class SharedSchedules:
    def __init__(self, store, runtime):
        self.store, self.runtime = store, runtime
        self.limits = store.policy["shared_schedules"]
        self.startup, self.shutdown = reservation_padding(store.policy)
        self.horizon = DAY * store.policy["leases"]["reservations"]["horizon_days"]
        self.builtins = getattr(runtime, "builtins", {})
        self.web = getattr(runtime, "web_services", ())
        self.next_plan = None

    def target(self, db, service):
        if service.startswith("builtin:"):
            key = service.removeprefix("builtin:")
            if key not in self.builtins:
                raise ReservationRefused("현재 사용할 수 없는 내장 서비스입니다.")
            return None, self.builtins[key]
        modes = {"job", "service"} if service in self.web else {"job"}
        revision = self.store.approved_gpu_revision(db, service, allowed_modes=modes)
        return revision["id"], json.loads(revision["spec"])["name"]

    def valid(self, db, rule):
        try:
            revision, _ = self.target(db, rule["service_id"])
        except ValueError:
            return False
        return (self.limits["enabled"] and rule["enabled"] and revision == rule["revision_id"]
                and rule["minutes"] <= self.limits["max_runtime_minutes"])

    def normalize(self, db, fields, now):
        keys = {"name", "service_id", "cron", "start_day", "end_day", "exclusions",
                "mode", "end_clock", "minutes", "minimum", "marker", "retries", "after_id"}
        fields = {"after_id": "", **fields}
        if set(fields) != keys or any(not isinstance(v, str) for v in fields.values()):
            raise ReservationRefused("공용 작업 설정을 확인하세요.")
        rule = {key: value.strip() for key, value in fields.items()}
        if not 1 <= len(rule["name"]) <= 64 or not rule["name"].isprintable():
            raise ReservationRefused("작업 이름을 1~64자로 입력하세요.")
        if rule["mode"] not in {"fixed", "window", "deadline"} or rule["marker"] not in {"0", "1"}:
            raise ReservationRefused("실행 방식을 확인하세요.")
        for key in ("minutes", "minimum", "retries", "marker"):
            rule[key] = int(rule[key])
        if not (0 <= rule["retries"] <= self.limits["max_retries"]
                and 1 <= rule["minimum"] <= rule["minutes"]
                and rule["minutes"] <= min(self.limits["max_runtime_minutes"], self.limits["max_daily_gpu_minutes"],
                                           self.limits["max_weekly_gpu_minutes"])
                and rule["minimum"] * MINUTE + self.startup <= rule["minutes"] * MINUTE):
            raise ReservationRefused("최소 실행 시간과 준비 시간의 합, 최대 사용 시간, 재시도 한도를 확인하세요.")
        start, end = (date.fromisoformat(rule[key]) for key in ("start_day", "end_day"))
        today = now.astimezone(KST).date()
        if not today <= start <= end <= today + 730 * DAY:
            raise ReservationRefused("오늘부터 2년 안의 시작일과 종료일을 선택하세요.")
        rule.update(start_day=start.isoformat(), end_day=end.isoformat())
        excluded = {date.fromisoformat(v.strip()) for v in rule["exclusions"].split(",") if v.strip()}
        if len(excluded) > 60 or any(not start <= d <= end for d in excluded):
            raise ReservationRefused("기간 내 제외 날짜를 최대 60개 입력하세요.")
        rule["exclusions"] = ",".join(sorted(d.isoformat() for d in excluded))
        if rule["mode"] == "fixed":
            rule["end_clock"] = ""
        rule["cron"] = " ".join(rule["cron"].split())
        first = next(occurrences(rule, start, end, self.shutdown), None)
        if not first or first[1] - first[0] < rule["minutes"] * MINUTE:
            raise ReservationRefused("실행일이 없거나 사용 시간과 반환 여유가 실행 구간보다 깁니다.")
        rule["after_id"] = int(rule["after_id"]) if rule["after_id"] else None
        if rule["after_id"] is not None:
            if (rule["mode"] != "window" or not 0 < rule["after_id"] < 2**63
                    or not db.execute("SELECT 1 FROM shared_schedules WHERE id=? AND enabled=1", (rule["after_id"],)).fetchone()):
                raise ReservationRefused("선행 일정은 유동 실행에서만 활성 일정을 선택할 수 있습니다.")
        service = rule["service_id"]
        rule["revision_id"], _ = self.target(db, service)
        if rule["marker"] and service not in getattr(getattr(self.runtime, "storage", None), "limits", {}):
            raise ReservationRefused("처리 대상 확인에는 전용 저장소가 연결된 등록 서비스가 필요합니다.")
        return rule

    def budget(self, db, start, minutes, now, exclude=None):
        """Charge live holds at face value and ended attempts at measured occupancy."""
        day = start.astimezone(KST).date()
        monday = datetime.combine(day - DAY * day.weekday(), time.min, KST)
        end = start + minutes * MINUTE
        usage = {}
        for row in db.execute("""SELECT scheduled_at,requested_minutes,shared_claimed_at,ended_at,status
            FROM leases WHERE shared_run_id IS NOT NULL AND id IS NOT ?
            AND (ended_at IS NULL OR ended_at>?) AND scheduled_at<?""",
                              (exclude, timestamp(monday), timestamp(end + 7 * DAY))):
            if row["shared_claimed_at"]:
                beginning = instant(row["shared_claimed_at"])
                stop = instant(row["ended_at"]) if row["ended_at"] else max(now, reservation_end(row))
            elif row["status"] == "queued":
                beginning, stop = instant(row["scheduled_at"]), reservation_end(row)
            else:
                continue
            for d, seconds in split_usage(max(monday, beginning), stop):
                usage[d] = usage.get(d, 0) + seconds
        impacted = dict(split_usage(start, end))
        for d, seconds in impacted.items():
            usage[d] = usage.get(d, 0) + seconds
        for d in impacted:
            if usage[d] > 60 * self.limits["max_daily_gpu_minutes"]:
                return "일일 공용 GPU 예산 초과"
            week = d - DAY * d.weekday()
            if sum(usage.get(week + n * DAY, 0) for n in range(7)) > 60 * self.limits["max_weekly_gpu_minutes"]:
                return "주간 공용 GPU 예산 초과"
        return None

    def enqueue(self, db, rule, run_id, start, minutes, now):
        service = rule["service_id"]
        lease_id = db.execute("""INSERT INTO leases(owner_uid, service_id, gpu_group, requested_minutes,
            purpose, status, created_at, scheduled_at, visibility, shared_run_id)
            VALUES (?,?,?,?,'','queued',?,?,'members',?)""",
                              (ORGANIZATION, service, service, minutes, timestamp(now), timestamp(start), run_id)).lastrowid
        if rule["revision_id"] is None:
            key = service.removeprefix("builtin:")
            db.execute("INSERT INTO builtin_gpu_leases(lease_id,service,name) VALUES (?,?,?)",
                       (lease_id, key, self.builtins[key]))
        else:
            db.execute("""INSERT INTO gpu_lease_bindings(lease_id,revision_id,spec)
                SELECT ?,id,spec FROM service_revisions WHERE id=?""", (lease_id, rule["revision_id"]))
        db.execute("UPDATE shared_runs SET state='booked',reason=NULL,retry_at=NULL WHERE id=?", (run_id,))
        return lease_id

    def finish(self, db, run_id, state, reason=None):
        db.execute("UPDATE shared_runs SET state=?,reason=? WHERE id=?", (state, reason, run_id))
        if state in {"missed", "failed", "conflict"}:
            self.notify(db, run_id)

    def notify(self, db, run_id):
        for uid in self.limits["notify_uids"]:
            db.execute("""INSERT INTO discord_outbox(owner_uid,category,object_id,event)
                SELECT p.owner_uid,'service',?,'shared_failed' FROM notification_preferences p
                JOIN discord_links d ON d.owner_uid=p.owner_uid WHERE p.service_events=1 AND p.owner_uid=?
                AND NOT EXISTS (SELECT 1 FROM discord_outbox WHERE owner_uid=p.owner_uid
                    AND object_id=? AND event='shared_failed')""", (run_id, uid, run_id))

    def plan(self, db, rule, now, *, strict=False):
        today = now.astimezone(KST).date()
        horizon = now + self.horizon
        existing = {r[0] for r in db.execute("SELECT opens FROM shared_runs WHERE schedule_id=? AND opens>=?",
                                            (rule["id"], timestamp(now - DAY * 2)))}
        for opens, closes, reserve in occurrences(rule, today - DAY, horizon.astimezone(KST).date(), self.shutdown):
            if opens > horizon or timestamp(opens) in existing or closes <= now:
                continue
            if reserve and reserve > horizon:
                continue
            run_id = db.execute("""INSERT INTO shared_runs(schedule_id,opens,closes,reserve_at,state)
                VALUES (?,?,?,?,'waiting')""", (rule["id"], timestamp(opens), timestamp(closes),
                                                 timestamp(reserve) if reserve else None)).lastrowid
            if reserve is None:
                continue
            earliest, _, intervals, _ = reservation_constraints(db, None, self.store.policy, now)
            reason = None
            if reserve < earliest or any(reserve < end and start < closes + self.shutdown for start, end in intervals):
                reason = "다른 예약 또는 준비·반환 시간과 겹칩니다."
            else:
                reason = self.budget(db, reserve, rule["minutes"], now)
            if reason:
                if strict:
                    raise ReservationRefused(f"{reserve:%Y-%m-%d %H:%M} KST · {reason}")
                self.finish(db, run_id, "conflict", reason)
            else:
                self.enqueue(db, rule, run_id, reserve, rule["minutes"], now)

    def cancel(self, db, run_id, now, reason, state="cancelled"):
        db.execute("""UPDATE leases SET status='cancelled',ended_at=?,reason=?
            WHERE shared_run_id=? AND status='queued'""", (timestamp(now), reason, run_id))
        self.finish(db, run_id, state, reason)

    def change(self, principal, data, now=None):
        if role(principal, self.store.policy) != "admin":
            raise PermissionError
        now = now or utcnow()
        action = data.get("action")
        if not self.limits["enabled"] and action != "pause":
            raise ReservationRefused("공용 작업 기능이 비활성화되어 있습니다.")
        with self.store.transaction() as db:
            if action in {"create", "preview"}:
                rule = self.normalize(db, {k: v for k, v in data.items() if k != "action"}, now)
                self.check_duplicate(db, rule)
                if action == "preview":
                    db.execute("SAVEPOINT preview")
                keys = tuple(rule)
                # normalize() supplies a closed set of field names.
                sid = db.execute(f"""INSERT INTO shared_schedules({','.join(keys)},created_by,created_at)
                    VALUES ({','.join('?' for _ in keys)},?,?)""",
                                 (*rule.values(), principal.uid, timestamp(now))).lastrowid
                rule["id"] = sid
                upcoming = self.upcoming(rule, now)
                self.plan(db, rule, now, strict=True)
            else:
                expected = {"action", "id", "end_day"} if action == "extend" else {"action", "id"}
                if set(data) != expected or not isinstance(data["id"], str) or not re.fullmatch(r"[1-9]\d{0,15}", data["id"]):
                    raise ReservationRefused("일정 번호를 확인하세요.")
                sid = int(data["id"])
                if action == "skip":
                    run = db.execute("SELECT * FROM shared_runs WHERE id=? AND state IN ('waiting','booked')", (sid,)).fetchone()
                    if not run or self.started(db, sid):
                        raise ReservationRefused("대기 중인 회차만 건너뛸 수 있습니다.")
                    self.cancel(db, sid, now, "운영진이 건너뜀", "skipped")
                    action, sid = f"skip #{sid}", run["schedule_id"]
                else:
                    self.modify(db, sid, action, data, now)
            if action in {"create", "preview", "resume"}:
                count = db.execute("SELECT count(*) FROM shared_schedules WHERE enabled=1 AND end_day>=?",
                                   (now.astimezone(KST).date().isoformat(),)).fetchone()[0]
                if count > self.limits["max_active_schedules"]:
                    raise ReservationRefused("활성 공용 일정 수를 초과했습니다.")
            if action == "preview":
                db.execute("ROLLBACK TO preview")
                return {"preview": upcoming}
            db.execute("INSERT INTO shared_audit(schedule_id,action,actor_uid,recorded_at) VALUES (?,?,?,?)",
                       (sid, action, principal.uid, timestamp(now)))
            return {"id": sid}

    @staticmethod
    def check_duplicate(db, rule):
        if db.execute("""SELECT 1 FROM shared_schedules WHERE enabled=1 AND service_id=?
                AND cron=? AND start_day<=? AND end_day>=? AND id IS NOT ?""",
                      (rule["service_id"], rule["cron"], rule["end_day"], rule["start_day"], rule.get("id"))).fetchone():
            raise ReservationRefused("같은 서비스와 반복 규칙의 일정이 이미 있습니다.")

    def modify(self, db, sid, action, data, now):
        rule = db.execute("SELECT * FROM shared_schedules WHERE id=?", (sid,)).fetchone()
        if not rule:
            raise ReservationRefused("일정을 찾을 수 없습니다.")
        if action == "pause" and rule["enabled"]:
            db.execute("UPDATE shared_schedules SET enabled=0 WHERE id=?", (sid,))
            for run in db.execute("SELECT id FROM shared_runs WHERE schedule_id=? AND state IN ('waiting','booked')", (sid,)).fetchall():
                if not self.started(db, run["id"]):
                    self.cancel(db, run["id"], now, "일시 중지", "paused")
        elif action == "resume" and not rule["enabled"] and self.valid(db, dict(rule, enabled=1)):
            self.check_duplicate(db, dict(rule))
            db.execute("UPDATE shared_schedules SET enabled=1 WHERE id=?", (sid,))
            # Preserve historical attempts and reuse the same occurrence on resume.
            for run in db.execute("""SELECT * FROM shared_runs WHERE schedule_id=? AND state='paused'
                AND manual=0 AND closes>?""", (sid, timestamp(now))).fetchall():
                if not run["reserve_at"]:
                    db.execute("UPDATE shared_runs SET state='waiting',reason=NULL WHERE id=?", (run["id"],))
                elif run["reserve_at"] > timestamp(now):
                    self.rebook(db, rule, run, now)
            self.plan(db, rule, now, strict=True)
        elif action == "extend" and self.valid(db, rule):
            end = date.fromisoformat(data["end_day"])
            today = now.astimezone(KST).date()
            if not today <= date.fromisoformat(rule["end_day"]) < end <= today + 730 * DAY:
                raise ReservationRefused("활성 일정의 종료일을 오늘부터 2년 이내로 연장하세요.")
            self.check_duplicate(db, dict(rule, end_day=end.isoformat()))
            db.execute("UPDATE shared_schedules SET end_day=? WHERE id=?", (end.isoformat(), sid))
            self.plan(db, dict(rule, end_day=end.isoformat()), now, strict=True)
        elif action == "run" and self.valid(db, rule):
            if not rule["start_day"] <= now.astimezone(KST).date().isoformat() <= rule["end_day"]:
                raise ReservationRefused("실행 기간 안에서만 요청할 수 있습니다.")
            if db.execute("""SELECT 1 FROM shared_runs WHERE schedule_id=? AND state IN ('waiting','booked')
                AND (manual=1 OR opens<=?)""", (sid, timestamp(now))).fetchone():
                raise ReservationRefused("진행 중인 회차가 있습니다.")
            # Leave one polling interval for admission without shortening the requested block.
            poll = timedelta(seconds=self.store.policy["gpu_jobs"]["poll_seconds"])
            db.execute("""INSERT INTO shared_runs(schedule_id,opens,closes,state,manual)
                VALUES (?,?,?,'waiting',1)""", (sid, timestamp(now), timestamp(now + rule["minutes"] * MINUTE + poll)))
        else:
            raise ReservationRefused("일정 상태와 승인된 서비스 버전을 확인하세요.")

    def rebook(self, db, rule, run, now):
        start = instant(run["reserve_at"])
        earliest, _, intervals, _ = reservation_constraints(db, None, self.store.policy, now)
        if (start < earliest or any(start < b and a < instant(run["closes"]) + self.shutdown for a, b in intervals)
                or self.budget(db, start, rule["minutes"], now)):
            raise ReservationRefused("재개할 일정이 예약 또는 공용 예산과 충돌합니다.")
        self.enqueue(db, rule, run["id"], start, rule["minutes"], now)

    @staticmethod
    def started(db, run_id):
        return db.execute("""SELECT 1 FROM leases WHERE shared_run_id=? AND status NOT IN
            ('queued','cancelled','completed','failed')""", (run_id,)).fetchone() is not None

    def reconcile(self, db, now):
        """Reconcile persisted attempts before admitting work, including after restart."""
        if self.next_plan is None or now >= self.next_plan:
            for rule in db.execute("SELECT * FROM shared_schedules WHERE enabled=1 AND end_day>=? ORDER BY id",
                                   ((now.astimezone(KST).date() - DAY).isoformat(),)).fetchall():
                if self.valid(db, rule):
                    self.plan(db, rule, now)
            self.next_plan = now + MINUTE
        pending = db.execute("""SELECT r.*,s.service_id,s.revision_id,s.enabled,s.minutes,s.minimum,s.retries,s.mode,
                l.id lease_id,l.status,l.reason lease_reason,l.ended_at,l.shared_claimed_at
            FROM shared_runs r JOIN shared_schedules s ON s.id=r.schedule_id
            LEFT JOIN leases l ON l.id=(SELECT max(id) FROM leases WHERE shared_run_id=r.id)
            WHERE r.state IN ('waiting','booked')""").fetchall()
        valid = {}
        for run in pending:
            rid, sid, status = run["id"], run["schedule_id"], run["status"]
            if run["mode"] == "deadline" and not run["late"] and run["shared_claimed_at"]:
                stopped = instant(run["ended_at"]) if run["ended_at"] else now
                if stopped > instant(run["closes"]) + self.shutdown:
                    db.execute("UPDATE shared_runs SET late=1 WHERE id=?", (rid,))
                    self.notify(db, rid)
            if status and status not in {"queued", "completed", "failed", "cancelled"}:
                continue
            if run["state"] == "booked" and status in {"completed", "cancelled"}:
                self.finish(db, rid, status, run["lease_reason"])
                continue
            if sid not in valid:
                valid[sid] = self.valid(db, run)
            if not valid[sid]:
                self.cancel(db, rid, now, "일정 비활성화 또는 승인 버전 변경", "cancelled")
                continue
            latest = instant(run["closes"]) - run["minimum"] * MINUTE - self.startup
            if run["state"] == "booked" and status == "failed":
                attempts = db.execute("SELECT count(*) FROM leases WHERE shared_run_id=? AND status='failed'", (rid,)).fetchone()[0]
                retry = max(now, instant(run["ended_at"]) + MINUTE) if run["ended_at"] else None
                if (not retry or attempts > min(run["retries"], self.limits["max_retries"])
                        or retry > latest or not run["shared_claimed_at"]
                        or run["lease_reason"] in {"admin_takedown", "approval_changed"}):
                    self.finish(db, rid, "failed", run["lease_reason"])
                else:
                    db.execute("UPDATE shared_runs SET state='waiting',reason='재시도 대기',retry_at=? WHERE id=?",
                               (timestamp(retry), rid))
            elif now > latest:
                self.cancel(db, rid, now, run["reason"] or "시간 내 최소 실행 구간을 확보하지 못함", "missed")

    def candidate(self, db, now):
        """Called only after no ordinary request fits. No speculative FIFO entries."""
        rows = db.execute("""SELECT r.*,s.service_id,s.revision_id,s.minutes,s.minimum,s.enabled,s.mode,s.after_id,
                l.id lease_id FROM shared_runs r JOIN shared_schedules s ON s.id=r.schedule_id
            LEFT JOIN leases l ON l.shared_run_id=r.id AND l.status='queued'
            WHERE r.opens<=? AND (r.retry_at IS NULL OR r.retry_at<=?)
              AND (r.state='waiting' OR (r.state='booked' AND s.mode='deadline' AND l.scheduled_at>?))
            ORDER BY r.closes,r.id""", (timestamp(now),) * 3).fetchall()
        for run in rows:
            rid = run["id"]
            if not self.valid(db, run):
                continue
            if run["after_id"]:
                day = datetime.combine(instant(run["opens"]).astimezone(KST).date(), time.min, KST)
                done = db.execute("""SELECT 1 FROM shared_runs WHERE schedule_id=? AND manual=0
                    AND opens>=? AND opens<? AND state='completed'""",
                                  (run["after_id"], timestamp(day), timestamp(day + DAY))).fetchone()
                if not done:
                    db.execute("UPDATE shared_runs SET reason='선행 회차 완료 대기' WHERE id=?", (rid,))
                    continue
            next_start = db.execute("""SELECT min(scheduled_at) FROM leases WHERE status='queued'
                AND id IS NOT ?""", (run["lease_id"],)).fetchone()[0]
            stop = instant(run["closes"])
            if next_start:
                stop = min(stop, instant(next_start) - self.shutdown)
            used = sum((instant(r["ended_at"]) - instant(r["shared_claimed_at"])).total_seconds()
                       for r in db.execute("""SELECT ended_at, shared_claimed_at FROM leases
                           WHERE shared_run_id=? AND shared_claimed_at IS NOT NULL AND ended_at IS NOT NULL""", (rid,)))
            remaining = run["minutes"] - math.ceil(used / 60)
            minutes = min(remaining, (stop - now) // MINUTE)
            if remaining * MINUTE < self.startup + run["minimum"] * MINUTE:
                self.finish(db, rid, "failed", "회차 사용 시간 소진")
                continue
            if minutes * MINUTE < self.startup + run["minimum"] * MINUTE:
                continue
            # Only move the protected booking earlier when the full block fits.
            if run["lease_id"] and minutes < remaining:
                continue
            reason = self.budget(db, now, minutes, now, run["lease_id"])
            if reason:
                db.execute("UPDATE shared_runs SET reason=? WHERE id=?", (reason, rid))
                continue
            if run["lease_id"]:
                lease_id = run["lease_id"]
                db.execute("UPDATE leases SET scheduled_at=? WHERE id=?", (timestamp(now), lease_id))
            else:
                lease_id = self.enqueue(db, run, rid, now, minutes, now)
            return db.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()
        return None

    def defer(self, db, lease, now):
        """A temporary shortage must not turn an opportunistic start into a hard hold."""
        run = db.execute("SELECT * FROM shared_runs WHERE id=?", (lease["shared_run_id"],)).fetchone()
        db.execute("UPDATE leases SET shared_claimed_at=NULL WHERE id=?", (lease["id"],))
        previous = db.execute("SELECT 1 FROM leases WHERE shared_run_id=? AND status='failed'", (run["id"],)).fetchone()
        if run["reserve_at"] and not previous and run["reserve_at"] >= lease["scheduled_at"]:
            db.execute("UPDATE leases SET scheduled_at=? WHERE id=?", (run["reserve_at"], lease["id"]))
        else:
            db.execute("UPDATE leases SET status='cancelled',ended_at=? WHERE id=?", (timestamp(now), lease["id"]))
            db.execute("UPDATE shared_runs SET state='waiting', retry_at=? WHERE id=?",
                       (timestamp(now + MINUTE), run["id"]))

    def authorized(self, db, lease, now):
        """Check the exact bound service and revision, not just an owner string."""
        rule = db.execute("""SELECT s.*,r.opens,r.closes FROM shared_schedules s JOIN shared_runs r ON s.id=r.schedule_id
            JOIN leases l ON l.shared_run_id=r.id WHERE l.id=? AND r.state='booked'
            AND s.service_id=l.service_id AND l.owner_uid=? AND l.visibility='members'
            AND l.status IN ('queued','starting')""", (lease["id"], ORGANIZATION)).fetchone()
        return (rule and self.valid(db, rule) and rule["revision_id"] == lease.get("revision_id")
                and instant(rule["opens"]) <= now < instant(rule["closes"])
                and (rule["revision_id"] is not None or rule["service_id"] == "builtin:" + lease.get("builtin", "")))

    def check_start(self, db, row, now):
        run = db.execute("""SELECT s.minimum,s.marker,s.service_id,r.id FROM shared_runs r
            JOIN shared_schedules s ON s.id=r.schedule_id WHERE r.id=?""", (row["shared_run_id"],)).fetchone()
        if now + self.startup + run["minimum"] * MINUTE > reservation_end(row):
            self.cancel(db, run["id"], now, "최소 실행 시간 부족", "missed")
            return False
        reason = self.budget(db, instant(row["scheduled_at"]), row["requested_minutes"], now, row["id"])
        if reason:
            self.cancel(db, run["id"], now, reason, "missed")
            return False
        if run["marker"]:
            try:
                pending = self.runtime.storage.pending(run["service_id"])
            except (AttributeError, OSError, RuntimeRefused):
                self.cancel(db, run["id"], now, "전용 저장소 확인 실패", "failed")
                return False
            if not pending:
                self.cancel(db, run["id"], now, "처리 대상 없음", "skipped")
                return False
        return True

    def upcoming(self, rule, now):
        result = []
        for start, stop, reserve in occurrences(rule, now.astimezone(KST).date() - DAY,
                                                date.fromisoformat(rule["end_day"]), self.shutdown):
            if stop > now:
                result.append({"start": start.strftime("%Y-%m-%d %H:%M"), "end": stop.strftime("%m-%d %H:%M"),
                               "reserve": reserve.strftime("%m-%d %H:%M") if reserve else None})
                if len(result) == 5:
                    break
        if not result:
            raise ReservationRefused("남아 있는 실행 회차가 없습니다.")
        return result

    def snapshot(self, principal, now=None):
        if role(principal, self.store.policy) != "admin":
            raise PermissionError
        now = now or utcnow()
        today = now.astimezone(KST).date().isoformat()
        targets = [{"id": "builtin:" + key, "name": name} for key, name in self.builtins.items()]
        with closing(self.store.connect()) as db:
            db.execute("BEGIN")
            for service, in db.execute("SELECT id FROM services WHERE status='approved' AND deleted_at IS NULL ORDER BY id"):
                try:
                    revision, name = self.target(db, service)
                except ValueError:
                    continue
                targets.append({"id": service, "name": name, "revision": revision})
            rules = []
            for rule in db.execute("""SELECT * FROM shared_schedules ORDER BY end_day>=? DESC,enabled DESC,id DESC LIMIT 100""", (today,)):
                upcoming = db.execute("""SELECT id, opens, closes, state, reserve_at FROM shared_runs
                    WHERE schedule_id=? AND state IN ('waiting','booked') AND NOT EXISTS
                    (SELECT 1 FROM leases WHERE shared_run_id=shared_runs.id AND status NOT IN ('cancelled','failed','completed','queued'))
                    ORDER BY opens LIMIT 3""", (rule["id"],)).fetchall()
                rules.append(dict(rule, available=self.valid(db, dict(rule, enabled=1)), upcoming=[dict(x) for x in upcoming]))
            midnight = datetime.combine(now.astimezone(KST).date(), time.min, KST)
            monday = midnight - midnight.weekday() * DAY
            daily = weekly = 0
            for start, end in db.execute("""SELECT shared_claimed_at,coalesce(ended_at,?) FROM leases
                    WHERE shared_claimed_at IS NOT NULL AND (ended_at IS NULL OR ended_at>?)""",
                                         (timestamp(now), timestamp(monday))):
                weekly += max(0, (instant(end) - max(instant(start), monday)).total_seconds())
                daily += max(0, (instant(end) - max(instant(start), midnight)).total_seconds())
            history = [dict(row) for row in db.execute("""SELECT r.id, s.name, r.opens, r.state, r.reason, r.late,
                    l.id lease_id,l.status,l.shared_claimed_at,l.ended_at,l.reason lease_reason,
                    (SELECT count(*) FROM leases WHERE shared_run_id=r.id AND shared_claimed_at IS NOT NULL) attempts,
                    (SELECT sum((julianday(coalesce(ended_at,?))-julianday(shared_claimed_at))*86400)
                        FROM leases WHERE shared_run_id=r.id) seconds
                FROM shared_runs r JOIN shared_schedules s ON r.schedule_id=s.id
                LEFT JOIN leases l ON l.id=(SELECT max(id) FROM leases WHERE shared_run_id=r.id)
                WHERE r.opens<=? OR r.state='conflict' ORDER BY r.opens DESC LIMIT 50""", (timestamp(now), timestamp(now)))]
        return {"targets": targets, "daily": math.ceil(daily / 60), "weekly": math.ceil(weekly / 60), "rules": rules, "history": history, "today": today,
                "limits": {k: v for k, v in self.limits.items() if k != "notify_uids"},
                "reservations": self.store.policy["leases"]["reservations"]}
