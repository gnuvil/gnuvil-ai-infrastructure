"""GPU lease state machine with an injected, safety-checking runtime.

The runtime shares the existing host GPU lock, performs only graceful operations,
and positively identifies the managed workload.
"""

from contextlib import closing
from datetime import datetime, timedelta
import json
import logging
import re

from platform_state import gpu_drain_overdue, timestamp, utcnow, validate_spec

ACTIVE = ("starting", "ready", "draining", "stopping", "blocked", "recovery_required")


class Scheduler:
    def __init__(self, store, runtime):
        self.store = store
        self.runtime = runtime
        self.warned_drain_lease_id = None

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
            return result.rowcount == 1

    def tick(self, now=None):
        """Make at most one state transition while holding the shared GPU lock."""
        now = now or utcnow()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("scheduler time must be timezone-aware")
        with self.runtime.exclusive():
            with closing(self.store.connect()) as db:
                active = db.execute("""SELECT l.*, (SELECT min(e.recorded_at) FROM gpu_lease_events e
                    WHERE e.lease_id=l.id AND e.event='release_requested') AS release_requested_at
                    FROM leases l WHERE l.status IN ('starting','ready','draining','stopping','blocked','recovery_required')""").fetchone()
            if active:
                self._active(active, now)
            else:
                self._start_next()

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

    def _start_next(self):
        # False and unknown both block; never assume missing telemetry means idle.
        if self.runtime.gpu_idle() is not True:
            return
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM leases WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if not row:
                return
            lease = self._current(db, row["id"])
            if not lease:
                db.execute("UPDATE leases SET status='failed', reason='approval_changed', ended_at=? WHERE id=? AND status='queued'",
                           (timestamp(utcnow()), row["id"]))
                return
            updated = db.execute("UPDATE leases SET status='starting' WHERE id=? AND status='queued'", (row["id"],))
            if updated.rowcount != 1:
                return
        try:
            authorized = self.runtime.is_current_member(lease["owner_uid"]) is True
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
            if current != lease:
                db.execute("UPDATE leases SET status='failed', reason='approval_changed', ended_at=? WHERE id=?",
                           (timestamp(utcnow()), lease["id"]))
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
            except Exception:
                db.execute("UPDATE leases SET status='recovery_required', reason='start failed; inspect workload and GPU' WHERE id=?",
                           (lease["id"],))

    def _active(self, row, now):
        state, lease_id = row["status"], row["id"]
        if state in {"blocked", "recovery_required"}:
            return
        try:
            # CLI administrators may override leases while holding the same GPU
            # lock. Before every later transition, positively verify that the
            # exact lease-bound workload is still the one running. A stale or
            # unverifiable observation must never drain or stop a replacement.
            if state in {"ready", "draining", "stopping"}:
                if self.runtime.lease_workload_matches(row["service_id"], lease_id) is not True:
                    self._update(lease_id, state, "recovery_required", "lease workload changed or cannot be verified")
                    return
            if state == "starting":
                readiness = self.runtime.readiness(row["service_id"], lease_id)
                if readiness == "ready":
                    if self.runtime.lease_workload_matches(row["service_id"], lease_id) is not True:
                        self._update(lease_id, state, "recovery_required", "lease workload changed or cannot be verified")
                    else:
                        expires = now + timedelta(minutes=row["requested_minutes"])
                        self._update(lease_id, state, "ready", started_at=timestamp(now), expires_at=timestamp(expires))
                elif readiness in {"completed", "failed"}:
                    if self.runtime.lease_workload_matches(row["service_id"], lease_id) is not True:
                        self._update(lease_id, state, "recovery_required", "lease workload changed or cannot be verified")
                    elif self.runtime.gpu_idle() is True:
                        self._update(lease_id, state, readiness, "workload exited", started_at=timestamp(now), ended_at=timestamp(now))
                elif readiness != "starting":
                    self._update(lease_id, state, "recovery_required", "readiness uncertain or failed")
            elif state == "ready":
                if hasattr(self.runtime, "work_result"):
                    result = self.runtime.work_result(row["service_id"], lease_id)
                    if result in {"completed", "failed"}:
                        if self.runtime.gpu_idle() is True:
                            self._update(lease_id, state, result, "workload exited", ended_at=timestamp(now))
                        return
                    if result != "running":
                        self._update(lease_id, state, "recovery_required", "workload status could not be verified")
                        return
                if datetime.fromisoformat(row["expires_at"]) <= now:
                    # A concurrent extension is serialized with this transition;
                    # recheck the current expiry under the same write transaction.
                    with self.store.transaction() as db:
                        db.execute("UPDATE leases SET status='draining', reason='lease expired' WHERE id=? AND status='ready' AND expires_at<=?",
                                   (lease_id, timestamp(now)))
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
                        self._update(lease_id, state, outcome, "workload failed" if outcome == "failed" else row["reason"] or "lease ended", ended_at=timestamp(now))
                else:
                    self._update(lease_id, state, "recovery_required", "GPU return could not be verified")
        except Exception:
            self._update(lease_id, state, "recovery_required", "runtime check failed")
