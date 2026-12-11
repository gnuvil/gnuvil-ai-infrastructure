"""Authentik current-membership lookup using an isolated HTTP test double."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from test_platform_state import POLICY
from platform_identity_lookup import AuthentikMembership, read_api_token

UID = 'a' * 64
TOKEN = 't' * 48


class Response:
    status = 200
    def __init__(self, value): self.value = value
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self, limit): return json.dumps(self.value).encode()


class Opener:
    def __init__(self, pages): self.pages, self.requests = list(pages), []
    def open(self, request, timeout):
        self.requests.append((request, timeout))
        item = self.pages.pop(0)
        if isinstance(item, Exception): raise item
        return Response(item)


def page(number, total, users):
    return {'pagination': {'current': number, 'total_pages': total}, 'results': users}


def user(uid=UID, active=True, groups=('gnuvil-members',)):
    return {'uid': uid, 'is_active': active, 'groups_obj': [{'name': group} for group in groups]}


class MembershipTests(unittest.TestCase):
    def lookup(self, pages, uid=UID):
        opener = Opener(pages)
        checker = AuthentikMembership('https://auth.example.org', TOKEN, POLICY, opener=opener)
        return checker.is_current_member(uid), opener

    def test_current_member_and_admin_and_pagination(self):
        for group in ('gnuvil-members', 'gnuvil-admins'):
            valid, opener = self.lookup([page(1, 2, []), page(2, 2, [user(groups=(group,))])])
            self.assertTrue(valid)
            self.assertEqual(len(opener.requests), 2)
            self.assertEqual(opener.requests[0][0].get_header('Authorization'), 'Bearer ' + TOKEN)
            self.assertTrue(opener.requests[1][0].full_url.startswith('https://auth.example.org/api/v3/core/users/?'))

    def test_disabled_wrong_groups_duplicates_and_failures_deny(self):
        cases = ([page(1, 1, [user(active=False)])], [page(1, 1, [user(groups=('gnuvil-members-extra',))])],
                 [page(1, 1, [user(), user()])], [page(1, 1, [user(groups=())])], [OSError('offline')],
                 [page(1, 11, [user()])], [page(2, 2, [user()])])
        for pages in cases:
            with self.subTest(pages=pages): self.assertFalse(self.lookup(pages)[0])

    def test_token_file_must_be_private_and_not_a_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'token'
            path.write_text(TOKEN + '\n')
            path.chmod(0o600)
            self.assertEqual(read_api_token(path), TOKEN)
            path.chmod(0o640)
            with self.assertRaises(ValueError): read_api_token(path)
            path.chmod(0o600)
            link = Path(directory) / 'link'
            os.symlink(path, link)
            with self.assertRaises(OSError): read_api_token(link)

    def test_origin_and_token_must_be_safe(self):
        for origin in ('http://example.org', 'https://user@example.org', 'https://example.org/path', 'https://example.org?q=x'):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                AuthentikMembership(origin, TOKEN, POLICY)
        with self.assertRaises(ValueError): AuthentikMembership('https://example.org', 'short', POLICY)
        self.assertFalse(self.lookup([page(1, 1, [user()])], uid='x')[0])


if __name__ == '__main__': unittest.main()
