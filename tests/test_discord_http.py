"""Exercise signed Discord HTTP interactions against a loopback server."""
import importlib.util
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

HAS_CRYPTO = importlib.util.find_spec('cryptography') is not None
if HAS_CRYPTO:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from discord_bot_client import DiscordBotClient
    from discord_http import InteractionServer
    from discord_interactions import InteractionHandler


@unittest.skipUnless(HAS_CRYPTO, 'cryptography is required')
class InteractionHttpTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        public = self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
        self.controls, self.client = Mock(), Mock()
        self.verifier = InteractionHandler(public, '123456789012345678', self.controls)
        self.server = InteractionServer(('127.0.0.1', 0), self.verifier, self.client)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = 'http://127.0.0.1:%d/discord/interactions' % self.server.server_port

    def send(self, value, tamper=False):
        stamp = str(int(time.time()))
        body = json.dumps(value).encode()
        signature = self.key.sign(stamp.encode() + body).hex()
        if tamper: body += b' '
        req = Request(self.url, data=body, headers={'X-Signature-Ed25519': signature, 'X-Signature-Timestamp': stamp})
        with urlopen(req, timeout=2) as response: return json.load(response)

    def test_ping_signed_request_and_bad_signature(self):
        self.assertEqual(self.send({'type': 1}), {'type': 1})
        with self.assertRaises(HTTPError) as error: self.send({'type': 1}, tamper=True)
        self.assertEqual(error.exception.code, 401)
        self.controls.execute.assert_not_called()

    def test_response_patch_targets_fixed_discord_webhook(self):
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self, n): return b'{}'
        opener = Mock()
        opener.open.return_value = Response()
        DiscordBotClient('x' * 30, opener=opener).edit_interaction('123456789012345678', 'valid.token', '완료')
        request = opener.open.call_args.args[0]
        self.assertEqual(request.method, 'PATCH')
        self.assertEqual(request.full_url, 'https://discord.com/api/v10/webhooks/123456789012345678/valid.token/messages/@original')
        self.assertIsNone(request.get_header('Authorization'))

    def test_ack_precedes_slow_membership_and_followup(self):
        unblock, completed = threading.Event(), threading.Event()
        def action(*args):
            unblock.wait(1)
            return {'action': 'extend', 'expires_at': '2026-01-01T01:30:00+00:00'}
        def respond(*args, **kwargs): completed.set()
        self.controls.execute.side_effect = action
        self.client.edit_interaction.side_effect = respond
        self.addCleanup(unblock.set)
        body = {'type': 3, 'application_id': '123456789012345678', 'id': '234567890123456789',
                'token': 'abc.def', 'user': {'id': '345678901234567890'},
                'data': {'component_type': 2, 'custom_id': 'signed-button'}}
        self.assertEqual(self.send(body), {'type': 5, 'data': {'flags': 64}})
        self.assertFalse(completed.is_set())
        unblock.set()
        self.assertTrue(completed.wait(2))
        self.client.edit_interaction.assert_called_once()
        args, kwargs = self.client.edit_interaction.call_args
        self.assertEqual(args, ('123456789012345678', 'abc.def'))
        self.assertIn('연장', kwargs['embeds'][0]['title'])
