"""Decode an identity only when a trusted proxy supplies its separate secret."""

import hmac
from pathlib import Path
from urllib.parse import unquote_to_bytes


def read_identity_token(path):
    try:
        return Path(path).read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def _decode_identity_value(raw, encoding, asgi):
    if len(raw) > 768 or encoding not in {"raw", "percent"}:
        raise ValueError("invalid identity header")
    if encoding == "percent" and any(raw[i] == "%" and (i + 2 >= len(raw) or
            any(c not in "0123456789abcdefABCDEF" for c in raw[i + 1:i + 3]))
            for i in range(len(raw))):
        raise ValueError("invalid percent-encoded identity header")
    # ASGI exposes raw header bytes as latin-1; aiohttp decodes UTF-8.
    raw_bytes = raw.encode("latin-1" if asgi else "utf-8", errors="strict")
    value = (unquote_to_bytes(raw_bytes) if encoding == "percent" else raw_bytes).decode("utf-8", errors="strict")
    if len(value) > 256 or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        raise ValueError("invalid identity value")
    return value


def proxy_profile_field(headers, field, encoding="raw"):
    """Read an optional display field after the caller has authenticated the proxy."""
    values = headers.getlist("x-authentik-" + field)
    if len(values) != 1:
        return ""
    try:
        return _decode_identity_value(values[0], encoding, asgi=True).strip()
    except (UnicodeError, ValueError):
        return ""


def extract_identity(headers, token, encoding="raw", allow_forwarded=False):
    names = ("x-identity-token", "x-authentik-uid", "x-authentik-name", "x-authentik-username")
    getter = getattr(headers, "getlist", None)
    values = {name: getter(name) if getter else headers.getall(name, []) for name in names}
    if any(len(items) > 1 for items in values.values()):
        return None
    supplied = values[names[0]][0] if values[names[0]] else ""
    try:
        if token:
            if len(token) < 32 or len(supplied) > 512 or not hmac.compare_digest(supplied.encode("ascii"), token.encode("ascii")):
                return None
        elif not allow_forwarded:
            return None
        uid, name, username = (
            _decode_identity_value(values[header][0] if values[header] else "", encoding, asgi=bool(getter))
            for header in names[1:]
        )
        if not uid or len(uid) > 80 or not uid.isascii() or not (name or username):
            return None
        return {"uid": uid, "name": name or username, "username": username}
    except (UnicodeError, ValueError):
        return None
