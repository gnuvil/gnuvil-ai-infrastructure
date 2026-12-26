"""Deliver persisted notification events with bounded retries and live preferences."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from urllib.parse import urlencode

from discord_bot_client import DeliveryError, DeliveryRateLimited
from discord_messages import duration, notice_embed, portal_button
from platform_discord_control import ButtonRefused
from platform_state import early_opening, extension_choices, reservation_end, timestamp, utcnow

MAX_ATTEMPTS = 7


class Outbox:
    def __init__(self, store, client, controls, *, portal_origin=None):
        self.store, self.client, self.controls = store, client, controls
        self.portal = portal_button(portal_origin)
        self.resume_delivery_at = None

    def _lease_view(self, lease_id, now, *, early=False):
        """What a notice may show about a lease, read fresh at delivery time."""
        with closing(self.store.connect()) as db:
            db.execute("BEGIN")
            row = db.execute("""SELECT l.*, coalesce(b.name, json_extract(s.spec, '$.name'), l.service_id) AS name,
                a.first_used_at, a.last_used_at, a.is_working, a.warning_kind AS idle_warning,
                a.return_at AS idle_return_at, a.grace_count AS idle_grace_count, a.grace_until AS idle_grace_until
                FROM leases l LEFT JOIN services s ON s.id=l.service_id
                LEFT JOIN builtin_gpu_leases b ON b.lease_id=l.id
                LEFT JOIN gpu_lease_activity a ON a.lease_id=l.id WHERE l.id=?""", (lease_id,)).fetchone()
            if not row:
                return None
            opening = early_opening(db, self.store.policy, now) if early else None
            options, blocker = extension_choices(db, row, self.store.policy, now) if row["status"] == "ready" else ([], None)
            policy = self.store.policy["leases"]
            max_grace = policy["idle"]["max_grace_extensions"]
            can_keep = bool(row["status"] == "ready" and not row["is_working"] and row["idle_warning"]
                            and (row["idle_grace_count"] or 0) < max_grace)
            return {"service_id": row["service_id"], "opening": opening,
                    "name": row["name"], "minutes": row["requested_minutes"], "expires_at": row["expires_at"],
                    "allocated_minutes": row["allocated_minutes"], "duration_mode": row["duration_mode"],
                    "extensions": row["extensions"], "max_extensions": policy["max_extensions"],
                    "extension_minutes": policy["extension_minutes"],
                    "scheduled_at": row["scheduled_at"],
                    "scheduled_end": timestamp(reservation_end(row)) if row["scheduled_at"] else None,
                    "reservation_delay": row["reservation_delay"], "status": row["status"], "reason": row["reason"],
                    "first_used_at": row["first_used_at"], "last_used_at": row["last_used_at"],
                    "is_working": bool(row["is_working"]), "idle_warning": row["idle_warning"],
                    "idle_return_at": row["idle_return_at"], "idle_grace_until": row["idle_grace_until"],
                    "can_idle_keep": can_keep,
                    "position": db.execute("SELECT count(*) FROM leases WHERE status='queued' AND scheduled_at IS NULL AND id<=?",
                                           (lease_id,)).fetchone()[0] if row["status"] == "queued" and not row["scheduled_at"] else None,
                    "extension_options": options, "extend_blocker": blocker}

    def _buttons(self, event, lease_id, discord_id, view, now):
        """Link first, then the signed controls the lease can really use right now."""
        buttons = [self.portal] if self.portal and (event in {"ready", "reserved", "idle_warning", "idle_final_warning"}
                                                     or event.startswith("reservation_")) else []
        if buttons and event == "reservation_early":
            if view["opening"]["advance"]:
                return [{"label": "앞당겨 사용하기", "url": self.portal["url"] + "platform/queue#gpu-reservations"}]
            query = urlencode({"service": view["service_id"]})
            buttons = [{"label": "빈 구간 확인하기", "url": self.portal["url"] + "platform/queue?" + query + "#gpu-request"}]
        if self.controls is not None and view and event in {"idle_warning", "idle_final_warning"}:
            actions = []
            if view.get("can_idle_keep"):
                actions.append(("계속 사용할게요", "keep", 1, 1))
            actions.append(("지금 반환하기", "release", 2, 1))
            controls = []
            for label, action, style, units in actions:
                try:
                    token = self.controls.issue(lease_id, discord_id, action, now, units=units,
                                                expected_extensions=view["extensions"])
                except ButtonRefused:
                    return buttons
                controls.append({"label": label, "style": style, "custom_id": token})
            buttons.extend(controls)
        if self.controls is not None and view and event in {"ready", "expiring", "extended"}:
            actions = [(duration(n * view["extension_minutes"]) + " 연장", "extend", 1, n)
                       for n in view["extension_options"]]
            actions.append(("반환", "release", 2, 1))
            controls = []
            for label, action, style, units in actions:
                try:
                    token = self.controls.issue(lease_id, discord_id, action, now, units=units,
                                                expected_extensions=view["extensions"])
                except ButtonRefused:
                    return buttons  # Never mix buttons from different lease versions.
                controls.append({"label": label, "style": style, "custom_id": token})
            buttons.extend(controls)
        return buttons

    @staticmethod
    def _warning_threshold(expires, now, started_at=None):
        expires_at = datetime.fromisoformat(expires)
        remaining = (expires_at - now).total_seconds()
        if remaining <= 0:
            return None
        # A lease no longer than the warning window would otherwise announce
        # its entire duration as "remaining" the moment it starts.
        window = (expires_at - datetime.fromisoformat(started_at)).total_seconds() if started_at else None
        return next((minutes for minutes in (1, 10, 30)
                     if remaining <= minutes * 60 and (window is None or minutes * 60 < window)), None)

    def _enqueue_reminder(self, now):
        # Read first so an idle bot does not continually take a database write lock.
        with closing(self.store.connect()) as db:
            lease = db.execute("""SELECT l.id, l.owner_uid, l.expires_at, l.started_at FROM leases l
                JOIN discord_links d ON d.owner_uid=l.owner_uid
                JOIN notification_preferences p ON p.owner_uid=l.owner_uid AND p.lease_events=1
                WHERE l.status='ready' AND l.expires_at>? AND l.expires_at<=?""",
                (timestamp(now), timestamp(now + timedelta(minutes=30)))).fetchone()
            if not lease:
                return
            threshold = self._warning_threshold(lease["expires_at"], now, lease["started_at"])
            if not threshold or db.execute("""SELECT 1 FROM discord_lease_reminders
                WHERE lease_id=? AND expires_at=? AND threshold=?""",
                (lease["id"], lease["expires_at"], threshold)).fetchone():
                return
        with self.store.transaction() as db:
            cursor = db.execute("""INSERT INTO discord_outbox(owner_uid, category, object_id, event)
                SELECT l.owner_uid, 'lease', l.id, 'expiring' FROM leases l
                JOIN discord_links d ON d.owner_uid=l.owner_uid
                JOIN notification_preferences p ON p.owner_uid=l.owner_uid AND p.lease_events=1
                WHERE l.id=? AND l.status='ready' AND l.expires_at=? AND NOT EXISTS (
                    SELECT 1 FROM discord_lease_reminders WHERE lease_id=l.id AND expires_at=l.expires_at AND threshold=?)""",
                (lease["id"], lease["expires_at"], threshold))
            if cursor.rowcount:
                db.execute("INSERT INTO discord_lease_reminders VALUES (?, ?, ?, ?)",
                           (lease["id"], lease["expires_at"], threshold, cursor.lastrowid))

    def deliver_one(self, now=None):
        """Call under the bot's exclusive process lock; never hold a DB lock over HTTP."""
        injected_now = now
        now = now or utcnow()
        self._enqueue_reminder(now)
        if self.resume_delivery_at and self.resume_delivery_at > now:
            return False
        with closing(self.store.connect()) as db:
            row = db.execute('''SELECT o.*, d.discord_id, p.lease_events, p.service_events,
                r.expires_at AS reminder_expiry, r.threshold, l.status AS lease_status, l.expires_at AS current_expiry,
                l.started_at AS lease_started_at
                FROM discord_outbox o LEFT JOIN discord_links d ON d.owner_uid=o.owner_uid
                LEFT JOIN notification_preferences p ON p.owner_uid=o.owner_uid
                LEFT JOIN discord_lease_reminders r ON r.outbox_id=o.id
                LEFT JOIN leases l ON l.id=r.lease_id
                WHERE o.delivered_at IS NULL AND (o.next_attempt IS NULL OR o.next_attempt<=?)
                ORDER BY o.id LIMIT 1''', (timestamp(now),)).fetchone()
        if not row:
            return False
        preference = {"lease": "lease_events", "service": "service_events"}.get(row["category"])
        permitted = row["discord_id"] and (row["category"] == "test" or (preference and row[preference]))
        is_reminder = row["event"] == "expiring"
        stale = is_reminder and (row["lease_status"] != "ready" or row["current_expiry"] != row["reminder_expiry"]
            or self._warning_threshold(row["reminder_expiry"], now, row["lease_started_at"]) != row["threshold"])
        is_lease = row["category"] == "lease"
        early = row["event"] == "reservation_early"
        view = self._lease_view(row["object_id"], now, early=early) if permitted and is_lease else None
        if row["event"] in {"reservation_upcoming", "reservation_delayed"}:
            stale = (not view or view["status"] != "queued"
                     or (row["event"] == "reservation_upcoming" and datetime.fromisoformat(view["scheduled_at"]) <= now))
        if row["event"] in {"idle_warning", "idle_final_warning"}:
            stale = (not view or view["status"] != "ready" or view.get("is_working")
                     or not view.get("idle_warning")
                     or (row["event"] == "idle_final_warning" and view.get("idle_warning") != "final"))
        if permitted and early:
            opening = view and view["opening"]
            stale = not opening or opening["id"] != row["object_id"] or opening["owner"] != row["owner_uid"]
        if not permitted or stale:
            with self.store.transaction() as db:
                db.execute("UPDATE discord_outbox SET delivered_at=?, last_error=? WHERE id=? AND delivered_at IS NULL",
                           (timestamp(now), "stale" if stale else "disabled", row["id"]))
            return True
        buttons = self._buttons(row["event"], row["object_id"], row["discord_id"], view, now) if is_lease else []
        embed = notice_embed(row["event"], threshold=row["threshold"], lease=view, now=now,
                             number=row["object_id"] if row["category"] != "test" else None,
                             extend_button=row["event"] == "expiring" and any(item.get("style") == 1 for item in buttons))
        # A send may succeed before SQLite can record delivery. Reuse the nonce on retry.
        delivery_key = f"{row['id']}:{row['created_at']}:{row['discord_id']}"
        nonce = sha256(delivery_key.encode("ascii")).hexdigest()[:25]
        try:
            self.client.send_dm(row["discord_id"], embeds=[embed], buttons=buttons, nonce=nonce)
        except ValueError:
            # A message that can never be valid must not block every notice behind it.
            with self.store.transaction() as db:
                db.execute("UPDATE discord_outbox SET delivered_at=?, last_error='delivery_abandoned' WHERE id=? AND delivered_at IS NULL",
                           (timestamp(now), row["id"]))
            return True
        except DeliveryError as error:
            attempts = row["attempts"] + 1
            delay = min(3600, 30 * (2 ** min(attempts - 1, 7)))
            failed_at = injected_now or utcnow()
            if isinstance(error, DeliveryRateLimited):
                delay = max(delay, error.retry_after)
            try:
                retry_at = failed_at + timedelta(seconds=delay)
            except OverflowError:
                retry_at = datetime.max.replace(tzinfo=timezone.utc)
            if isinstance(error, DeliveryRateLimited) and error.global_limit:
                self.resume_delivery_at = retry_at
            exhausted = attempts >= MAX_ATTEMPTS
            with self.store.transaction() as db:
                db.execute("""UPDATE discord_outbox SET attempts=?, next_attempt=?, delivered_at=?, last_error=?
                              WHERE id=? AND delivered_at IS NULL""",
                           (attempts, None if exhausted else timestamp(retry_at),
                            timestamp(failed_at) if exhausted else None,
                            "delivery_abandoned" if exhausted else "delivery_failed", row["id"]))
        else:
            with self.store.transaction() as db:
                db.execute('UPDATE discord_outbox SET delivered_at=?, last_error=NULL WHERE id=? AND delivered_at IS NULL', (timestamp(now), row['id']))
        return True
