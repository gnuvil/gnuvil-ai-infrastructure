"""Discord transport tests with no network or bot account."""
import json
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from discord_bot_client import DiscordBotClient, DeliveryError


class Response:
    status = 200
    def __init__(self, body): self.body = body
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def read(self, size): return self.body[:size]


class Opener:
    def __init__(self): self.calls = []
    def open(self, request, timeout):
        self.calls.append((request, timeout))
        return Response(json.dumps({'id': '123456789012345678'}).encode())


class DiscordBotClientTests(unittest.TestCase):
    def test_dm_uses_fixed_endpoints_and_disables_mentions(self):
        opener = Opener()
        bot = DiscordBotClient('x' * 30, opener=opener)
        self.assertEqual(bot.send_dm('123456789012345678', '작업 준비', buttons=[{'label': '반환', 'custom_id': 'signed'}]), '123456789012345678')
        self.assertEqual([r.full_url for r, _ in opener.calls], ['https://discord.com/api/v10/users/@me/channels', 'https://discord.com/api/v10/channels/123456789012345678/messages'])
        payload = json.loads(opener.calls[1][0].data)
        self.assertEqual(payload['allowed_mentions'], {'parse': []})
        self.assertEqual(payload['components'][0]['components'][0]['custom_id'], 'signed')

    def test_invalid_input_and_failure_are_safe(self):
        opener = Opener()
        bot = DiscordBotClient('x' * 30, opener=opener)
        with self.assertRaises(ValueError): bot.send_dm('../unsafe', 'hello')
        self.assertEqual(opener.calls, [])
        class Broken:
            def open(self, *args, **kwargs): raise RuntimeError('secret failure')
        with self.assertRaises(DeliveryError) as error:
            DiscordBotClient('x' * 30, opener=Broken()).send_dm('123456789012345678', 'hello')
        self.assertNotIn('secret', str(error.exception))
