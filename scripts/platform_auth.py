"""Validate Authentik identity assertions from the explicitly trusted proxy.

The upstream must overwrite every identity header and the private token on every
request. A token alone cannot make client-supplied identity headers trustworthy.
"""

import hmac
import re

from platform_state import Principal, role

UID = re.compile(r"[A-Za-z0-9._:@-]{1,256}\Z")


def authenticate(assertion, secret, policy, *, gateway=False):
    if not isinstance(assertion, dict) or set(assertion) != {"token", "uid", "groups"}:
        raise PermissionError("인증 정보가 올바르지 않습니다.")
    token, uid, groups = (assertion[name] for name in ("token", "uid", "groups"))
    if (not isinstance(secret, str) or len(secret) < 32 or not secret.isascii()
            or not isinstance(token, str) or not token.isascii()
            or not hmac.compare_digest(token, secret)
            or not isinstance(uid, str)
            or not isinstance(groups, str) or len(groups) > 4096):
        raise PermissionError("인증 정보가 올바르지 않습니다.")
    if gateway and uid == groups == "":
        return None
    if not UID.fullmatch(uid):
        raise PermissionError("인증 정보가 올바르지 않습니다.")
    group_list = groups.split("|") if groups or not gateway else []
    if (len(group_list) > 128 or any(not item or len(item) > 256
            or any(ord(char) < 32 or ord(char) == 127 for char in item) for item in group_list)):
        raise PermissionError("인증 정보가 올바르지 않습니다.")
    principal = Principal(uid, frozenset(group_list))
    if not gateway:
        role(principal, policy)
    return principal
