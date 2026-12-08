"""Per-lease web access shared by the queue and both service gateways."""

import json
import re

from platform_auth import UID


def sharing_values(visibility, accounts):
    if visibility not in ("private", "members", "accounts", "public"):
        raise ValueError("공개 범위를 선택하세요.")
    if not isinstance(accounts, str) or len(accounts) > 1024:
        raise ValueError("계정 UID 입력을 확인하세요.")
    if visibility != "accounts":
        return visibility, "[]"
    uids = [uid for uid in re.split(r"[,\s]+", accounts.strip()) if uid]
    if not 1 <= len(uids) <= 8 or any(not UID.fullmatch(uid) for uid in uids):
        raise ValueError("공개할 계정의 사용자 UID를 1~8개 입력하세요.")
    return visibility, json.dumps(sorted(set(uids)))


def can_access(lease, principal, policy):
    visibility = lease["visibility"]
    if visibility == "public":
        return True
    if principal is None:
        return False
    member = bool(principal.groups.intersection(
        (policy["roles"]["member_group"], policy["roles"]["admin_group"])))
    if member and lease["owner_uid"] == principal.uid:
        return True
    if visibility == "members":
        return member
    return visibility == "accounts" and principal.uid in json.loads(lease["shared_uids"])
