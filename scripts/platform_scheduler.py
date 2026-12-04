"""GPU lease state machine with an injected, safety-checking runtime.

Not wired into the controller. The runtime must share the existing host GPU lock,
perform only graceful operations, and positively identify the managed workload.
"""

from contextlib import closing
from datetime import datetime, timedelta

from platform_state import timestamp, utcnow

ACTIVE = ("starting", "ready", "draining", "stopping", "blocked", "recovery_required")


class Scheduler:
    def __init__(self, store, runtime):
        self.store = store
        self.runtime = runtime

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
        with self.runtime.exclusive():
            with closing(self.store.connect()) as db:
                active = db.execute("SELECT * FROM leases WHERE status IN ('starting','ready','draining','stopping','blocked','recovery_required')").fetchone()
            if active:
                self._active(active, now)
            else:
                self._start_next()

    def _start_next(self):
        # False and unknown both block; never assume missing telemetry means idle.
        if self.runtime.gpu_idle() is not True:
            return
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM leases WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if not row:
                return
            updated = db.execute("UPDATE leases SET status='starting' WHERE id=? AND status='queued'", (row["id"],))
            if updated.rowcount != 1:
                return
        try:
            # Must be an idempotent operation bound to this lease and approved spec.
            self.runtime.start(row["service_id"], row["id"])
        except Exception:
            self._update(row["id"], "starting", "recovery_required", "start failed; inspect workload and GPU")

    def _active(self, row, now):
        state, lease_id = row["status"], row["id"]
        if state in {"blocked", "recovery_required"}:
            return
        try:
            if state == "starting":
                readiness = self.runtime.readiness(row["service_id"], lease_id)
                if readiness == "ready":
                    expires = now + timedelta(minutes=row["requested_minutes"])
                    self._update(lease_id, state, "ready", started_at=timestamp(now), expires_at=timestamp(expires))
                elif readiness != "starting":
                    self._update(lease_id, state, "recovery_required", "readiness uncertain or failed")
            elif state == "ready":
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
                    self._update(lease_id, state, "stopping")
                elif result != "busy":
                    self._update(lease_id, state, "recovery_required", "drain could not be verified")
            elif state == "stopping":
                # stop() must not force kill, and must identify the same lease.
                if self.runtime.stop(row["service_id"], lease_id) is not True:
                    self._update(lease_id, state, "recovery_required", "graceful stop could not be verified")
                elif self.runtime.gpu_idle() is True:
                    self._update(lease_id, state, "completed", "lease expired", ended_at=timestamp(now))
                else:
                    self._update(lease_id, state, "recovery_required", "GPU return could not be verified")
        except Exception:
            self._update(lease_id, state, "recovery_required", "runtime check failed")
