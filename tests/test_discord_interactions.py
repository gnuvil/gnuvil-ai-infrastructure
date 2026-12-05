"""Real Ed25519 signatures, with simulated Discord and lease controller."""
import importlib.util
from pathlib import Path
import sys
import json
import unittest
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

HAS_CRYPTO = importlib.util.find_spec('cryptography') is not None
if HAS_CRYPTO:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from discord_interactions import InteractionHandler, InvalidInteraction


@unittest.skipUnless(HAS_CRYPTO, 'cryptography is required for Discord interactions')
class InteractionTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        public = self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
        self.controls = Mock()
        self.handler = InteractionHandler(public, '123456789012345678', self.controls, clock=lambda: 1800000000)
        self.value = {'type': 3, 'application_id': '123456789012345678', 'id': '234567890123456789',
                      'token': 'abc.def', 'user': {'id': '345678901234567890'},
                      'data': {'component_type': 2, 'custom_id': 'signed-button'}}

    def signed(self, value, stamp='1800000000'):
        body = json.dumps(value).encode()
        return body, self.key.sign(stamp.encode() + body).hex(), stamp

    def test_signature_and_component_forward_only_verified_identity(self):
        interaction = self.handler.verify(*self.signed(self.value))
        self.controls.execute.return_value = {'action': 'release'}
        self.assertIn('반환', self.handler.process(interaction))
        self.controls.execute.assert_called_once_with('345678901234567890', '234567890123456789', 'signed-button')

    def test_rejects_forged_expired_wrong_application_and_guild(self):
        body, signature, stamp = self.signed(self.value)
        for args in [(body + b' ', signature, stamp), self.signed(self.value, '1799990000'),
                     self.signed({**self.value, 'application_id': '999999999999999999'}),
                     self.signed({**self.value, 'guild_id': '555555555555555555'})]:
            with self.subTest(args=args), self.assertRaises(InvalidInteraction): self.handler.verify(*args)
        self.controls.execute.assert_not_called()

    def test_ping_and_failure_are_safe(self):
        self.assertEqual(self.handler.verify(*self.signed({'type': 1})), {'type': 'ping'})
        self.controls.execute.side_effect = RuntimeError('private secret')
        self.assertNotIn('private', self.handler.process(self.handler.verify(*self.signed(self.value))))
