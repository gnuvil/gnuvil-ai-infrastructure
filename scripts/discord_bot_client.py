"""Discord DM transport for the separate bot; no network calls until invoked."""
import json
from math import isfinite
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from platform_discord import SNOWFLAKE
from platform_identity_lookup import NoRedirect

INTERACTION_TOKEN = re.compile(r'[A-Za-z0-9._-]{1,256}\Z')


class DeliveryError(Exception):
    """Delivery failed; callers may schedule a retry without logging secrets."""


class DeliveryRateLimited(DeliveryError):
    def __init__(self, retry_after, global_limit=False):
        super().__init__("Discord rate limit")
        self.retry_after = retry_after
        self.global_limit = global_limit


def _read_rate_limit(response):
    headers = response.headers or {}
    with response:
        try:
            body = response.read(16385)
            data = json.loads(body) if len(body) <= 16384 else {}
        except (OSError, ValueError):
            data = {}
    data = data if isinstance(data, dict) else {}
    delays = []
    for value in (headers.get("Retry-After"), data.get("retry_after")):
        if isinstance(value, bool):
            continue
        try:
            seconds = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if isfinite(seconds) and seconds >= 0:
            delays.append(seconds)
    global_limit = (headers.get("X-RateLimit-Scope") == "global"
                    or headers.get("X-RateLimit-Global") == "true" or data.get("global") is True)
    return DeliveryRateLimited(max(delays, default=0), global_limit)


def _embeds(embeds):
    """Discord allows 10 embeds and 6000 characters of embed text per message."""
    if not isinstance(embeds, (tuple, list)) or not 1 <= len(embeds) <= 3:
        raise ValueError('Invalid Discord embed')
    text = 0
    for embed in embeds:
        if not isinstance(embed, dict) or set(embed) - {'title', 'description', 'color', 'fields', 'footer', 'timestamp'}:
            raise ValueError('Invalid Discord embed')
        parts = [embed.get('title', ''), embed.get('description', ''), (embed.get('footer') or {}).get('text', '')]
        for field in embed.get('fields', ()):
            parts += [field['name'], field['value']]
        if (not all(isinstance(part, str) for part in parts) or len(embed.get('fields', ())) > 25
                or len(embed.get('title', '')) > 256 or len(embed.get('description', '')) > 4096
                or type(embed.get('color', 0)) is not int):
            raise ValueError('Invalid Discord embed')
        text += sum(map(len, parts))
    if text > 6000:
        raise ValueError('Discord embed is too long')
    return list(embeds)


def _row(buttons):
    """One action row. Link buttons carry an HTTPS URL; the others carry a signed custom_id."""
    if not isinstance(buttons, (tuple, list)) or len(buttons) > 5:
        raise ValueError('Invalid Discord button')
    row = []
    for button in buttons:
        if (not isinstance(button, dict) or not isinstance(button.get('label'), str)
                or not 1 <= len(button['label']) <= 80):
            raise ValueError('Invalid Discord button')
        if set(button) == {'label', 'url'}:
            parts = urlsplit(button['url']) if isinstance(button['url'], str) and len(button['url']) <= 512 else None
            if (not parts or parts.scheme != 'https' or not parts.hostname or parts.username
                    or parts.password
                    or (parts.fragment and (parts.path != '/platform/queue'
                        or parts.fragment not in {'gpu-reservations', 'gpu-request'}))):
                raise ValueError('Invalid Discord button')
            row.append({'type': 2, 'style': 5, **button})
        elif set(button) in ({'label', 'custom_id'}, {'label', 'custom_id', 'style'}):
            if (not isinstance(button['custom_id'], str) or not 1 <= len(button['custom_id']) <= 100
                    or button.get('style', 2) not in (1, 2, 3, 4)):
                raise ValueError('Invalid Discord button')
            row.append({'type': 2, 'style': 2, **button})
        else:
            raise ValueError('Invalid Discord button')
    return [{'type': 1, 'components': row}] if row else []


class DiscordBotClient:
    def __init__(self, token, *, opener=None):
        if (not isinstance(token, str) or not 20 <= len(token) <= 256 or not token.isascii()
                or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            raise ValueError('Invalid Discord bot token')
        self._token = token
        self._opener = opener or build_opener(ProxyHandler({}), NoRedirect())

    def _post(self, path, payload):
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        request = Request('https://discord.com/api/v10' + path, data=data, headers={
            'Authorization': 'Bot ' + self._token, 'Content-Type': 'application/json',
            'Accept': 'application/json', 'User-Agent': 'Gnuvil-AI-Lab/1.0'})
        try:
            with self._opener.open(request, timeout=5) as response:
                if response.status not in (200, 201):
                    raise DeliveryError('Discord request failed')
                raw = response.read(16385)
            if len(raw) > 16384:
                raise DeliveryError('Discord response too large')
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise DeliveryError('Invalid Discord response')
            return value
        except HTTPError as exc:
            if exc.code == 429:
                raise _read_rate_limit(exc) from None
            exc.close()
            raise DeliveryError('Discord request failed') from None
        except Exception as exc:
            raise DeliveryError('Discord request failed') from exc

    def send_dm(self, discord_id, content=None, *, embeds=(), buttons=(), nonce=None):
        if (not isinstance(discord_id, str) or not SNOWFLAKE.fullmatch(discord_id)
                or not (content is None or isinstance(content, str) and 1 <= len(content) <= 2000)
                or not (content or embeds)):
            raise ValueError('Invalid Discord message')
        message = {'allowed_mentions': {'parse': []}, 'components': _row(buttons)}
        if nonce is not None:
            if not isinstance(nonce, str) or not 1 <= len(nonce) <= 25:
                raise ValueError('Invalid Discord message nonce')
            message.update(nonce=nonce, enforce_nonce=True)
        if content:
            message['content'] = content
        if embeds:
            message['embeds'] = _embeds(embeds)
        channel = self._post('/users/@me/channels', {'recipient_id': discord_id}).get('id')
        if not isinstance(channel, str) or not SNOWFLAKE.fullmatch(channel):
            raise DeliveryError('Invalid Discord channel')
        result = self._post('/channels/' + channel + '/messages', message)
        message_id = result.get('id')
        if not isinstance(message_id, str) or not SNOWFLAKE.fullmatch(message_id):
            raise DeliveryError('Invalid Discord message response')
        return message_id

    def edit_interaction(self, application_id, interaction_token, content=None, *, embeds=()):
        """Complete a deferred response using only validated Discord identifiers."""
        if (not isinstance(application_id, str) or not SNOWFLAKE.fullmatch(application_id)
                or not isinstance(interaction_token, str) or not INTERACTION_TOKEN.fullmatch(interaction_token)
                or not (content is None or isinstance(content, str) and 1 <= len(content) <= 2000)
                or not (content or embeds)):
            raise ValueError('Invalid interaction response')
        message = {'allowed_mentions': {'parse': []}}
        if content:
            message['content'] = content
        if embeds:
            message['embeds'] = _embeds(embeds)
        payload = json.dumps(message, ensure_ascii=False).encode('utf-8')
        request = Request('https://discord.com/api/v10/webhooks/' + application_id + '/' + interaction_token + '/messages/@original',
                          data=payload, method='PATCH', headers={'Content-Type': 'application/json', 'User-Agent': 'Gnuvil-AI-Lab/1.0'})
        try:
            with self._opener.open(request, timeout=5) as response:
                if response.status != 200:
                    raise DeliveryError('Discord response failed')
                if len(response.read(16385)) > 16384:
                    raise DeliveryError('Discord response too large')
        except Exception as exc:
            raise DeliveryError('Discord response failed') from exc
