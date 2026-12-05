"""Deliver persisted notification events with bounded retries and live preferences."""
from contextlib import closing
from datetime import timedelta

from discord_bot_client import DeliveryError
from platform_discord_control import ButtonRefused
from platform_state import timestamp, utcnow

MAX_ATTEMPTS = 7


class Outbox:
    def __init__(self, store, client, controls):
        self.store, self.client, self.controls = store, client, controls

    def deliver_one(self, now=None):
        """Call under the bot's exclusive process lock; never hold a DB lock over HTTP."""
        now = now or utcnow()
        with closing(self.store.connect()) as db:
            row = db.execute('''SELECT o.*, d.discord_id, p.job_events, p.lease_events, p.service_events
                FROM discord_outbox o LEFT JOIN discord_links d ON d.owner_uid=o.owner_uid
                LEFT JOIN notification_preferences p ON p.owner_uid=o.owner_uid
                WHERE o.delivered_at IS NULL AND (o.next_attempt IS NULL OR o.next_attempt<=?)
                ORDER BY o.id LIMIT 1''', (timestamp(now),)).fetchone()
        if not row:
            return False
        preference = {"cpu": "job_events", "lease": "lease_events", "service": "service_events"}.get(row["category"])
        permitted = row["discord_id"] and (row["category"] == "test" or (preference and row[preference]))
        if not permitted:
            with self.store.transaction() as db:
                db.execute("UPDATE discord_outbox SET delivered_at=?, last_error='disabled' WHERE id=? AND delivered_at IS NULL", (timestamp(now), row['id']))
            return True
        names = {'ready': 'GPU 사용권이 준비되었습니다', 'expired': 'GPU 사용권 시간이 만료되었습니다',
                 'test': 'Gnuvil AI Lab 테스트 알림입니다', 'running': 'CPU 작업이 시작되었습니다', 'completed': '작업이 완료되었습니다', 'failed': '작업이 실패했습니다',
                 'registration_approved': '서비스 등록이 승인되었습니다',
                 'registration_rejected': '서비스 등록이 거부되었습니다',
                 'revision_approved': '서비스 변경이 승인되었습니다',
                 'revision_rejected': '서비스 변경이 거부되었습니다',
                 'deletion_approved': '서비스 삭제 요청이 승인되었습니다',
                 'deletion_rejected': '서비스 삭제 요청이 거부되었습니다'}
        content = names[row['event']] + (f" (번호 {row['object_id']})" if row['category'] != 'test' else "")
        buttons = []
        if self.controls is not None and row['category'] == 'lease' and row['event'] == 'ready':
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
