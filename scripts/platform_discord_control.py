"""Lease-button authorization independent of Discord transport and bot runtime.

Only a trusted bot transport may supply Discord's interaction and user IDs.
The handler rechecks account linkage, live membership and the lease in SQLite.
"""
import base64
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import hmac
import json
import re
import secrets

from platform_discord import SNOWFLAKE
from platform_state import confirm_lease_active, extend_ready_lease, cancel_stale_idle_notices, timestamp, utcnow

BUTTON = re.compile(r'g2:(extend(?:[1-9][0-9]{0,3})?|release|keep):([1-9][0-9]{0,18}):([1-9][0-9]{0,11}):([0-9]{1,3}):([A-Za-z0-9_-]{8}):([A-Za-z0-9_-]{22})\Z')


class ButtonRefused(Exception):
    pass


class DiscordLeaseControls:
    def __init__(self, store, membership, secret):
        if not isinstance(secret, str) or len(secret) < 32 or not secret.isascii():
            raise ValueError('a private button signing secret is required')
        self.store, self.membership, self.secret = store, membership, secret.encode('ascii')

    def _mac(self, payload, discord_id):
        raw = hmac.new(self.secret, (payload + ':' + discord_id).encode('ascii'), hashlib.sha256).digest()[:16]
        return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')

    def issue(self, lease_id, discord_id, action, now=None, *, units=1, expected_extensions=None):
        now = now or utcnow()
        if (type(lease_id) is not int or lease_id < 1 or not isinstance(discord_id, str)
                or not SNOWFLAKE.fullmatch(discord_id) or action not in {'extend', 'release', 'keep'}
                or type(units) is not int or units not in (1, 2, 4) or (action in {'release', 'keep'} and units != 1)
                or now.tzinfo is None or now.utcoffset() is None):
            raise ValueError('invalid button input')
        with closing(self.store.connect()) as db:
            row = db.execute('''SELECT l.expires_at, l.extensions FROM leases l JOIN discord_links d ON d.owner_uid=l.owner_uid
                                WHERE l.id=? AND l.status='ready' AND d.discord_id=?''', (lease_id, discord_id)).fetchone()
        if not row:
            raise ButtonRefused('사용 가능한 사용권을 찾을 수 없습니다.')
        expires = datetime.fromisoformat(row['expires_at'])
        if expires <= now:
            raise ButtonRefused('이미 만료된 사용권입니다.')
        if expected_extensions is not None and row['extensions'] != expected_extensions:
            raise ButtonRefused('사용권이 변경되었습니다.')
        if action == 'extend':
            # Bind the displayed minutes to the button even if policy changes later.
            action += str(units * self.store.policy['leases']['extension_minutes'])
        # Limit stale notifications even if a future policy permits long leases.
        deadline = min(expires, now + timedelta(hours=24))
        payload = f'g2:{action}:{lease_id}:{int(deadline.timestamp())}:{row["extensions"]}:{secrets.token_urlsafe(6)}'
        return payload + ':' + self._mac(payload, discord_id)

    def execute(self, discord_id, interaction_id, button, now=None):
        supplied_now = now
        validated_at = supplied_now or utcnow()
        if (not isinstance(discord_id, str) or not SNOWFLAKE.fullmatch(discord_id)
                or not isinstance(interaction_id, str) or not SNOWFLAKE.fullmatch(interaction_id)
                or not isinstance(button, str) or validated_at.tzinfo is None or validated_at.utcoffset() is None):
            raise ButtonRefused('버튼 요청을 확인할 수 없습니다.')
        match = BUTTON.fullmatch(button)
        if not match:
            raise ButtonRefused('버튼 요청을 확인할 수 없습니다.')
        action, lease_text, deadline, expected_extensions, _, signature = match.groups()
        if not hmac.compare_digest(signature, self._mac(button.rsplit(':', 1)[0], discord_id)):
            raise ButtonRefused('버튼 요청을 확인할 수 없습니다.')
        if int(deadline) <= int(validated_at.timestamp()):
            raise ButtonRefused('만료된 버튼입니다.')
        with closing(self.store.connect()) as db:
            link = db.execute('SELECT owner_uid FROM discord_links WHERE discord_id=?', (discord_id,)).fetchone()
        try:
            member = bool(link) and self.membership.is_current_member(link['owner_uid']) is True
        except Exception:
            member = False
        if not member:
            raise ButtonRefused('현재 회원 자격을 확인할 수 없습니다.')
        uid, lease_id = link['owner_uid'], int(lease_text)
        with self.store.transaction() as db:
            current_link = db.execute('SELECT owner_uid FROM discord_links WHERE discord_id=?', (discord_id,)).fetchone()
            if not current_link or current_link['owner_uid'] != uid:
                raise ButtonRefused('연결된 계정이 변경되었습니다.')
            prior = db.execute('SELECT * FROM discord_interaction_receipts WHERE interaction_id=?', (interaction_id,)).fetchone()
            if prior:
                if prior['discord_id'] != discord_id or prior['lease_id'] != lease_id or prior['action'] != action:
                    raise ButtonRefused('이미 사용된 요청입니다.')
                return json.loads(prior['response'])
            now = supplied_now or utcnow()
            if int(deadline) <= int(now.timestamp()):
                raise ButtonRefused('만료된 버튼입니다.')
            row = db.execute('SELECT * FROM leases WHERE id=? AND owner_uid=?', (lease_id, uid)).fetchone()
            if not row or row['status'] != 'ready':
                raise ButtonRefused('현재 사용 중인 사용권이 아닙니다.')
            expires = datetime.fromisoformat(row['expires_at'])
            if expires <= now:
                raise ButtonRefused('이미 만료된 사용권입니다.')
            if action.startswith('extend'):
                unit = self.store.policy['leases']['extension_minutes']
                # Previously issued g2:extend buttons represent one unit.
                minutes = int(action[6:]) if action != 'extend' else unit
                units, remainder = divmod(minutes, unit)
                if remainder or units not in (1, 2, 4):
                    raise ButtonRefused('연장 정책이 변경되었습니다. 포털에서 다시 확인하세요.')
                try:
                    new_expiry = extend_ready_lease(db, row, self.store.policy, int(expected_extensions), now, units=units)
                except ValueError as exc:
                    raise ButtonRefused(str(exc)) from exc
                result = {'action': 'extend', 'lease_id': lease_id, 'expires_at': new_expiry, 'minutes': minutes}
            elif action == 'keep':
                try:
                    result = confirm_lease_active(db, row, self.store.policy, now)
                except ValueError as exc:
                    raise ButtonRefused(str(exc)) from exc
            else:
                db.execute("UPDATE leases SET status='draining', reason='released early' WHERE id=? AND status='ready'", (lease_id,))
                db.execute("INSERT INTO gpu_lease_events(lease_id, actor_uid, recorded_at, event) VALUES (?, ?, ?, 'release_requested')", (lease_id, uid, timestamp(now)))
                db.execute("UPDATE gpu_lease_activity SET warning_kind=NULL, return_at=NULL WHERE lease_id=?", (lease_id,))
                cancel_stale_idle_notices(db, lease_id, now)
                result = {'action': action, 'lease_id': lease_id, 'status': 'draining'}
            db.execute('INSERT INTO discord_interaction_receipts VALUES (?, ?, ?, ?, ?, ?)',
                       (interaction_id, discord_id, lease_id, action, json.dumps(result, sort_keys=True), timestamp(now)))
            return result
