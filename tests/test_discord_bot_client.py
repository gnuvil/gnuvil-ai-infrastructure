"""Discord transport tests with no network or bot account."""
from io import BytesIO
import json
import unittest
from pathlib import Path
import sys
from urllib.error import HTTPError
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from discord_bot_client import DiscordBotClient, DeliveryError, DeliveryRateLimited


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

    def test_reservation_links_pass_button_validation(self):
        opener = Opener()
        bot = DiscordBotClient('x' * 30, opener=opener)
        for suffix in ('#gpu-reservations', '?service=builtin%3Astudio#gpu-request'):
            url = 'https://ai.gnuvil.org/platform/queue' + suffix
            bot.send_dm('123456789012345678', '예약', buttons=[{'label': '보기', 'url': url}])
            self.assertEqual(json.loads(opener.calls[-1][0].data)['components'][0]['components'][0]['url'], url)

    def test_dm_enforces_nonce_on_message_creation(self):
        opener = Opener()
        bot = DiscordBotClient('x' * 30, opener=opener)
        bot.send_dm('123456789012345678', 'GPU 작업을 시작합니다', nonce='same-delivery')
        channel_payload = json.loads(opener.calls[0][0].data)
        message_payload = json.loads(opener.calls[1][0].data)
        self.assertNotIn('nonce', channel_payload)
        self.assertEqual(message_payload['nonce'], 'same-delivery')
        self.assertIs(message_payload['enforce_nonce'], True)

    def test_rate_limit_reads_retry_delay_and_scope_without_exposing_body(self):
        class Limited:
            def open(self, request, timeout):
                body = b'{"retry_after": 65.5, "global": true, "message": "private detail"}'
                raise HTTPError(request.full_url, 429, "rate limited", {"Retry-After": "65"}, BytesIO(body))

        bot = DiscordBotClient("x" * 30, opener=Limited())
        with self.assertRaises(DeliveryRateLimited) as error:
            bot.send_dm("123456789012345678", "hello")
        self.assertEqual(error.exception.retry_after, 65.5)
        self.assertTrue(error.exception.global_limit)
        self.assertNotIn("private detail", str(error.exception))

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

    def test_embed_with_link_and_signed_buttons_is_sent_without_content(self):
        opener = Opener()
        bot = DiscordBotClient('x' * 30, opener=opener)
        embed = {'title': '✅ GPU 사용권이 준비되었습니다', 'color': 0x22C55E, 'footer': {'text': 'Gnuvil AI Lab'},
                 'fields': [{'name': '서비스', 'value': 'llama.cpp', 'inline': True}]}
        bot.send_dm('123456789012345678', embeds=[embed], buttons=[
            {'label': 'ai.gnuvil.org 바로가기', 'url': 'https://ai.gnuvil.org/'},
            {'label': '연장', 'custom_id': 'signed', 'style': 1}])
        payload = json.loads(opener.calls[1][0].data)
        self.assertNotIn('content', payload)
        self.assertEqual(payload['embeds'][0]['title'], embed['title'])
        link, control = payload['components'][0]['components']
        self.assertEqual(link, {'type': 2, 'style': 5, 'label': 'ai.gnuvil.org 바로가기', 'url': 'https://ai.gnuvil.org/'})
        self.assertEqual((control['style'], control['custom_id']), (1, 'signed'))
        self.assertEqual(payload['allowed_mentions'], {'parse': []})

    def test_invalid_embeds_and_buttons_are_refused_before_any_request(self):
        opener = Opener()
        bot = DiscordBotClient('x' * 30, opener=opener)
        good = {'title': 't', 'color': 1, 'footer': {'text': 'f'}}
        for kwargs in [
            {}, {'embeds': []}, {'embeds': [good] * 4}, {'embeds': [{'title': 'x' * 257}]},
            {'embeds': [{'title': 't', 'description': 'x' * 4097}]}, {'embeds': [{'title': 't', 'image': {'url': 'https://x.test/a.png'}}]},
            {'embeds': [{'title': 't', 'description': 'x' * 4000}, {'title': 't', 'description': 'x' * 2100}]},
            {'embeds': [good], 'buttons': [{'label': 'go', 'url': 'https://ai.gnuvil.org/platform/queue#other'}]},
            {'embeds': [good], 'buttons': [{'label': 'go', 'url': 'http://ai.gnuvil.org/'}]},
            {'embeds': [good], 'buttons': [{'label': 'go', 'url': 'https://u:p@ai.gnuvil.org/'}]},
            {'embeds': [good], 'buttons': [{'label': 'go', 'url': 'https://ai.gnuvil.org/', 'custom_id': 'x'}]},
            {'embeds': [good], 'buttons': [{'label': 'go', 'custom_id': 'x', 'style': 5}]},
            {'embeds': [good], 'buttons': [{'label': 'go', 'custom_id': 'x'}] * 6},
        ]:
            with self.subTest(kwargs=str(kwargs)[:60]), self.assertRaises(ValueError):
                bot.send_dm('123456789012345678', **kwargs)
        self.assertEqual(opener.calls, [])

    def test_interaction_reply_can_carry_an_embed(self):
        opener = Opener()
        DiscordBotClient('x' * 30, opener=opener).edit_interaction(
            '123456789012345678', 'valid.token', embeds=[{'title': '연장했습니다', 'color': 1}])
        payload = json.loads(opener.calls[0][0].data)
        self.assertEqual(payload['embeds'][0]['title'], '연장했습니다')
        self.assertEqual(payload['allowed_mentions'], {'parse': []})
        with self.assertRaises(ValueError):
            DiscordBotClient('x' * 30, opener=opener).edit_interaction('123456789012345678', 'valid.token')
