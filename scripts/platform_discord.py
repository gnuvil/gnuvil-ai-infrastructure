"""Discord account linking and notification status labels."""
from contextlib import closing
from datetime import timedelta
import base64
import hashlib
import json
import re
import secrets
import sqlite3
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, ProxyHandler, build_opener

from platform_identity_lookup import NoRedirect
from platform_state import role, timestamp, utcnow

TOKEN = re.compile(r"[A-Za-z0-9_-]{40,128}\Z")
SNOWFLAKE = re.compile(r"[1-9][0-9]{5,24}\Z")
CODE = re.compile(r"[A-Za-z0-9_-]{1,512}\Z")


NOTICE_TEXT = {
    "shared_failed": "공용 작업의 실행 일정을 확인해 주세요",
    "reserved": "GPU 시간 지정 예약이 등록되었습니다",
    "reservation_early": "GPU가 일찍 반환되어 예약 전에 사용할 수 있습니다",
    "reservation_upcoming": "GPU 예약 시작이 임박했습니다",
    "reservation_delayed": "GPU 예약 시작이 지연되었습니다",
    "reservation_cancelled": "GPU 시간 지정 예약이 취소되었습니다",
    "reservation_failed": "예약 시간 내에 서비스를 준비하지 못했습니다",
    "queued": "GPU 사용권 요청이 대기열에 등록되었습니다",
    "starting": "GPU 작업을 시작합니다",
    "blocked": "GPU 작업이 차단되었습니다",
    "recovery_required": "GPU 작업 상태를 확인할 수 없어 운영진 확인이 필요합니다",
    "ready": "GPU 사용권이 준비되었습니다",
    "idle_warning": "GPU 사용권 미사용·유휴 상태를 확인해 주세요",
    "idle_final_warning": "GPU 사용권 자동 반환 5분 전 안내입니다",
    "extended": "GPU 사용권이 연장되었습니다",
    "expired": "GPU 사용권 시간이 만료되었습니다",
    "test": "Gnuvil AI Lab 테스트 알림입니다",
    "completed": "작업이 완료되었습니다",
    "failed": "작업이 실패했습니다",
    "registration_approved": "서비스 등록이 승인되었습니다",
    "registration_rejected": "서비스 등록이 거부되었습니다",
    "revision_approved": "서비스 변경이 승인되었습니다",
    "revision_rejected": "서비스 변경이 거부되었습니다",
    "deletion_approved": "서비스 삭제 요청이 승인되었습니다",
    "deletion_rejected": "서비스 삭제 요청이 거부되었습니다",
}


def notice_text(event, threshold=None):
    if event == "expiring" and threshold in (30, 10, 1):
        return f"GPU 사용권이 {threshold}분 이내에 만료됩니다"
    return NOTICE_TEXT.get(event, "GPU 사용권 만료 예정" if event == "expiring" else "Discord 알림")


def delivery_status(row):
    error = row["last_error"]
    if error == "delivery_abandoned":
        return "failed"
    if error in {"disabled", "stale"}:
        return "cancelled"
    if row["delivered_at"]:
        return "sent"
    return "retrying" if error else "pending"


def digest(value):
    return hashlib.sha256(value.encode('ascii')).hexdigest()


class DiscordUnavailable(Exception):
    pass


class DiscordOAuth:
    def __init__(self, client_id, client_secret, origin, *, opener=None):
        parts = urlsplit(origin)
        if (not isinstance(client_id, str) or not SNOWFLAKE.fullmatch(client_id)
                or not isinstance(client_secret, str) or not 16 <= len(client_secret) <= 256
                or not client_secret.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in client_secret)
                or parts.scheme != 'https' or not parts.hostname or parts.username or parts.password
                or parts.path or parts.query or parts.fragment):
            raise ValueError('Discord OAuth is not configured')
        self.client_id, self.client_secret = client_id, client_secret
        self.redirect_uri = origin + '/platform/discord/callback'
        self.opener = opener or build_opener(ProxyHandler({}), NoRedirect())

    def authorize_url(self, state, verifier):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
        return 'https://discord.com/oauth2/authorize?' + urlencode({'client_id': self.client_id,
            'response_type': 'code', 'scope': 'identify', 'redirect_uri': self.redirect_uri,
            'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256'})

    def _json(self, request):
        # Discord's edge may reject urllib's default User-Agent before OAuth reaches the API.
        request.add_header('User-Agent', 'DiscordBot (https://github.com/gnuvil/gnuvil-ai-infrastructure, 1.0)')
        try:
            with self.opener.open(request, timeout=1.5) as response:
                if response.status != 200:
                    raise DiscordUnavailable()
                body = response.read(16385)
            if len(body) > 16384:
                raise DiscordUnavailable()
            result = json.loads(body)
            if not isinstance(result, dict):
                raise DiscordUnavailable()
            return result
        except Exception as exc:
            raise DiscordUnavailable('Discord 요청을 완료할 수 없습니다.') from exc

    def identify(self, code, verifier):
        form = urlencode({'client_id': self.client_id, 'client_secret': self.client_secret,
                          'grant_type': 'authorization_code', 'code': code,
                          'redirect_uri': self.redirect_uri, 'code_verifier': verifier}).encode('ascii')
        response = self._json(Request('https://discord.com/api/v10/oauth2/token', data=form,
            headers={'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'}))
        token = response.get('access_token')
        if (not isinstance(response.get('token_type'), str) or response['token_type'].lower() != 'bearer' or not isinstance(token, str)
                or not 1 <= len(token) <= 2048 or not token.isascii()
                or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            raise DiscordUnavailable('Discord 인증을 확인할 수 없습니다.')
        user = self._json(Request('https://discord.com/api/v10/users/@me',
            headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json'}))
        return user.get('id'), user.get('username')


class DiscordLinks:
    def __init__(self, store, oauth):
        self.store, self.oauth = store, oauth

    @staticmethod
    def _cancel_pending_notices(db, uid):
        db.execute("""UPDATE discord_outbox SET delivered_at=?, last_error='disabled'
                      WHERE owner_uid=? AND delivered_at IS NULL""", (timestamp(utcnow()), uid))

    def status(self, principal):
        role(principal, self.store.policy)
        with closing(self.store.connect()) as db:
            row = db.execute('SELECT discord_id, username, linked_at FROM discord_links WHERE owner_uid=?', (principal.uid,)).fetchone()
        return dict(row) if row else None

    def begin(self, principal):
        role(principal, self.store.policy)
        if not self.oauth:
            raise DiscordUnavailable('Discord 계정 연결이 설정되지 않았습니다.')
        state, browser, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        now = utcnow()
        with self.store.transaction() as db:
            db.execute('DELETE FROM discord_oauth_states WHERE expires_at<=? OR owner_uid=?', (timestamp(now), principal.uid))
            db.execute('INSERT INTO discord_oauth_states(state_hash, browser_hash, owner_uid, verifier, expires_at) VALUES (?, ?, ?, ?, ?)',
                       (digest(state), digest(browser), principal.uid, verifier, timestamp(now + timedelta(minutes=10))))
        return {'url': self.oauth.authorize_url(state, verifier), 'browser': browser}

    def finish(self, principal, state, browser, code, issuer):
        role(principal, self.store.policy)
        if not self.oauth:
            raise DiscordUnavailable('Discord 계정 연결이 설정되지 않았습니다.')
        if (not isinstance(state, str) or not TOKEN.fullmatch(state) or not isinstance(browser, str)
                or not TOKEN.fullmatch(browser) or not isinstance(code, str) or not CODE.fullmatch(code)
                or issuer != 'https://discord.com'):
            raise ValueError('Discord 인증 요청을 확인할 수 없습니다.')
        with self.store.transaction() as db:
            row = db.execute('SELECT * FROM discord_oauth_states WHERE state_hash=? AND browser_hash=? AND owner_uid=? AND expires_at>? AND used=0',
                             (digest(state), digest(browser), principal.uid, timestamp(utcnow()))).fetchone()
            if not row:
                raise ValueError('Discord 인증 요청이 만료되었거나 일치하지 않습니다.')
            db.execute('UPDATE discord_oauth_states SET used=1 WHERE state_hash=?', (digest(state),))
            verifier = row['verifier']
        discord_id, username = self.oauth.identify(code, verifier)
        if (not isinstance(discord_id, str) or not SNOWFLAKE.fullmatch(discord_id)
                or not isinstance(username, str) or not 1 <= len(username) <= 100
                or any(ord(c) < 32 or ord(c) == 127 for c in username)):
            raise DiscordUnavailable('Discord 사용자 정보를 확인할 수 없습니다.')
        try:
            with self.store.transaction() as db:
                pending = db.execute('DELETE FROM discord_oauth_states WHERE state_hash=? AND browser_hash=? AND owner_uid=? AND used=1 AND expires_at>?',
                                     (digest(state), digest(browser), principal.uid, timestamp(utcnow())))
                if pending.rowcount != 1:
                    raise ValueError('Discord 연결 요청이 취소되었거나 만료되었습니다.')
                previous = db.execute("SELECT discord_id FROM discord_links WHERE owner_uid=?", (principal.uid,)).fetchone()
                if previous and previous["discord_id"] != discord_id:
                    self._cancel_pending_notices(db, principal.uid)
                db.execute('''INSERT INTO discord_links(owner_uid, discord_id, username, linked_at) VALUES (?, ?, ?, ?)
                              ON CONFLICT(owner_uid) DO UPDATE SET discord_id=excluded.discord_id,
                              username=excluded.username, linked_at=excluded.linked_at''',
                           (principal.uid, discord_id, username, timestamp(utcnow())))
        except sqlite3.IntegrityError as exc:
            raise ValueError('이미 다른 계정에 연결된 Discord 사용자입니다.') from exc

    def unlink(self, principal):
        role(principal, self.store.policy)
        with self.store.transaction() as db:
            db.execute('DELETE FROM discord_oauth_states WHERE owner_uid=?', (principal.uid,))
            db.execute('DELETE FROM discord_links WHERE owner_uid=?', (principal.uid,))
            self._cancel_pending_notices(db, principal.uid)
