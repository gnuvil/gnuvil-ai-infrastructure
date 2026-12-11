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
    from platform_discord_control import ButtonRefused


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
        reply = self.handler.process(interaction)
        self.assertIn('반환', reply['embeds'][0]['title'])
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
        reply = self.handler.process(self.handler.verify(*self.signed(self.value)))
        self.assertNotIn('private', json.dumps(reply, ensure_ascii=False))
        self.assertIn('잠시 후', reply['embeds'][0]['description'])

    def test_extension_reply_shows_the_new_end_time_and_refusals_say_why(self):
        interaction = self.handler.verify(*self.signed(self.value))
        self.controls.execute.return_value = {'action': 'extend', 'expires_at': '2027-01-15T08:30:00+00:00'}
        embed = self.handler.process(interaction)['embeds'][0]
        self.assertIn('연장', embed['title'])
        self.assertIn('<t:1800001800:t>', embed['fields'][0]['value'])
        self.controls.execute.side_effect = ButtonRefused('다른 사용자가 대기 중이어서 연장할 수 없습니다. 작업을 마치면 반납해 주세요.')
        embed = self.handler.process(interaction)['embeds'][0]
        self.assertIn('처리할 수 없습니다', embed['title'])
        self.assertIn('대기 중이어서 연장할 수 없습니다', embed['description'])
