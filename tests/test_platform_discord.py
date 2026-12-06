"""OAuth account-link tests with a simulated Discord identity provider."""
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

from platform_discord import DiscordLinks, DiscordOAuth, DiscordUnavailable
from platform_state import Store
from test_platform_state import POLICY, MEMBER, OTHER


class FakeOAuth:
    def authorize_url(self, state, verifier):
        self.verifier = verifier
        return 'https://discord.com/oauth2/authorize?state=' + state

    def identify(self, code, verifier):
        assert verifier == self.verifier
        return '123456789012345678', 'sample-user'


class DiscordLinkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'state.db', POLICY)
        self.oauth = FakeOAuth()
        self.links = DiscordLinks(self.store, self.oauth)

    def begin(self, principal=MEMBER):
        result = self.links.begin(principal)
        return parse_qs(urlsplit(result['url']).query)['state'][0], result['browser']

    def finish(self, principal, state, browser):
        return self.links.finish(principal, state, browser, 'validcode', 'https://discord.com')

    def test_link_replay_and_unlink(self):
        state, browser = self.begin()
        with self.assertRaises(ValueError): self.finish(OTHER, state, browser)
        with self.assertRaises(ValueError): self.finish(MEMBER, state, 'x' * 43)
        self.finish(MEMBER, state, browser)
        self.assertEqual(self.links.status(MEMBER)['discord_id'], '123456789012345678')
        self.assertIsNone(self.links.status(OTHER))
        with self.assertRaises(ValueError): self.finish(MEMBER, state, browser)
        self.links.unlink(MEMBER)
        self.assertIsNone(self.links.status(MEMBER))

    def test_unique_identity_and_expiry(self):
        self.finish(MEMBER, *self.begin())
        state, browser = self.begin(OTHER)
        with self.assertRaises(ValueError): self.finish(OTHER, state, browser)
        state, browser = self.begin(OTHER)
        with self.store.transaction() as db:
            db.execute("UPDATE discord_oauth_states SET expires_at='2000-01-01T00:00:00+00:00'")
        with self.assertRaises(ValueError): self.finish(OTHER, state, browser)

    def test_unlink_during_exchange_prevents_late_relink(self):
        state, browser = self.begin()
        def identify(*_):
            self.links.unlink(MEMBER)
            return '123456789012345678', 'sample-user'
        self.oauth.identify = identify
        with self.assertRaises(ValueError): self.finish(MEMBER, state, browser)
        self.assertIsNone(self.links.status(MEMBER))

    def test_unconfigured_and_invalid_issuer_fail_closed(self):
        with self.assertRaises(DiscordUnavailable): DiscordLinks(self.store, None).begin(MEMBER)
        state, browser = self.begin()
        with self.assertRaises(ValueError): self.links.finish(MEMBER, state, browser, 'validcode', 'https://evil.example')
        self.finish(MEMBER, state, browser)

    def test_pkce_and_fixed_endpoints_without_persisting_tokens(self):
        calls = []
        class Response:
            status = 200
            def __init__(self, body): self.body = body
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self, _): return self.body
        class Opener:
            def open(self, request, timeout):
                calls.append((request, timeout))
                return Response(b'{"access_token":"secret-token","token_type":"Bearer"}' if len(calls) == 1 else b'{"id":"123456789012345678","username":"sample"}')
        oauth = DiscordOAuth('123456789012345678', 'secret-value-123456', 'https://ai.example', opener=Opener())
        links = DiscordLinks(self.store, oauth)
        started = links.begin(MEMBER)
        query = parse_qs(urlsplit(started['url']).query)
        self.assertEqual(query['scope'], ['identify'])
        self.assertEqual(query['code_challenge_method'], ['S256'])
        links.finish(MEMBER, query['state'][0], started['browser'], 'validcode', 'https://discord.com')
        self.assertEqual([r.full_url for r, _ in calls], ['https://discord.com/api/v10/oauth2/token', 'https://discord.com/api/v10/users/@me'])
        for request, _ in calls:
            self.assertTrue(request.get_header('User-agent').startswith('DiscordBot '))
        with self.store.connect() as db:
            self.assertNotIn('secret-token', '\n'.join(db.iterdump()))

if __name__ == '__main__': unittest.main()
