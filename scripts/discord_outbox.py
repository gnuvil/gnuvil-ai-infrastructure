"""Deliver persisted notification events with bounded retries and live preferences."""
from contextlib import closing
from datetime import datetime, timedelta

from discord_bot_client import DeliveryError
from platform_discord_control import ButtonRefused
from platform_state import timestamp, utcnow

MAX_ATTEMPTS = 7


class Outbox:
    def __init__(self, store, client, controls):
        self.store, self.client, self.controls = store, client, controls

    @staticmethod
    def _warning_threshold(expires, now):
        remaining = (datetime.fromisoformat(expires) - now).total_seconds()
        if remaining <= 0:
            return None
        return next((minutes for minutes in (1, 10, 30) if remaining <= minutes * 60), None)

    def _enqueue_reminder(self, now):
        # Read first so an idle bot does not continually take a database write lock.
        with closing(self.store.connect()) as db:
            lease = db.execute("""SELECT l.id, l.owner_uid, l.expires_at FROM leases l
                JOIN discord_links d ON d.owner_uid=l.owner_uid
                JOIN notification_preferences p ON p.owner_uid=l.owner_uid AND p.lease_events=1
                WHERE l.status='ready' AND l.expires_at>? AND l.expires_at<=?""",
                (timestamp(now), timestamp(now + timedelta(minutes=30)))).fetchone()
            if not lease:
                return
            threshold = self._warning_threshold(lease["expires_at"], now)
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
        now = now or utcnow()
        self._enqueue_reminder(now)
        with closing(self.store.connect()) as db:
            row = db.execute('''SELECT o.*, d.discord_id, p.job_events, p.lease_events, p.service_events,
                r.expires_at AS reminder_expiry, r.threshold, l.status AS lease_status, l.expires_at AS current_expiry
                FROM discord_outbox o LEFT JOIN discord_links d ON d.owner_uid=o.owner_uid
                LEFT JOIN notification_preferences p ON p.owner_uid=o.owner_uid
                LEFT JOIN discord_lease_reminders r ON r.outbox_id=o.id
                LEFT JOIN leases l ON l.id=r.lease_id
                WHERE o.delivered_at IS NULL AND (o.next_attempt IS NULL OR o.next_attempt<=?)
                ORDER BY o.id LIMIT 1''', (timestamp(now),)).fetchone()
        if not row:
            return False
        preference = {"cpu": "job_events", "lease": "lease_events", "service": "service_events"}.get(row["category"])
        permitted = row["discord_id"] and (row["category"] == "test" or (preference and row[preference]))
        is_reminder = row["event"] == "expiring"
        stale = is_reminder and (row["lease_status"] != "ready" or row["current_expiry"] != row["reminder_expiry"]
            or self._warning_threshold(row["reminder_expiry"], now) != row["threshold"])
        if not permitted or stale:
            with self.store.transaction() as db:
                db.execute("UPDATE discord_outbox SET delivered_at=?, last_error=? WHERE id=? AND delivered_at IS NULL",
                           (timestamp(now), "stale" if stale else "disabled", row["id"]))
            return True
        names = {'queued': 'GPU 사용권 요청이 대기열에 등록되었습니다', 'starting': 'GPU 작업을 시작합니다',
                 'blocked': 'GPU 작업이 차단되었습니다', 'recovery_required': 'GPU 작업 상태를 확인할 수 없어 운영진 확인이 필요합니다',
                 'ready': 'GPU 사용권이 준비되었습니다', 'extended': 'GPU 사용권이 연장되었습니다', 'expired': 'GPU 사용권 시간이 만료되었습니다',
                 'test': 'Gnuvil AI Lab 테스트 알림입니다', 'running': 'CPU 작업이 시작되었습니다', 'completed': '작업이 완료되었습니다', 'failed': '작업이 실패했습니다',
                 'registration_approved': '서비스 등록이 승인되었습니다',
                 'registration_rejected': '서비스 등록이 거부되었습니다',
                 'revision_approved': '서비스 변경이 승인되었습니다',
                 'revision_rejected': '서비스 변경이 거부되었습니다',
                 'deletion_approved': '서비스 삭제 요청이 승인되었습니다',
                 'deletion_rejected': '서비스 삭제 요청이 거부되었습니다'}
        content = (f"GPU 사용권이 {row['threshold']}분 이내에 만료됩니다" if is_reminder else names[row["event"]])
        if row["category"] != "test":
            content += f" (번호 {row['object_id']})"
        buttons = []
        if self.controls is not None and row['category'] == 'lease' and row['event'] in {'ready', 'expiring', 'extended'}:
            try:
                buttons = [{'label': label, 'custom_id': self.controls.issue(row['object_id'], row['discord_id'], action, now)}
                           for label, action in [('연장', 'extend'), ('반환', 'release')]]
            except ButtonRefused:
                pass  # A stale ready notification has no actionable buttons.
        try:
            self.client.send_dm(row['discord_id'], content, buttons=buttons)
        except DeliveryError:
            attempts = row['attempts'] + 1
            delay = min(3600, 30 * (2 ** min(attempts - 1, 7)))
            exhausted = attempts >= MAX_ATTEMPTS
            with self.store.transaction() as db:
                db.execute("""UPDATE discord_outbox SET attempts=?, next_attempt=?, delivered_at=?, last_error=?
                              WHERE id=? AND delivered_at IS NULL""",
                           (attempts, None if exhausted else timestamp(now + timedelta(seconds=delay)),
                            timestamp(now) if exhausted else None,
                            "delivery_abandoned" if exhausted else "delivery_failed", row["id"]))
        else:
            with self.store.transaction() as db:
                db.execute('UPDATE discord_outbox SET delivered_at=?, last_error=NULL WHERE id=? AND delivered_at IS NULL', (timestamp(now), row['id']))
        return True
