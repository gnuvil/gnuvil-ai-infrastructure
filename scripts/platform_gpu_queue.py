"""Member-facing GPU queue views and controls, independent of its runtime."""
from contextlib import closing
import json
import sqlite3

from platform_state import role


class GpuQueueUnavailable(Exception):
    pass


class GpuQueue:
    def __init__(self, store, *, available=False):
        self.store, self.available = store, available is True

    def snapshot(self, principal):
        actor = role(principal, self.store.policy)
        with closing(self.store.connect()) as db:
            rows = db.execute("""SELECT l.id, l.owner_uid, l.service_id, l.status, l.requested_minutes,
                       l.created_at, l.started_at, l.expires_at, l.extensions, l.reason, s.spec
                       FROM leases l JOIN services s ON s.id=l.service_id
                       WHERE l.status IN ('queued','starting','ready','draining','stopping','blocked','recovery_required')
                       ORDER BY CASE WHEN l.status='queued' THEN 1 ELSE 0 END, l.id LIMIT 102""").fetchall()
        active, waiting = None, []
        for row in rows[:101]:
            own = row['owner_uid'] == principal.uid
            can_manage = own or actor == 'admin'
            spec = json.loads(row['spec'])
            item = {'id': row['id'], 'service_id': row['service_id'], 'service_name': spec['name'],
                    'status': row['status'], 'requested_minutes': row['requested_minutes'],
                    'created_at': row['created_at'], 'started_at': row['started_at'],
                    'expires_at': row['expires_at'], 'extensions': row['extensions'],
                    'can_manage': can_manage, 'own': own}
            if can_manage: item['reason'] = row['reason']
            if actor == 'admin': item['owner_uid'] = row['owner_uid']
            if row['status'] == 'queued': waiting.append(item)
            else: active = item
        return {'available': self.available, 'active': active, 'waiting': waiting,
                'truncated': len(rows) > 101, 'max_extensions': self.store.policy['leases']['max_extensions'],
                'extension_minutes': self.store.policy['leases']['extension_minutes']}

    def request(self, principal, service_id, minutes):
        if not self.available:
            raise GpuQueueUnavailable('GPU 사용권 실행기가 연결되지 않았습니다.')
        try:
            return self.store.request_lease(principal, service_id, service_id, minutes)
        except sqlite3.IntegrityError as exc:
            raise ValueError('이미 해당 서비스에 대한 대기 또는 사용권이 있습니다.') from exc

    def cancel(self, principal, lease_id):
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError('사용권 번호를 확인하세요.')
        self.store.cancel(principal, lease_id)

    def extend(self, principal, lease_id):
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError('사용권 번호를 확인하세요.')
        if not self.available:
            raise GpuQueueUnavailable('GPU 사용권 실행기가 연결되지 않았습니다.')
        return self.store.extend(principal, lease_id)

    def release(self, principal, lease_id):
        if type(lease_id) is not int or lease_id < 1:
            raise ValueError('사용권 번호를 확인하세요.')
        if not self.available:
            raise GpuQueueUnavailable('GPU 사용권 실행기가 연결되지 않았습니다.')
        self.store.release(principal, lease_id)
