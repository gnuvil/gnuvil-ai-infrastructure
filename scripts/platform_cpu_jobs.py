"""Durable CPU job reservations, scheduler and guarded recovery."""

from contextlib import closing
from datetime import date, datetime, timedelta
import json
import re

from platform_state import role, timestamp, utcnow, validate_spec

REQUEST_KEY = re.compile(r"[A-Za-z0-9_-]{16,64}\Z")
CONTAINER_ID = re.compile(r"[a-f0-9]{64}\Z")


class RecoveryUnavailable(Exception):
    """The observed state does not permit recovery."""


class RetryUnavailable(Exception):
    """The blocked request cannot safely be retried as-is."""


class CpuJobs:
    def __init__(self, store):
        self.store = store

    def submit(self, principal, service_id, request_key):
        actor_role = role(principal, self.store.policy)
        if not isinstance(request_key, str) or not REQUEST_KEY.fullmatch(request_key):
            raise ValueError("올바른 요청 식별자가 필요합니다.")
        with self.store.transaction() as db:
            previous = db.execute("SELECT id, service_id FROM cpu_runs WHERE owner_uid=? AND request_key=?",
                                  (principal.uid, request_key)).fetchone()
            if previous:
                if previous["service_id"] != service_id:
                    raise ValueError("이미 다른 작업에 사용된 요청 식별자입니다.")
                return previous["id"]
            service = db.execute("SELECT * FROM services WHERE id=?", (service_id,)).fetchone()
            if not service or (service["owner_uid"] != principal.uid and actor_role != "admin"):
                raise PermissionError("서비스를 사용할 권한이 없습니다.")
            if service["deleted_at"] is not None or service["status"] != "approved":
                raise ValueError("승인된 서비스가 아닙니다.")
            spec = validate_spec(json.loads(service["spec"]), self.store.policy)
            if spec["gpu"] or spec["mode"] != "job":
                raise ValueError("CPU 일회성 작업만 요청할 수 있습니다.")
            limits = self.store.policy["cpu_jobs"]
            if spec["memory_mib"] > limits["max_total_memory_mib"]:
                raise ValueError("작업의 메모리 요구량이 CPU 작업 한도를 넘습니다.")
            queued = db.execute("SELECT count(*) FROM cpu_runs WHERE owner_uid=? AND status IN ('queued','blocked')", (principal.uid,)).fetchone()[0]
            if queued >= limits["max_queued_per_member"]:
                raise ValueError("대기 작업 수 제한에 도달했습니다.")
            revisions = db.execute("SELECT id, spec, cpu_verified_by, cpu_verified_at, cpu_verified_note FROM service_revisions WHERE service_id=? AND status='approved' ORDER BY id DESC", (service_id,)).fetchall()
            revision = next((row for row in revisions if json.loads(row["spec"]) == spec), None)
            if not revision:
                raise ValueError("현재 승인된 버전을 확인할 수 없습니다.")
            if not all(revision[field] for field in ("cpu_verified_by", "cpu_verified_at", "cpu_verified_note")):
                raise ValueError("운영진의 CPU 호환성 검증이 필요합니다.")
            cursor = db.execute("""INSERT INTO cpu_runs(owner_uid, request_key, service_id, revision_id, spec,
                                   memory_mib, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)""",
                                (principal.uid, request_key, service_id, revision["id"],
                                 json.dumps(spec, ensure_ascii=False, sort_keys=True), spec["memory_mib"], timestamp(utcnow())))
            return cursor.lastrowid

    def history(self, principal):
        actor_role = role(principal, self.store.policy)
        with closing(self.store.connect()) as db:
            query = """SELECT id, owner_uid, service_id, status, created_at, started_at, ended_at, exit_code, reason,
                       (SELECT actor_uid FROM cpu_recovery_events WHERE run_id=cpu_runs.id) AS recovered_by,
                       (SELECT recorded_at FROM cpu_recovery_events WHERE run_id=cpu_runs.id) AS recovered_at,
                       (SELECT count(*) FROM cpu_retry_events WHERE run_id=cpu_runs.id) AS retry_count,
                       (SELECT requested_at FROM cpu_retry_events WHERE run_id=cpu_runs.id ORDER BY id DESC LIMIT 1) AS last_retry_at,
                       (SELECT actor_uid FROM cpu_retry_events WHERE run_id=cpu_runs.id ORDER BY id DESC LIMIT 1) AS last_retry_by FROM cpu_runs"""
            if actor_role == "admin":
                rows = db.execute(query + " ORDER BY id DESC LIMIT 100").fetchall()
            else:
                rows = db.execute(query + " WHERE owner_uid=? ORDER BY id DESC LIMIT 100", (principal.uid,)).fetchall()
        result = [dict(row) for row in rows]
        if actor_role != "admin":
            for item in result:
                item.pop("recovered_by", None)
                item.pop("last_retry_by", None)
        return result

    def search_history(self, principal, filters):
        """Paginate persisted history without exposing other members' runs."""
        actor_role = role(principal, self.store.policy)
        if not isinstance(filters, dict) or set(filters) != {"service", "status", "from", "to", "page"}:
            raise ValueError("검색 조건을 확인하세요.")
        service, status, start, end, page = (filters[key] for key in ("service", "status", "from", "to", "page"))
        statuses = {"", "queued", "starting", "running", "completed", "failed", "cancelled", "blocked", "recovery_required"}
        if (not isinstance(service, str) or len(service) > 64 or any(ord(c) < 32 or ord(c) == 127 for c in service)
                or not isinstance(status, str) or status not in statuses or type(page) is not int or not 1 <= page <= 10000):
            raise ValueError("검색 조건을 확인하세요.")
        for value in (start, end):
            if not isinstance(value, str) or (value and (len(value) != 10 or date.fromisoformat(value).isoformat() != value)):
                raise ValueError("검색 날짜를 확인하세요.")
        if start and end and start > end:
            raise ValueError("검색 날짜를 확인하세요.")
        clauses, params = [], []
        if actor_role != "admin": clauses.append("owner_uid=?"); params.append(principal.uid)
        if service: clauses.append("instr(service_id,?) > 0"); params.append(service)
        if status: clauses.append("status=?"); params.append(status)
        if start: clauses.append("substr(created_at,1,10)>=?"); params.append(start)
        if end: clauses.append("substr(created_at,1,10)<=?"); params.append(end)
        query = """SELECT id, owner_uid, service_id, status, created_at, started_at, ended_at, exit_code, reason,
                   (SELECT actor_uid FROM cpu_recovery_events WHERE run_id=cpu_runs.id) AS recovered_by,
                   (SELECT recorded_at FROM cpu_recovery_events WHERE run_id=cpu_runs.id) AS recovered_at,
                   (SELECT count(*) FROM cpu_retry_events WHERE run_id=cpu_runs.id) AS retry_count,
                   (SELECT requested_at FROM cpu_retry_events WHERE run_id=cpu_runs.id ORDER BY id DESC LIMIT 1) AS last_retry_at,
                   (SELECT actor_uid FROM cpu_retry_events WHERE run_id=cpu_runs.id ORDER BY id DESC LIMIT 1) AS last_retry_by,
                   (SELECT requested_at FROM cpu_run_cleanup WHERE run_id=cpu_runs.id) AS cleanup_requested_at,
                   (SELECT finished_at FROM cpu_run_cleanup WHERE run_id=cpu_runs.id) AS cleaned_at,
                   (container_id IS NOT NULL AND status IN ('completed','failed') AND exit_code IS NOT NULL AND ended_at IS NOT NULL)
                       AS cleanup_allowed FROM cpu_runs"""
        if clauses: query += " WHERE " + " AND ".join(clauses)
        with closing(self.store.connect()) as db:
            rows = db.execute(query + " ORDER BY id DESC LIMIT 21 OFFSET ?", (*params, (page - 1) * 20)).fetchall()
        items = [dict(row) for row in rows[:20]]
        if actor_role != "admin":
            for item in items:
                item.pop("recovered_by", None)
                item.pop("last_retry_by", None)
        return {"items": items, "page": page, "has_next": len(rows) > 20}

    def owned_run(self, principal, run_id):
        actor_role = role(principal, self.store.policy)
        if type(run_id) is not int or run_id < 1:
            raise ValueError("작업 번호를 확인하세요.")
        with closing(self.store.connect()) as db:
            row = db.execute("SELECT * FROM cpu_runs WHERE id=?", (run_id,)).fetchone()
        if not row or (row["owner_uid"] != principal.uid and actor_role != "admin"):
            raise PermissionError("작업을 볼 권한이 없습니다.")
        return dict(row)

    def cleanup(self, principal, run_id, runtime):
        from platform_cpu_runtime import RuntimeRefused

        if role(principal, self.store.policy) != "admin":
            raise PermissionError("운영진 권한이 필요합니다.")
        if type(run_id) is not int or run_id < 1:
            raise ValueError("작업 번호를 확인하세요.")
        if runtime is None:
            raise RecoveryUnavailable("CPU 작업 실행기를 확인할 수 없습니다.")
        try:
            with runtime.exclusive():
                with closing(self.store.connect()) as db:
                    run = db.execute("""SELECT r.*, c.requested_at AS cleanup_requested_at, c.finished_at AS cleaned_at
                        FROM cpu_runs r LEFT JOIN cpu_run_cleanup c ON c.run_id=r.id WHERE r.id=?""", (run_id,)).fetchone()
                if not run or run["status"] not in {"completed", "failed"} or not run["ended_at"] or type(run["exit_code"]) is not int:
                    raise RecoveryUnavailable("종료가 확인된 CPU 작업만 정리할 수 있습니다.")
                if run["cleaned_at"]:
                    return
                if not run["cleanup_requested_at"]:
                    if not runtime.cleanup_present(run):
                        raise RecoveryUnavailable("정리할 컨테이너를 확인할 수 없습니다.")
                    with self.store.transaction() as db:
                        db.execute("INSERT INTO cpu_run_cleanup(run_id,actor_uid,requested_at) VALUES (?,?,?)",
                                   (run_id, principal.uid, timestamp(utcnow())))
                runtime.remove_exited(run)
                with self.store.transaction() as db:
                    db.execute("UPDATE cpu_run_cleanup SET finished_at=? WHERE run_id=?", (timestamp(utcnow()), run_id))
        except BlockingIOError as exc:
            raise RecoveryUnavailable("다른 CPU 작업이 처리 중입니다. 잠시 후 다시 시도하세요.") from exc
        except (RuntimeRefused, ValueError, KeyError, TypeError) as exc:
            raise RecoveryUnavailable("종료된 컨테이너를 확인하거나 정리할 수 없습니다.") from exc

    def cancel(self, principal, run_id):
        actor_role = role(principal, self.store.policy)
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM cpu_runs WHERE id=?", (run_id,)).fetchone()
            if not row or (row["owner_uid"] != principal.uid and actor_role != "admin"):
                raise PermissionError("작업을 관리할 권한이 없습니다.")
            if row["status"] not in {"queued", "blocked"}:
                raise ValueError("실행 전 작업만 취소할 수 있습니다.")
            db.execute("UPDATE cpu_runs SET status='cancelled', ended_at=?, reason='cancelled' WHERE id=?",
                       (timestamp(utcnow()), run_id))

    def retry(self, principal, run_id):
        """Requeue a pre-start block; the worker rechecks identity and host state."""
        actor_role = role(principal, self.store.policy)
        if type(run_id) is not int or run_id < 1:
            raise ValueError("작업 번호를 확인하세요.")
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM cpu_runs WHERE id=?", (run_id,)).fetchone()
            if not row or (row["owner_uid"] != principal.uid and actor_role != "admin"):
                raise PermissionError("작업을 관리할 권한이 없습니다.")
            if row["status"] != "blocked" or row["container_id"] is not None or row["started_at"] is not None or not row["reason"]:
                raise RetryUnavailable("시작 전에 차단된 작업만 재시도할 수 있습니다.")
            service = db.execute("SELECT status, spec, deleted_at FROM services WHERE id=?", (row["service_id"],)).fetchone()
            revision = db.execute("""SELECT status, spec, cpu_verified_by, cpu_verified_at, cpu_verified_note
                                     FROM service_revisions WHERE id=? AND service_id=?""", (row["revision_id"], row["service_id"])).fetchone()
            spec = validate_spec(json.loads(row["spec"]), self.store.policy)
            if (not service or service["deleted_at"] is not None or service["status"] != "approved"
                    or not revision or revision["status"] != "approved"
                    or not all(revision[field] for field in ("cpu_verified_by", "cpu_verified_at", "cpu_verified_note"))
                    or json.loads(service["spec"]) != spec or json.loads(revision["spec"]) != spec
                    or spec["gpu"] or spec["mode"] != "job" or row["memory_mib"] != spec["memory_mib"]
                    or spec["memory_mib"] > self.store.policy["cpu_jobs"]["max_total_memory_mib"]):
                raise RetryUnavailable("현재 승인 설정이 달라졌습니다. 새 작업을 요청하세요.")
            db.execute("INSERT INTO cpu_retry_events(run_id, actor_uid, requested_at, previous_reason) VALUES (?, ?, ?, ?)",
                       (run_id, principal.uid, timestamp(utcnow()), row["reason"]))
            db.execute("UPDATE cpu_runs SET status='queued', reason='retry_requested' WHERE id=? AND status='blocked'", (run_id,))

    def reserve_next(self):
        """Atomically reserve FIFO capacity; never start an obsolete service spec."""
        limits = self.store.policy["cpu_jobs"]
        with self.store.transaction() as db:
            active = db.execute("""SELECT count(*), coalesce(sum(memory_mib), 0) FROM cpu_runs
                                   WHERE status IN ('starting','running','recovery_required')""").fetchone()
            if active[0] >= limits["max_active"] or db.execute(
                    "SELECT 1 FROM cpu_runs WHERE status='recovery_required' LIMIT 1").fetchone():
                return None
            row = db.execute("SELECT * FROM cpu_runs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if not row:
                return None
            service = db.execute("SELECT status, spec, deleted_at FROM services WHERE id=?", (row["service_id"],)).fetchone()
            try:
                spec = validate_spec(json.loads(row["spec"]), self.store.policy)
            except (TypeError, ValueError):
                db.execute("UPDATE cpu_runs SET status='blocked', reason='policy_changed' WHERE id=?", (row["id"],))
                return None
            if (not service or service["deleted_at"] is not None or service["status"] != "approved" or json.loads(service["spec"]) != spec
                    or spec["gpu"] or spec["mode"] != "job" or row["memory_mib"] != spec["memory_mib"]):
                db.execute("UPDATE cpu_runs SET status='blocked', reason='approval_changed' WHERE id=?", (row["id"],))
                return None
            revision = db.execute("SELECT status, cpu_verified_by, cpu_verified_at, cpu_verified_note FROM service_revisions WHERE id=? AND service_id=?", (row["revision_id"], row["service_id"])).fetchone()
            if not revision or revision["status"] != "approved" or not all(revision[field] for field in ("cpu_verified_by", "cpu_verified_at", "cpu_verified_note")):
                db.execute("UPDATE cpu_runs SET status='blocked', reason='cpu_compatibility_unverified' WHERE id=?", (row["id"],))
                return None
            if spec["memory_mib"] > limits["max_total_memory_mib"]:
                db.execute("UPDATE cpu_runs SET status='blocked', reason='memory_policy_changed' WHERE id=?", (row["id"],))
                return None
            if active[1] + spec["memory_mib"] > limits["max_total_memory_mib"]:
                return None
            db.execute("UPDATE cpu_runs SET status='starting' WHERE id=? AND status='queued'", (row["id"],))
            return {"id": row["id"], "owner_uid": row["owner_uid"], "service_id": row["service_id"],
                    "revision_id": row["revision_id"], "spec": spec}

    def block_before_start(self, run_id, reason):
        if reason not in {"identity_unverified", "preflight_failed", "approval_changed"}:
            raise ValueError("invalid block reason")
        with self.store.transaction() as db:
            result = db.execute("UPDATE cpu_runs SET status='blocked', reason=? WHERE id=? AND status='starting'", (reason, run_id))
            return result.rowcount == 1

    def still_current(self, run_id):
        with closing(self.store.connect()) as db:
            row = db.execute("""SELECT r.status AS run_status, r.spec AS run_spec,
                                       s.status AS service_status, s.spec AS service_spec, s.deleted_at
                                FROM cpu_runs r JOIN services s ON s.id=r.service_id WHERE r.id=?""", (run_id,)).fetchone()
        return bool(row and row["run_status"] == "starting" and row["deleted_at"] is None and row["service_status"] == "approved"
                    and json.loads(row["run_spec"]) == json.loads(row["service_spec"]))

    def launch_with_guard(self, run, start, now=None):
        """Hold the DB write fence across the bounded create/start operation."""
        with self.store.transaction() as db:
            row = db.execute("""SELECT r.status AS run_status, r.spec AS run_spec,
                                       s.status AS service_status, s.spec AS service_spec, s.deleted_at,
                                       v.status AS revision_status, v.cpu_verified_by, v.cpu_verified_at, v.cpu_verified_note
                                FROM cpu_runs r JOIN services s ON s.id=r.service_id
                                JOIN service_revisions v ON v.id=r.revision_id AND v.service_id=r.service_id WHERE r.id=?""", (run["id"],)).fetchone()
            if (not row or row["run_status"] != "starting" or row["deleted_at"] is not None or row["service_status"] != "approved"
                    or row["revision_status"] != "approved" or not all(row[field] for field in ("cpu_verified_by", "cpu_verified_at", "cpu_verified_note"))
                    or json.loads(row["run_spec"]) != run["spec"] or json.loads(row["service_spec"]) != run["spec"]):
                if row and row["run_status"] == "starting":
                    db.execute("UPDATE cpu_runs SET status='blocked', reason='approval_changed' WHERE id=?", (run["id"],))
                return False
            try:
                container_id = start(run)
                if not isinstance(container_id, str) or not CONTAINER_ID.fullmatch(container_id):
                    raise ValueError("invalid container ID")
                db.execute("UPDATE cpu_runs SET status='running', container_id=?, started_at=? WHERE id=? AND status='starting'",
                           (container_id, timestamp(now or utcnow()), run["id"]))
            except Exception:
                db.execute("UPDATE cpu_runs SET status='recovery_required', reason='start_uncertain' WHERE id=? AND status='starting'", (run["id"],))
                return False
            return True

    def mark_running(self, run_id, container_id, now=None):
        if not isinstance(container_id, str) or not CONTAINER_ID.fullmatch(container_id):
            raise ValueError("invalid container ID")
        with self.store.transaction() as db:
            result = db.execute("UPDATE cpu_runs SET status='running', container_id=?, started_at=? WHERE id=? AND status='starting'",
                                (container_id, timestamp(now or utcnow()), run_id))
            return result.rowcount == 1

    def mark_exit(self, run_id, container_id, exit_code, now=None):
        if (not isinstance(container_id, str) or not CONTAINER_ID.fullmatch(container_id)
                or type(exit_code) is not int or not 0 <= exit_code <= 255):
            raise ValueError("invalid container exit")
        with self.store.transaction() as db:
            result = db.execute("""UPDATE cpu_runs SET status=?, exit_code=?, ended_at=?, reason=?
                                   WHERE id=? AND status='running' AND container_id=?""",
                                ("completed" if exit_code == 0 else "failed", exit_code, timestamp(now or utcnow()),
                                 "completed" if exit_code == 0 else "nonzero_exit", run_id, container_id))
            return result.rowcount == 1

    def require_recovery(self, run_id, reason):
        if reason not in {"start_uncertain", "status_uncertain", "deadline_exceeded", "controller_restarted"}:
            raise ValueError("invalid recovery reason")
        with self.store.transaction() as db:
            result = db.execute("""UPDATE cpu_runs SET status='recovery_required', reason=?
                                   WHERE id=? AND status IN ('starting','running')""", (reason, run_id))
            changed = result.rowcount == 1
            if changed and reason == "deadline_exceeded":
                db.execute("""INSERT INTO discord_outbox(owner_uid, category, object_id, event)
                    SELECT r.owner_uid, 'cpu', r.id, 'cpu_deadline_exceeded' FROM cpu_runs r
                    JOIN notification_preferences p ON p.owner_uid=r.owner_uid AND p.job_events=1
                    JOIN discord_links d ON d.owner_uid=r.owner_uid
                    WHERE r.id=?""", (run_id,))
            return changed

    def recover_after_restart(self):
        with self.store.transaction() as db:
            db.execute("""UPDATE cpu_runs SET status='recovery_required', reason='controller_restarted'
                          WHERE status IN ('starting','running')""")

    def recover_exited(self, principal, run_id, runtime):
        """Resolve only a known container whose ownership and exit were observed.

        The shared runtime lock fences scheduler launches and observations while
        the exit and its audit record are committed together. No process is
        stopped, restarted, created or deleted by this operation.
        """
        if role(principal, self.store.policy) != "admin":
            raise PermissionError("운영진 권한이 필요합니다.")
        if type(run_id) is not int or run_id < 1:
            raise ValueError("작업 번호를 확인하세요.")
        with runtime.exclusive():
            run = self.owned_run(principal, run_id)
            if run["status"] != "recovery_required":
                raise RecoveryUnavailable("복구 대기 중인 작업이 아닙니다. 최신 작업 이력을 확인하세요.")
            previous_id = run["container_id"]
            container_id = previous_id or runtime.find_lost_container(run)
            if not isinstance(container_id, str) or not CONTAINER_ID.fullmatch(container_id):
                raise RecoveryUnavailable("작업의 컨테이너를 유일하게 확인할 수 없습니다. 운영자가 호스트를 확인해야 합니다.")
            result = runtime.observe({**run, "container_id": container_id})
            if (not isinstance(result, dict) or result.get("id") != container_id
                    or result.get("state") != "exited" or type(result.get("exit_code")) is not int
                    or not 0 <= result["exit_code"] <= 255):
                raise RecoveryUnavailable("컨테이너가 종료된 상태인지 확인할 수 없습니다. 작업은 복구 대기 상태로 유지됩니다.")
            code, recorded = result["exit_code"], timestamp(utcnow())
            with self.store.transaction() as db:
                updated = db.execute("""UPDATE cpu_runs SET status=?, container_id=?, exit_code=?, ended_at=?, reason=?
                    WHERE id=? AND status='recovery_required' AND container_id IS ? AND reason IS ?""",
                    ("completed" if code == 0 else "failed", container_id, code, recorded,
                     "recovered_exit" if code == 0 else "recovered_nonzero_exit",
                     run_id, previous_id, run["reason"]))
                if updated.rowcount != 1:
                    raise ValueError("작업 상태가 변경되었습니다.")
                db.execute("""INSERT INTO cpu_recovery_events
                    (run_id, actor_uid, recorded_at, previous_reason, container_id, exit_code)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (run_id, principal.uid, recorded, run["reason"], container_id, code))
            return code

    def active(self):
        with closing(self.store.connect()) as db:
            return [dict(row) for row in db.execute("SELECT * FROM cpu_runs WHERE status IN ('starting','running','recovery_required') ORDER BY id")]


class CpuScheduler:
    """State transitions against an injected runtime; no runtime is enabled here."""

    def __init__(self, jobs, runtime):
        self.jobs = jobs
        self.runtime = runtime

    def recover_after_restart(self):
        with self.runtime.exclusive():
            self.jobs.recover_after_restart()

    def tick(self, now=None):
        supplied_now = now
        now = now or utcnow()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("scheduler time must be timezone-aware")
        with self.runtime.exclusive():
            for run in self.jobs.active():
                if run["status"] == "starting":
                    self.jobs.require_recovery(run["id"], "start_uncertain")
                elif run["status"] == "running":
                    self._observe(run, now)
            run = self.jobs.reserve_next()
            if not run:
                return
            try:
                authorized = self.runtime.is_current_member(run["owner_uid"]) is True
            except Exception:
                authorized = False
            if not authorized:
                self.jobs.block_before_start(run["id"], "identity_unverified")
                return
            try:
                # Preflight is read-only; it must not create or start a container.
                ready = self.runtime.preflight(run) is True
            except Exception:
                ready = False
            if not ready:
                self.jobs.block_before_start(run["id"], "preflight_failed")
                return
            if not self.jobs.still_current(run["id"]):
                self.jobs.block_before_start(run["id"], "approval_changed")
                return
            try:
                self.jobs.launch_with_guard(run, self.runtime.start, supplied_now)
            except Exception:
                self.jobs.require_recovery(run["id"], "start_uncertain")

    def _observe(self, run, now):
        try:
            result = self.runtime.observe(run)
            if not isinstance(result, dict) or result.get("id") != run["container_id"]:
                raise ValueError("unverified container")
            if result.get("state") == "exited":
                if not self.jobs.mark_exit(run["id"], result["id"], result.get("exit_code"), now):
                    raise ValueError("unverified exit")
            elif result.get("state") == "running":
                started = datetime.fromisoformat(run["started_at"])
                if started.tzinfo is None:
                    raise ValueError("invalid start time")
                if now >= started + timedelta(seconds=self.jobs.store.policy["cpu_jobs"]["max_runtime_seconds"]):
                    self.jobs.require_recovery(run["id"], "deadline_exceeded")
            else:
                raise ValueError("unknown container state")
        except Exception:
            self.jobs.require_recovery(run["id"], "status_uncertain")
