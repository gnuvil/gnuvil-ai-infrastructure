"""Fail-closed Authentik membership lookup for background job dispatch."""

import json
import os
from pathlib import Path
import stat
import re
from urllib.parse import urlencode, urlsplit
import urllib.request


def read_api_token(path=Path("/etc/gnuvil-ai/authentik-api-token")):
    """Read a small private regular file, never a symlink or shared file."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError("identity token file must be private")
        raw = os.read(fd, 4097)
        if len(raw) > 4096:
            raise ValueError("identity token file too large")
        return raw.decode("ascii").rstrip("\n")
    finally:
        os.close(fd)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("identity redirects are forbidden")


class AuthentikMembership:
    """Queries fixed Authentik API pages; never caches permission decisions."""

    def __init__(self, origin, token, policy, *, opener=None, max_pages=10):
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment):
            raise ValueError("Authentik API origin must be an HTTPS origin")
        if not isinstance(token, str) or len(token) < 32 or not token.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in token):
            raise ValueError("A protected Authentik API token is required")
        self.origin = origin.rstrip("/")
        self.token = token
        self.groups = {policy["roles"]["member_group"], policy["roles"]["admin_group"]}
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        self.max_pages = max_pages

    def is_current_member(self, uid):
        if not isinstance(uid, str) or not re.fullmatch(r"[a-f0-9]{64}", uid):
            return False
        matches = []
        try:
            for page in range(1, self.max_pages + 1):
                query = urlencode({"page": page, "page_size": 100, "include_groups": "true", "include_roles": "false", "ordering": "username"})
                request = urllib.request.Request(self.origin + "/api/v3/core/users/?" + query,
                                                 headers={"Authorization": "Bearer " + self.token, "Accept": "application/json"})
                with self.opener.open(request, timeout=3) as response:
                    if response.status != 200:
                        return False
                    body = response.read(1048577)
                if len(body) > 1048576:
                    return False
                data = json.loads(body)
                results = data["results"]
                pagination = data["pagination"]
                if not isinstance(results, list) or len(results) > 100 or not isinstance(pagination, dict):
                    return False
                total_pages = pagination.get("total_pages")
                current = pagination.get("current")
                if type(total_pages) is not int or type(current) is not int or current != page or total_pages < page or total_pages > self.max_pages:
                    return False
                for user in results:
                    if not isinstance(user, dict):
                        return False
                    if user.get("uid") == uid:
                        matches.append(user)
                if page == total_pages:
                    break
            else:
                return False
            if len(matches) != 1 or matches[0].get("is_active") is not True:
                return False
            groups = matches[0].get("groups_obj")
            if not isinstance(groups, list) or any(not isinstance(group, dict) or not isinstance(group.get("name"), str) for group in groups):
                return False
            return bool(self.groups.intersection(group["name"] for group in groups))
        except Exception:
            return False
