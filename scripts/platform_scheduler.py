"""GPU lease state machine with an injected, safety-checking runtime.

The runtime shares the existing host GPU lock, performs only graceful operations,
and positively identifies the managed workload.
"""

from contextlib import closing, nullcontext
from datetime import datetime, timedelta
import json
import logging
import re
import subprocess

from platform_sandbox import RuntimeRefused, StartDeferred, WorkloadChanged
from platform_shared import SharedSchedules
from platform_update import UpdateRefused
from service_runtime import ControlRefused, TakedownRefused

from platform_state import (GPU_ACTIVE as ACTIVE, IDLE_AUTO_RETURN_REASONS, allocation_minutes,
                            cancel_stale_idle_notices, early_opening, gpu_drain_overdue, idle_waiters_present,
                            next_reservation, pending_reservations, reservation_end, reservation_notice,
                            reservation_padding, timestamp, utcnow, validate_spec)

LOG = logging.getLogger("gnuvil.controller")
# A ready lease keeps its state through check failures shorter than this; the gateway
# re-verifies the workload on every request in the meantime.
TRANSIENT_GRACE = timedelta(seconds=90)
RESTART_INCOMPLETE = "llama.cpp restart incomplete"
WORKLOAD_MISMATCH = "lease workload changed or cannot be verified"
# Reasons that mean a workload can be rechecked against its recorded identity.
SELF_HEALING = frozenset({"runtime check failed", "controller restarted; verify GPU and workload",
                          "workload status could not be verified", RESTART_INCOMPLETE})


class Scheduler:
    def __init__(self, store, runtime, updater=None):
        self.store = store
        self.runtime = runtime
        self.shared = SharedSchedules(store, runtime)
        self.updater = updater
        self.warned_drain_lease_id = None
        self.failing_since = {}
        self.heal_logged = set()

    def recover_after_restart(self):
        """Do not assume a persisted state still matches the GPU or containers."""
        with self.runtime.exclusive(), self.store.transaction() as db:
            db.execute("""UPDATE leases SET status='recovery_required', reason='controller restarted; verify GPU and workload'
                          WHERE status IN ('starting','ready','draining','stopping','blocked')""")

    def _update(self, lease_id, expected, state, reason=None, **fields):
        columns = {"started_at", "expires_at", "ended_at"}
        if set(fields) - columns:
            raise ValueError("unsupported state field")
        assignments = ["status=?", "reason=?"] + [f"{key}=?" for key in fields]
        with self.store.transaction() as db:
            result = db.execute(f"UPDATE leases SET {', '.join(assignments)} WHERE id=? AND status=?",
                                (state, reason, *fields.values(), lease_id, expected))
            changed = result.rowcount == 1
            if changed and state == "completed" and expected in {"ready", "stopping"}:
                ended = datetime.fromisoformat(fields["ended_at"])
                released = db.execute("SELECT expires_at, owner_uid FROM leases WHERE id=?", (lease_id,)).fetchone()
                if released["expires_at"] and ended < datetime.fromisoformat(released["expires_at"]):
                    opening = early_opening(db, self.store.policy, ended)
                    if opening and opening["owner"] != released["owner_uid"]:
                        reservation_notice(db, opening["id"], "reservation_early")
            return changed

    def tick(self, now=None):
        """Expire queued windows and advance one workload under the shared GPU lock."""
        realtime = now is None
        now = now or utcnow()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("scheduler time must be timezone-aware")
        with self.runtime.exclusive():
            with closing(self.store.connect()) as db:
                # A gap is a deadline, even while another service owns the GPU.
                startup, _ = reservation_padding(self.store.policy)
                deadlines = db.execute("""SELECT id, gap_end, minimum_minutes FROM leases
                    WHERE status='queued' AND gap_end IS NOT NULL""").fetchall()
                for job in deadlines:
                    if now + startup + timedelta(minutes=job["minimum_minutes"]) > datetime.fromisoformat(job["gap_end"]):
                        db.execute("""UPDATE leases SET status='cancelled', reason='선택한 빈 구간의 사용 가능 시간이 지났습니다.',
                                      ended_at=? WHERE id=? AND status='queued'""", (timestamp(now), job["id"]))
                operation = db.execute("SELECT * FROM gpu_admin_takedowns WHERE finished_at IS NULL ORDER BY id LIMIT 1").fetchone()
            if operation:
                # Administrator operations run under the same GPU lock as lease transitions.
                if operation["operation"] == "restart":
                    self._restart(operation, now)
                else:
                    self._takedown(operation)
                return
            with closing(self.store.connect()) as db:
                active = db.execute("""SELECT l.*, (SELECT min(e.recorded_at) FROM gpu_lease_events e
                    WHERE e.lease_id=l.id AND e.event='release_requested') AS release_requested_at
                    FROM leases l WHERE l.status IN ('starting','ready','draining','stopping','blocked','recovery_required')""").fetchone()
                shared = db.execute("SELECT 1 FROM shared_schedules LIMIT 1").fetchone()
            if shared:
                try:
                    with self.updater.reservation_admission() if self.updater else nullcontext():
                        with self.store.transaction() as db:
                            self.shared.reconcile(db, now)
                except UpdateRefused:
                    if not active:
                        return
            if active:
                self._active(active, now)
                return_state = {"draining": "이전 작업의 안전한 종료를 기다리는 중입니다.",
                                "stopping": "이전 서비스의 GPU 반환을 확인하는 중입니다.",
                                "recovery_required": "GPU 복구에 운영진의 확인이 필요합니다.",
                                "blocked": "GPU 복구에 운영진의 확인이 필요합니다."}
                self._reservation_tick(now, return_state.get(active["status"], "이전 사용권이 아직 종료되지 않았습니다."))
            else:
                self._start_next(now, realtime=realtime)
            if self.heal_logged:
                with closing(self.store.connect()) as db:
                    recovery_ids = {
                        r["id"] for r in db.execute("SELECT id FROM leases WHERE status='recovery_required'")
                    }
                self.heal_logged.intersection_update(recovery_ids)

    def _reservation_tick(self, now, delay=None):
        reminder = timedelta(minutes=self.store.policy["leases"]["reservations"]["reminder_minutes"])
        with closing(self.store.connect()) as db:
            pending = pending_reservations(db)
        if not pending or datetime.fromisoformat(pending[0]["scheduled_at"]) > now + reminder:
            return
        with self.store.transaction() as db:
            for row in pending_reservations(db):
                start = datetime.fromisoformat(row["scheduled_at"])
                if start > now + reminder:
                    break
                if reservation_end(row) <= now:
                    db.execute("UPDATE leases SET status='failed', reason='예약 종료까지 GPU를 할당하지 못했습니다.', ended_at=? WHERE id=?",
                               (timestamp(now), row["id"]))
                elif start <= now and delay:
                    changed = db.execute("UPDATE leases SET reservation_delay=? WHERE id=? AND reservation_delay IS NULL",
                                         (delay, row["id"])).rowcount
                    if changed:
                        reservation_notice(db, row["id"], "reservation_delayed")
                    else:
                        db.execute("UPDATE leases SET reservation_delay=? WHERE id=? AND reservation_delay<>?",
                                   (delay, row["id"], delay))
                elif start > now:
                    changed = db.execute("UPDATE leases SET reservation_reminded=1 WHERE id=? AND reservation_reminded=0",
                                         (row["id"],)).rowcount
                    if changed:
                        reservation_notice(db, row["id"], "reservation_upcoming")

    def _current(self, db, lease_id):
        builtin = db.execute("""SELECT b.service, l.owner_uid, l.service_id FROM builtin_gpu_leases b
            JOIN leases l ON l.id=b.lease_id WHERE b.lease_id=?""", (lease_id,)).fetchone()
        if builtin:
            if builtin["service"] not in getattr(self.runtime, "builtins", {}):
                return None
            return {"id": lease_id, "owner_uid": builtin["owner_uid"], "service_id": builtin["service_id"], "builtin": builtin["service"]}
        row = db.execute("""SELECT l.*, b.revision_id, b.spec AS bound_spec,
                                   s.status AS service_status, s.deleted_at, s.spec AS service_spec,
                                   r.status AS revision_status, r.spec AS revision_spec,
                                   c.checked_by, c.checked_at, c.cpu_evidence, c.gpu_evidence
                            FROM leases l JOIN gpu_lease_bindings b ON b.lease_id=l.id
                            JOIN services s ON s.id=l.service_id
                            JOIN service_revisions r ON r.id=b.revision_id AND r.service_id=l.service_id
                            LEFT JOIN gpu_compatibility_checks c ON c.revision_id=r.id
                            WHERE l.id=?""", (lease_id,)).fetchone()
        try:
            spec = validate_spec(json.loads(row["bound_spec"]), self.store.policy) if row else None
            valid = (row and row["service_status"] == "approved" and row["deleted_at"] is None
                     and row["revision_status"] == "approved" and spec["gpu"]
                     and all(row[key] for key in ("checked_by", "checked_at", "cpu_evidence", "gpu_evidence"))
                     and spec["id"] == row["service_id"] and row["gpu_group"] == row["service_id"]
                     and json.loads(row["service_spec"]) == spec and json.loads(row["revision_spec"]) == spec)
        except (TypeError, ValueError, KeyError):
            return None
        if not valid:
            return None
        return {"id": row["id"], "owner_uid": row["owner_uid"], "service_id": row["service_id"],
                "revision_id": row["revision_id"], "spec": spec}

    @staticmethod
    def _defer_start(db, row, reason):
        if row["scheduled_at"] and not row["reservation_delay"]:
            reservation_notice(db, row["id"], "reservation_delayed")
        db.execute("UPDATE leases SET status='queued', reservation_delay=? WHERE id=?",
                   (reason, row["id"]))

    def _start_next(self, now, *, realtime):
        # False and unknown both block; missing telemetry cannot prove the GPU is idle.
        try:
            idle = self.runtime.gpu_idle() is True
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, ControlRefused, RuntimeRefused):
            idle = False
        now = utcnow() if realtime else now
        self._reservation_tick(now, None if idle else "GPU가 사용 중이거나 유휴 상태를 확인할 수 없습니다.")
        if not idle:
            return
        startup, shutdown = reservation_padding(self.store.policy)
        with self.store.transaction() as db:
            reservation = db.execute("""SELECT * FROM leases WHERE status='queued'
                AND scheduled_at IS NOT NULL ORDER BY scheduled_at LIMIT 1""").fetchone()
            start = datetime.fromisoformat(reservation["scheduled_at"]) if reservation else None
            if start and start <= now:
                row = reservation
            else:
                # Release the SELECT read lock before preflight opens another connection.
                with closing(db.execute("SELECT * FROM leases WHERE status='queued' AND scheduled_at IS NULL ORDER BY id")) as waiting:
                    # A skipped request cannot meet its minimum anywhere later in
                    # this shrinking gap, so filling the gap preserves its next slot.
                    row = next((item for item in waiting if allocation_minutes(
                        item, now + startup, start, shutdown, self.store.policy) is not None), None)
                if not row and self.shared.limits["enabled"]:
                    row = self.shared.candidate(db, now)
            if not row:
                return
            lease = self._current(db, row["id"])
            shared = row["shared_run_id"] is not None
            if not lease or (shared and not self.shared.authorized(db, lease, now)):
                db.execute("UPDATE leases SET status='failed', reason='approval_changed', ended_at=? WHERE id=? AND status='queued'",
                           (timestamp(utcnow()), row["id"]))
                return
            if shared and not self.shared.check_start(db, row, now):
                return
            # Preserve queue order and reservation deadlines during a temporary shortage.
            delay = getattr(self.runtime, "start_delay", None)
            if "builtin" in lease and delay and (reason := delay(lease["builtin"])):
                if row["reservation_delay"] != reason:
                    self._defer_start(db, row, reason)
                if shared:
                    self.shared.defer(db, row, now)
                return
            updated = db.execute("UPDATE leases SET status='starting', reservation_delay=NULL WHERE id=? AND status='queued'", (row["id"],))
            if updated.rowcount != 1:
                return
            if shared:
                db.execute("UPDATE leases SET shared_claimed_at=? WHERE id=?", (timestamp(now), row["id"]))
        try:
            authorized = shared or self.runtime.is_current_member(lease["owner_uid"]) is True
            ready = authorized and self.runtime.preflight(lease) is True
        except Exception:
            ready = False
        if not ready:
            self._update(lease["id"], "starting", "failed", "identity or preflight unverified", ended_at=timestamp(utcnow()))
            return
        # A committed starting state survives a crash; the write fence prevents
        # approval changes while the bounded runtime launch is in progress.
        with self.store.transaction() as db:
            current = self._current(db, lease["id"])
            state = db.execute("SELECT status FROM leases WHERE id=?", (lease["id"],)).fetchone()
            if not state or state["status"] != "starting":
                return
            current_time = utcnow() if realtime else now
            if current != lease or (shared and not self.shared.authorized(db, lease, current_time)):
                db.execute("UPDATE leases SET status='failed', reason='approval_changed', ended_at=? WHERE id=?",
                           (timestamp(utcnow()), lease["id"]))
                return
            if row["scheduled_at"] and current_time >= reservation_end(row):
                db.execute("UPDATE leases SET status='failed', reason=?, ended_at=? WHERE id=?",
                           ("예약 종료까지 서비스를 준비하지 못했습니다.", timestamp(current_time), row["id"]))
                return
            upcoming = next_reservation(db)
            if (not row["scheduled_at"] and allocation_minutes(
                    row, current_time + startup, upcoming, shutdown, self.store.policy) is None):
                db.execute("UPDATE leases SET status='queued' WHERE id=?", (row["id"],))
                return
            try:
                proof = self.runtime.start(lease)
                if "builtin" in lease:
                    if not proof or not proof.get("targets"):
                        raise ValueError("invalid built-in workload proof")
                    db.execute("UPDATE builtin_gpu_leases SET workload=?, work_status='starting' WHERE lease_id=?",
                               (json.dumps(proof, sort_keys=True), lease["id"]))
                elif getattr(self.runtime, "requires_persisted_proof", False):
                    if (not isinstance(proof, dict) or set(proof) != {"container_id", "started_at", "image_id", "gpu_uuid"}
                            or not isinstance(proof["container_id"], str) or not re.fullmatch(r"[a-f0-9]{64}", proof["container_id"])
                            or not isinstance(proof["image_id"], str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", proof["image_id"])
                            or not isinstance(proof["gpu_uuid"], str) or not re.fullmatch(r"GPU-[a-fA-F0-9-]{36}", proof["gpu_uuid"])
                            or not isinstance(proof["started_at"], str)):
                        raise ValueError("invalid workload identity")
                    started = datetime.fromisoformat(proof["started_at"].replace("Z", "+00:00"))
                    if started.tzinfo is None or started.utcoffset() is None:
                        raise ValueError("invalid workload start time")
                    db.execute("INSERT INTO gpu_lease_workloads(lease_id, container_id, started_at, image_id, gpu_uuid) VALUES (?, ?, ?, ?, ?)",
                               (lease["id"], proof["container_id"], proof["started_at"], proof["image_id"], proof["gpu_uuid"]))
            except StartDeferred as exc:
                # RAM can drop while membership and image checks are running.
                self._defer_start(db, row, str(exc))
                if shared:
                    self.shared.defer(db, row, current_time)
            except Exception:
                db.execute("UPDATE leases SET status='recovery_required', reason='start failed; inspect workload and GPU' WHERE id=?",
                           (lease["id"],))

    def _takedown(self, request):
        """Stop the lease's workload for an administrator, then end the lease once the GPU is idle."""
        lease_id = request["lease_id"]

        def finish(result, message):
            with self.store.transaction() as db:
                db.execute("""UPDATE gpu_admin_takedowns SET finished_at=?, result=?, message=?
                              WHERE id=? AND finished_at IS NULL""", (timestamp(utcnow()), result, message[:300], request["id"]))

        with self.store.transaction() as db:
            db.execute("UPDATE gpu_admin_takedowns SET started_at=coalesce(started_at, ?) WHERE id=?",
                       (timestamp(utcnow()), request["id"]))
            lease = db.execute("SELECT status, service_id FROM leases WHERE id=?", (lease_id,)).fetchone()
        if not lease or lease["status"] not in ACTIVE:
            finish("refused", "이미 끝난 사용권입니다.")
            return
        if not callable(getattr(self.runtime, "takedown", None)):
            finish("failed", "이 실행기는 서비스 내리기를 지원하지 않습니다. 서버 배포 폴더에서 `sudo python3 scripts/gpu-switch.py takedown --lease 번호`를 실행하세요.")
            return
        try:
            self.runtime.takedown(lease["service_id"], lease_id, force=bool(request["force"]))
            # The strongest idle check the runtime has: no GPU-capable container and no GPU process.
            if self.runtime.gpu_idle() is not True:
                raise TakedownRefused("서비스는 내렸지만 GPU를 쓰는 다른 컨테이너나 프로세스가 남아 있습니다. nvidia-smi와 docker ps를 확인하세요.")
        except TakedownRefused as error:
            LOG.warning("GPU lease %d takedown stopped: %s", lease_id, error)
            finish("refused", str(error))
            return
        except Exception as error:
            LOG.warning("GPU lease %d takedown failed: %s: %s", lease_id, type(error).__name__, str(error)[:300])
            finish("failed", f"서비스를 내리지 못했습니다({type(error).__name__}). 서버 배포 폴더에서 `sudo python3 scripts/gpu-switch.py takedown --lease {lease_id} --force`를 실행하세요.")
            return
        ended = timestamp(utcnow())
        with self.store.transaction() as db:
            db.execute(f"""UPDATE leases SET status='failed', reason='admin_takedown', ended_at=?
                WHERE id=? AND status IN ({','.join('?' * len(ACTIVE))})""", (ended, lease_id, *ACTIVE))
            db.execute("""UPDATE builtin_gpu_leases SET work_status='failed', checked_at=?, recovered_by=?, recovered_at=?
                          WHERE lease_id=?""", (ended, request["actor_uid"], ended, lease_id))
            db.execute("UPDATE gpu_lease_workloads SET work_status='failed', checked_at=? WHERE lease_id=?", (ended, lease_id))
            db.execute("""UPDATE gpu_admin_takedowns SET finished_at=?, result='done', message='서비스를 내리고 사용권을 끝냈습니다.'
                          WHERE id=?""", (ended, request["id"]))
        self.heal_logged.discard(lease_id)
        self.failing_since.pop(lease_id, None)
        LOG.warning("GPU lease %d was taken down by an administrator", lease_id)

    def _restart(self, request, now):
        lease_id = request["lease_id"]

        def finish(result, message):
            with self.store.transaction() as db:
                db.execute("""UPDATE gpu_admin_takedowns SET finished_at=?, result=?, message=? WHERE id=?""",
                           (timestamp(utcnow()), result, message, request["id"]))

        def may_start(ready_seconds):
            with closing(self.store.connect()) as db:
                lease = db.execute("SELECT status, expires_at FROM leases WHERE id=?", (lease_id,)).fetchone()
            return bool(lease and lease["status"] == "ready" and lease["expires_at"]
                        and datetime.fromisoformat(lease["expires_at"]) > utcnow() + timedelta(seconds=ready_seconds))

        if request["started_at"]:
            with self.store.transaction() as db:
                db.execute("""UPDATE leases SET status='recovery_required', reason=?
                    WHERE id=? AND (status='ready' OR (status='recovery_required'
                    AND reason='controller restarted; verify GPU and workload'))""",
                    (RESTART_INCOMPLETE, lease_id))
            finish("failed", "재시작 중 Controller가 중단되었습니다. 현재 사용권의 서비스 상태를 확인하세요.")
            return
        with self.store.transaction() as db:
            lease = db.execute("SELECT status, expires_at FROM leases WHERE id=?", (lease_id,)).fetchone()
            db.execute("UPDATE gpu_admin_takedowns SET started_at=? WHERE id=?", (timestamp(now), request["id"]))
        if (not lease or lease["status"] != "ready" or not lease["expires_at"]
                or datetime.fromisoformat(lease["expires_at"]) <= now):
            finish("refused", "사용 중인 사용권이 아니어서 재시작하지 않았습니다.")
            return
        try:
            restarted = self.runtime.restart_llamacpp(lease_id, datetime.fromisoformat(lease["expires_at"]), may_start)
        except TakedownRefused as error:
            finish("refused", str(error))
        except Exception:
            LOG.exception("llama.cpp restart failed for lease %d", lease_id)
            self._update(lease_id, "ready", "recovery_required", RESTART_INCOMPLETE)
            finish("failed", "llama.cpp 재시작을 확인할 수 없습니다. 서비스 상태와 Controller 로그를 확인하세요.")
        else:
            if restarted is False:
                ended = timestamp(utcnow())
                with self.store.transaction() as db:
                    db.execute("""UPDATE leases SET status='completed', reason='lease ended', ended_at=?
                        WHERE id=? AND status IN ('ready','draining')""", (ended, lease_id))
                finish("refused", "서비스는 정상 종료했지만 사용권이 반환 중이거나 종료가 가까워 다시 시작하지 않았습니다.")
                return
            finish("done", "llama.cpp를 재시작했습니다. 사용권 종료 시각은 유지됩니다.")

    def _recent_exit(self, lease_id, now):
        check = getattr(self.runtime, "recent_llamacpp_exit", None)
        return callable(check) and check(lease_id, now) is True

    def _heal(self, row, now):
        """Continue a lease whose failed check said nothing about its workload, once that workload is verified again.

        Still running: back to ready (or draining when expired or returned), or back to
        starting if it never became ready. Exited: closed like a normal stop, but only
        once the GPU is confirmed idle. Anything unverifiable stays for an administrator.
        """
        lease_id = row["id"]
        try:
            reconcile = getattr(self.runtime, "reconcile_restart", None)
            try:
                matches = row["reason"] != WORKLOAD_MISMATCH and self.runtime.lease_workload_matches(row["service_id"], lease_id) is True
            except WorkloadChanged:
                matches = False
            if not matches and (not callable(reconcile) or reconcile(lease_id) is not True):
                return
            result = self.runtime.work_result(row["service_id"], lease_id) if hasattr(self.runtime, "work_result") else "running"
            idle = (result in {"completed", "failed"} and not self._recent_exit(lease_id, now)
                    and self.runtime.gpu_idle() is True)
        except Exception as error:
            if lease_id not in self.heal_logged:
                LOG.warning("GPU lease %d is still unverified: %s: %s", lease_id, type(error).__name__, str(error)[:300])
                self.heal_logged.add(lease_id)
            return
        ended = None
        if result in {"completed", "failed"}:
            if not idle:
                return  # The GPU must be seen free before anyone else can have it.
            target, reason, ended = result, "workload exited", timestamp(now)
        elif result != "running":
            return
        elif not row["expires_at"]:
            target, reason = "starting", None  # Readiness decides again and sets the expiry.
        elif datetime.fromisoformat(row["expires_at"]) <= now or row["release_requested_at"]:
            expired = datetime.fromisoformat(row["expires_at"]) <= now
            prior_return = row["reason"] if row["reason"] in IDLE_AUTO_RETURN_REASONS else "released early"
            target, reason = "draining", "lease expired" if expired else prior_return
        else:
            if row["reason"] == RESTART_INCOMPLETE:
                try:
                    if not callable(reconcile) or reconcile(lease_id) is not True:
                        return
                except (RuntimeError, OSError, ValueError):
                    return
            target, reason = "ready", None
        with self.store.transaction() as db:
            changed = db.execute("""UPDATE leases SET status=?, reason=?, ended_at=coalesce(?, ended_at)
                                    WHERE id=? AND status='recovery_required' AND reason=?""",
                                 (target, reason, ended, lease_id, row["reason"])).rowcount
            if changed and target in {"ready", "starting"}:
                self._quiet_recovery(db, lease_id, now)
        if changed:
            self.heal_logged.discard(lease_id)
            self.failing_since.pop(lease_id, None)
            LOG.warning("GPU lease %d verified again after '%s'; now %s", lease_id, row["reason"], target)

    @staticmethod
    def _quiet_recovery(db, lease_id, now):
        """A hiccup the member never heard about stays silent; one they heard about ends with the update."""
        unsent = db.execute("""SELECT 1 FROM discord_outbox WHERE category='lease' AND object_id=?
                               AND event='recovery_required' AND delivered_at IS NULL""", (lease_id,)).fetchone()
        if unsent:
            db.execute("""UPDATE discord_outbox SET delivered_at=?, last_error='stale'
                          WHERE category='lease' AND object_id=? AND delivered_at IS NULL
                          AND event IN ('recovery_required', 'ready', 'starting')""", (timestamp(now), lease_id))

    def _active(self, row, now):
        state, lease_id = row["status"], row["id"]
        if state == "recovery_required" and (row["reason"] in SELF_HEALING or row["reason"] == WORKLOAD_MISMATCH):
            self._heal(row, now)
            return
        if state in {"blocked", "recovery_required"}:
            return
        try:
            self._advance(row, now)
        except WorkloadChanged as error:
            # A different container or another GPU workload is never waited out.
            LOG.warning("GPU lease %d workload changed while %s: %s", lease_id, state, error)
            self.failing_since.pop(lease_id, None)
            self._update(lease_id, state, "recovery_required", WORKLOAD_MISMATCH)
        except Exception as error:
            LOG.warning("GPU lease %d check failed while %s: %s: %s", lease_id, state, type(error).__name__, str(error)[:300])
            # One slow docker, nvidia-smi or probe call must not strand a lease in any
            # step. Nothing moves to the next member while a check is failing.
            first = self.failing_since.setdefault(lease_id, now)
            if now - first < TRANSIENT_GRACE:
                if state == "ready" and datetime.fromisoformat(row["expires_at"]) <= now:
                    # Expiry needs no runtime call; the drain step re-verifies the workload.
                    with self.store.transaction() as db:
                        db.execute("""UPDATE leases SET status='draining', reason='lease expired'
                                      WHERE id=? AND status='ready' AND expires_at<=?""", (lease_id, timestamp(now)))
                        db.execute("UPDATE gpu_lease_activity SET warning_kind=NULL, return_at=NULL WHERE lease_id=?",
                                   (lease_id,))
                        cancel_stale_idle_notices(db, lease_id, now)
                return
            self.failing_since.pop(lease_id, None)
            self._update(lease_id, state, "recovery_required", "runtime check failed")
        else:
            self.failing_since.pop(lease_id, None)

    def _advance(self, row, now):
        """One verified step for an active lease; `_active` judges any exception."""
        state, lease_id = row["status"], row["id"]
        # CLI administrators may override leases while holding the same GPU
        # lock. Before every later transition, positively verify that the
        # exact lease-bound workload is still the one running. A stale or
        # unverifiable observation must never drain or stop a replacement.
        if state in {"ready", "draining", "stopping"}:
            if self.runtime.lease_workload_matches(row["service_id"], lease_id) is not True:
                self._update(lease_id, state, "recovery_required", WORKLOAD_MISMATCH)
                return
        if state == "starting":
            readiness = self.runtime.readiness(row["service_id"], lease_id)
            if (readiness == "starting" and row["gap_end"]
                    and now + timedelta(minutes=row["minimum_minutes"]) > datetime.fromisoformat(row["gap_end"])):
                if self.runtime.lease_workload_matches(row["service_id"], lease_id) is not True:
                    self._update(lease_id, state, "recovery_required", WORKLOAD_MISMATCH)
                else:
                    self._update(lease_id, state, "draining", "allocation window no longer fits", expires_at=timestamp(now))
                return
            if readiness == "ready":
                if row["gap_start"] and now < datetime.fromisoformat(row["gap_start"]):
                    return
                if self.runtime.lease_workload_matches(row["service_id"], lease_id) is not True:
                    self._update(lease_id, state, "recovery_required", WORKLOAD_MISMATCH)
                else:
                    # Recheck the next booking under the same write lock as the expiry.
                    with self.store.transaction() as db:
                        upcoming = next_reservation(db)
                        _, shutdown = reservation_padding(self.store.policy)
                        if row["scheduled_at"]:
                            expires = min(reservation_end(row), upcoming - shutdown) if upcoming else reservation_end(row)
                            minutes = None
                        else:
                            minutes = allocation_minutes(row, now, upcoming, shutdown, self.store.policy)
                            expires = now + timedelta(minutes=minutes or 0)
                        if row["shared_run_id"]:
                            minimum = db.execute("""SELECT s.minimum FROM shared_runs r JOIN shared_schedules s
                                ON s.id=r.schedule_id WHERE r.id=?""", (row["shared_run_id"],)).fetchone()[0]
                            if expires < now + timedelta(minutes=minimum):
                                expires = now
                        if expires <= now:
                            db.execute("""UPDATE leases SET status='draining', reason='allocation window no longer fits', expires_at=?
                                WHERE id=? AND status='starting'""", (timestamp(expires), lease_id))
                            if row["scheduled_at"]:
                                reservation_notice(db, lease_id, "reservation_failed")
                        else:
                            sample = None
                            if hasattr(self.runtime, "observe_activity"):
                                try:
                                    sample = self.runtime.observe_activity(row["service_id"], lease_id)
                                except Exception:
                                    sample = None
                            changed = db.execute("""UPDATE leases SET status='ready', reason=NULL, started_at=?, expires_at=?, allocated_minutes=?
                                WHERE id=? AND status='starting'""", (timestamp(now), timestamp(expires), minutes, lease_id)).rowcount
                            if changed:
                                is_job = int(bool(sample and sample["kind"] == "job"))
                                working = int(bool(sample and (is_job or sample["busy"])))
                                used = timestamp(now) if working else None
                                counts = json.dumps(sample["work_counts"], sort_keys=True) if sample else "{}"
                                db.execute("""INSERT OR REPLACE INTO gpu_lease_activity(
                                    lease_id, ready_at, first_used_at, last_used_at, is_working, is_job, work_counts, checked_at)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                    (lease_id, timestamp(now), used, used, working, is_job, counts, timestamp(now)))
            elif readiness in {"completed", "failed"}:
                if self.runtime.lease_workload_matches(row["service_id"], lease_id) is not True:
                    self._update(lease_id, state, "recovery_required", WORKLOAD_MISMATCH)
                elif not self._recent_exit(lease_id, now) and self.runtime.gpu_idle() is True:
                    self._update(lease_id, state, readiness, "workload exited", started_at=timestamp(now), ended_at=timestamp(now))
            elif readiness != "starting":
                self._update(lease_id, state, "recovery_required", "readiness uncertain or failed")
        elif state == "ready":
            if hasattr(self.runtime, "work_result"):
                result = self.runtime.work_result(row["service_id"], lease_id)
                if result in {"completed", "failed"}:
                    if not self._recent_exit(lease_id, now) and self.runtime.gpu_idle() is True:
                        self._update(lease_id, state, result, "workload exited", ended_at=timestamp(now))
                    return
                if result != "running":
                    self._update(lease_id, state, "recovery_required", "workload status could not be verified")
                    return
            if datetime.fromisoformat(row["expires_at"]) <= now:
                # A concurrent extension is serialized with this transition;
                # recheck the current expiry under the same write transaction.
                with self.store.transaction() as db:
                    changed = db.execute("UPDATE leases SET status='draining', reason='lease expired' WHERE id=? AND status='ready' AND expires_at<=?",
                                         (lease_id, timestamp(now))).rowcount
                    if changed:
                        db.execute("UPDATE gpu_lease_activity SET warning_kind=NULL, return_at=NULL WHERE lease_id=?",
                                   (lease_id,))
                        cancel_stale_idle_notices(db, lease_id, now)
                return
            self._reconcile_activity(row, now)
        elif state == "draining":
            # A busy response must leave new submissions blocked across ticks.
            result = self.runtime.drain(row["service_id"], lease_id)
            if result == "idle":
                self._update(lease_id, state, "stopping", row["reason"])
            elif result != "busy":
                self._update(lease_id, state, "recovery_required", "drain could not be verified")
            elif (self.warned_drain_lease_id != lease_id
                  and gpu_drain_overdue(row, self.store.policy["gpu_jobs"]["drain_warning_seconds"], now)):
                logging.getLogger("gnuvil.controller").warning(
                    "GPU lease %d is still draining and requires operator attention", lease_id)
                self.warned_drain_lease_id = lease_id
        elif state == "stopping":
            # stop() must not force kill, and must identify the same lease.
            if self.runtime.stop(row["service_id"], lease_id) is not True:
                self._update(lease_id, state, "recovery_required", "graceful stop could not be verified")
            elif self.runtime.gpu_idle() is True:
                outcome = self.runtime.work_result(row["service_id"], lease_id) if hasattr(self.runtime, "work_result") else "completed"
                if outcome not in {"completed", "failed"}:
                    self._update(lease_id, state, "recovery_required", "workload exit could not be verified")
                else:
                    if row["reason"] == "allocation window no longer fits":
                        self._update(lease_id, state, "failed", row["reason"], ended_at=timestamp(now))
                    else:
                        self._update(lease_id, state, outcome, "workload failed" if outcome == "failed" else row["reason"] or "lease ended", ended_at=timestamp(now))
            else:
                self._update(lease_id, state, "recovery_required", "GPU return could not be verified")

    @staticmethod
    def _merge_sample(activity, sample, now):
        ready_dt = datetime.fromisoformat(activity["ready_at"])
        if sample["kind"] == "job":
            first = activity["first_used_at"] or activity["ready_at"]
            return first, timestamp(now), 1, 1, activity["work_counts"], True
        busy = bool(sample["busy"])
        prev_counts = json.loads(activity["work_counts"] or "{}")
        counts = sample.get("work_counts") or {}
        idles = sample.get("work_idle_seconds") or {}
        work_happened = busy
        effective_used = now if busy else None
        merged_counts = dict(prev_counts)
        for key, count in counts.items():
            prev = prev_counts.get(key, 0)
            merged_counts[key] = count
            if (count < prev and count > 0) or count > prev:
                work_happened = True
                age = idles.get(key)
                candidate = max(ready_dt, now - timedelta(seconds=age)) if (not busy and type(age) is int) else now
                effective_used = max(effective_used, candidate) if effective_used else candidate
        first = activity["first_used_at"]
        last = activity["last_used_at"]
        new_work = False
        if work_happened and effective_used is not None:
            prev_last = datetime.fromisoformat(last) if last else None
            updated_last = max(prev_last, effective_used) if prev_last else effective_used
            new_work = busy or prev_last is None or updated_last > prev_last
            first = first or timestamp(effective_used)
            last = timestamp(updated_last)
        return first, last, int(busy), 0, json.dumps(merged_counts, sort_keys=True), new_work

    def _reconcile_activity(self, row, now):
        if not hasattr(self.runtime, "observe_activity"):
            return
        lease_id = row["id"]
        sample = self.runtime.observe_activity(row["service_id"], lease_id)
        if sample is None:
            return
        should_attempt_return = False
        return_reason = None
        with self.store.transaction() as db:
            lease = db.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()
            if not lease or lease["status"] != "ready":
                return
            activity = db.execute("SELECT * FROM gpu_lease_activity WHERE lease_id=?", (lease_id,)).fetchone()
            if not activity:
                ready_at = lease["started_at"] or timestamp(now)
                db.execute("INSERT INTO gpu_lease_activity(lease_id, ready_at) VALUES (?, ?)", (lease_id, ready_at))
                activity = db.execute("SELECT * FROM gpu_lease_activity WHERE lease_id=?", (lease_id,)).fetchone()
            first_used, last_used, is_working, is_job, counts_json, new_work = self._merge_sample(activity, sample, now)
            if is_job:
                db.execute("""UPDATE gpu_lease_activity
                    SET first_used_at=?, last_used_at=?, is_working=1, is_job=1, work_counts=?, checked_at=?
                    WHERE lease_id=?""", (first_used, last_used, counts_json, timestamp(now), lease_id))
                return
            if new_work:
                db.execute("""UPDATE gpu_lease_activity
                    SET first_used_at=?, last_used_at=?, is_working=?, is_job=0, work_counts=?, checked_at=?,
                        warning_kind=NULL, warned_at=NULL, final_warned_at=NULL, final_warned_for=NULL,
                        return_at=NULL, grace_count=0, grace_until=NULL, grace_at=NULL
                    WHERE lease_id=?""", (first_used, last_used, is_working, counts_json, timestamp(now), lease_id))
                cancel_stale_idle_notices(db, lease_id, now)
                if is_working:
                    return
                activity = db.execute("SELECT * FROM gpu_lease_activity WHERE lease_id=?", (lease_id,)).fetchone()
            else:
                db.execute("""UPDATE gpu_lease_activity
                    SET first_used_at=?, last_used_at=?, is_working=?, is_job=0, work_counts=?, checked_at=?
                    WHERE lease_id=?""", (first_used, last_used, is_working, counts_json, timestamp(now), lease_id))
                if is_working:
                    return
                activity = db.execute("SELECT * FROM gpu_lease_activity WHERE lease_id=?", (lease_id,)).fetchone()
            idle_cfg = self.store.policy["leases"]["idle"]
            if not idle_cfg["enabled"] or lease["shared_run_id"] is not None:
                return
            unused = first_used is None
            anchor = datetime.fromisoformat(activity["ready_at"] if unused else last_used)
            has_waiters = idle_waiters_present(db, lease["owner_uid"], now)
            rule = idle_cfg[("unused_" if unused else "idle_") + ("with_waiters" if has_waiters else "without_waiters")]
            warn_at = anchor + timedelta(minutes=rule["warn_minutes"])
            expires_at = datetime.fromisoformat(lease["expires_at"])
            if now < warn_at:
                if (activity["warning_kind"] is not None or activity["return_at"] is not None
                        or activity["warned_at"] is not None):
                    db.execute("""UPDATE gpu_lease_activity
                        SET warning_kind=NULL, warned_at=NULL, final_warned_at=NULL,
                            final_warned_for=NULL, return_at=NULL
                        WHERE lease_id=?""", (lease_id,))
                    cancel_stale_idle_notices(db, lease_id, now)
                return
            final_delta = timedelta(minutes=idle_cfg["final_warning_minutes"])
            grace_until_dt = datetime.fromisoformat(activity["grace_until"]) if activity["grace_until"] else None
            grace_at_dt = datetime.fromisoformat(activity["grace_at"]) if activity["grace_at"] else None
            prev_return_dt = datetime.fromisoformat(activity["return_at"]) if activity["return_at"] else None
            if idle_cfg["auto_return_enabled"] and rule["return_minutes"] is not None:
                natural_return = anchor + timedelta(minutes=rule["return_minutes"])
                if grace_until_dt:
                    natural_return = max(natural_return, grace_until_dt)
                if prev_return_dt is None and activity["warned_at"] is not None:
                    # Previously no auto-return applied (e.g. waiter arrived after 60m suggestion).
                    candidate_return = max(natural_return, now + final_delta)
                elif prev_return_dt is not None and natural_return < prev_return_dt:
                    # A newly arrived waiter shortened an already-announced auto-return time.
                    candidate_return = min(prev_return_dt, max(natural_return, now + final_delta))
                elif prev_return_dt is None and natural_return <= now:
                    # Never auto-return without first giving a final warning window.
                    candidate_return = now + final_delta
                else:
                    candidate_return = natural_return
                effective_return_dt = candidate_return if candidate_return < expires_at else None
            else:
                effective_return_dt = None
            effective_return_str = timestamp(effective_return_dt) if effective_return_dt else None
            in_grace = grace_until_dt is not None and now < grace_until_dt
            if effective_return_dt is not None and now >= effective_return_dt and not in_grace:
                should_attempt_return = True
                return_reason = "unused_auto_return" if unused else "idle_auto_return"
                db.execute("UPDATE gpu_lease_activity SET return_at=? WHERE lease_id=?",
                           (effective_return_str, lease_id))
            else:
                in_final_window = (
                    effective_return_dt is not None
                    and now >= effective_return_dt - final_delta
                    and (grace_at_dt is None or effective_return_dt - final_delta > grace_at_dt or not in_grace)
                )
                if in_final_window:
                    if activity["final_warned_for"] != effective_return_str:
                        reservation_notice(db, lease_id, "idle_final_warning")
                        db.execute("""UPDATE gpu_lease_activity
                            SET warning_kind='final', warned_at=coalesce(warned_at, ?),
                                final_warned_at=?, final_warned_for=?, return_at=?
                            WHERE lease_id=?""",
                            (timestamp(now), timestamp(now), effective_return_str, effective_return_str, lease_id))
                    else:
                        db.execute("UPDATE gpu_lease_activity SET warning_kind='final', return_at=? WHERE lease_id=?",
                                   (effective_return_str, lease_id))
                elif in_grace:
                    db.execute("UPDATE gpu_lease_activity SET warning_kind=NULL, return_at=? WHERE lease_id=?",
                               (effective_return_str, lease_id))
                else:
                    kind = "unused" if unused else ("suggest" if rule["return_minutes"] is None else "idle")
                    if activity["warned_at"] is None:
                        reservation_notice(db, lease_id, "idle_warning")
                        db.execute("""UPDATE gpu_lease_activity
                            SET warning_kind=?, warned_at=?, return_at=?
                            WHERE lease_id=?""", (kind, timestamp(now), effective_return_str, lease_id))
                    else:
                        db.execute("UPDATE gpu_lease_activity SET warning_kind=?, return_at=? WHERE lease_id=?",
                                   (kind, effective_return_str, lease_id))
        if not should_attempt_return:
            return
        begin = getattr(self.runtime, "begin_idle_return", None)
        if not callable(begin):
            return
        try:
            outcome, drain_sample = begin(row["service_id"], lease_id)
        except WorkloadChanged:
            raise
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, ControlRefused, RuntimeRefused) as error:
            LOG.warning("GPU lease %d automatic idle return skipped because status is uncertain: %s",
                        lease_id, type(error).__name__)
            return
        if outcome == "exempt":
            return
        resume_needed = False
        with self.store.transaction() as db:
            live_lease = db.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()
            live_activity = db.execute("SELECT * FROM gpu_lease_activity WHERE lease_id=?", (lease_id,)).fetchone()
            if not live_lease or live_lease["status"] != "ready" or not live_activity:
                resume_needed = outcome == "drained" and bool(live_lease and live_lease["status"] == "ready")
            else:
                drain_new_work = False
                if drain_sample is not None:
                    first_u, last_u, working_u, _, counts_u, drain_new_work = self._merge_sample(
                        live_activity, drain_sample, now)
                if outcome == "busy" or drain_new_work:
                    resume_needed = outcome == "drained"
                    if drain_sample is not None:
                        db.execute("""UPDATE gpu_lease_activity
                            SET first_used_at=?, last_used_at=?, is_working=?, work_counts=?, checked_at=?,
                                warning_kind=NULL, warned_at=NULL, final_warned_at=NULL, final_warned_for=NULL,
                                return_at=NULL, grace_count=0, grace_until=NULL, grace_at=NULL
                            WHERE lease_id=?""",
                            (first_u, last_u, working_u, counts_u, timestamp(now), lease_id))
                    else:
                        db.execute("""UPDATE gpu_lease_activity
                            SET first_used_at=coalesce(first_used_at, ?), last_used_at=?, is_working=1, checked_at=?,
                                warning_kind=NULL, warned_at=NULL, final_warned_at=NULL, final_warned_for=NULL,
                                return_at=NULL, grace_count=0, grace_until=NULL, grace_at=NULL
                            WHERE lease_id=?""",
                            (timestamp(now), timestamp(now), timestamp(now), lease_id))
                    cancel_stale_idle_notices(db, lease_id, now)
                elif (live_activity["grace_until"]
                      and datetime.fromisoformat(live_activity["grace_until"]) > now):
                    # Concurrent user confirmation won the race while drain was probed.
                    resume_needed = True
                elif datetime.fromisoformat(live_lease["expires_at"]) <= now:
                    db.execute("UPDATE leases SET status='draining', reason='lease expired' WHERE id=? AND status='ready'",
                               (lease_id,))
                    db.execute("UPDATE gpu_lease_activity SET warning_kind=NULL, return_at=NULL WHERE lease_id=?",
                               (lease_id,))
                    cancel_stale_idle_notices(db, lease_id, now)
                else:
                    changed = db.execute("UPDATE leases SET status='draining', reason=? WHERE id=? AND status='ready'",
                                         (return_reason, lease_id)).rowcount
                    if changed:
                        db.execute("""INSERT INTO gpu_lease_events(lease_id, actor_uid, recorded_at, event)
                            VALUES (?, 'system:idle', ?, 'release_requested')""", (lease_id, timestamp(now)))
                        db.execute("UPDATE gpu_lease_activity SET warning_kind=NULL, return_at=NULL WHERE lease_id=?",
                                   (lease_id,))
                        cancel_stale_idle_notices(db, lease_id, now)
        if resume_needed and callable(getattr(self.runtime, "cancel_idle_return", None)):
            self.runtime.cancel_idle_return(row["service_id"], lease_id)
