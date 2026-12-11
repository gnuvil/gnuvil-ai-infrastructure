"""Validate Discord interaction webhooks and dispatch lease controls.

The HTTP adapter must acknowledge component interactions immediately, then call
process() in a bounded worker. No interaction token or request body is logged.
"""
from datetime import datetime, timezone
import json
import re
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from discord_bot_client import INTERACTION_TOKEN as TOKEN
from discord_messages import action_embed, refusal_embed
from platform_discord import SNOWFLAKE
from platform_discord_control import ButtonRefused

HEX_KEY = re.compile(r'[0-9a-fA-F]{64}\Z')
HEX_SIGNATURE = re.compile(r'[0-9a-fA-F]{128}\Z')


class InvalidInteraction(Exception):
    pass


class InteractionHandler:
    def __init__(self, public_key, application_id, controls, *, clock=time.time):
        if (not isinstance(public_key, str) or not HEX_KEY.fullmatch(public_key)
                or not isinstance(application_id, str) or not SNOWFLAKE.fullmatch(application_id)):
            raise ValueError('Invalid Discord application identity')
        self.key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
        self.application_id, self.controls, self.clock = application_id, controls, clock

    def verify(self, body, signature, stamp):
        if (not isinstance(body, bytes) or len(body) > 65536
                or not isinstance(signature, str) or not HEX_SIGNATURE.fullmatch(signature)
                or not isinstance(stamp, str) or not re.fullmatch(r'[0-9]{1,12}', stamp)
                or abs(self.clock() - int(stamp)) > 300):
            raise InvalidInteraction('Invalid Discord request')
        try:
            self.key.verify(bytes.fromhex(signature), stamp.encode('ascii') + body)
            value = json.loads(body)
        except (InvalidSignature, ValueError, UnicodeDecodeError) as exc:
            raise InvalidInteraction('Invalid Discord request') from exc
        if not isinstance(value, dict):
            raise InvalidInteraction('Invalid Discord request')
        if value.get('type') == 1:
            return {'type': 'ping'}
        user, data = value.get('user'), value.get('data')
        interaction_id, token = value.get('id'), value.get('token')
        if (value.get('type') != 3 or value.get('application_id') != self.application_id
                or value.get('guild_id') is not None or not isinstance(user, dict)
                or not isinstance(user.get('id'), str) or not SNOWFLAKE.fullmatch(user['id'])
                or not isinstance(interaction_id, str) or not SNOWFLAKE.fullmatch(interaction_id)
                or not isinstance(token, str) or not TOKEN.fullmatch(token)
                or not isinstance(data, dict) or data.get('component_type') != 2
                or not isinstance(data.get('custom_id'), str) or len(data['custom_id']) > 100):
            raise InvalidInteraction('Invalid Discord request')
        return {'type': 'button', 'user_id': user['id'], 'id': interaction_id,
                'token': token, 'custom_id': data['custom_id']}

    def process(self, interaction):
        """Run the pressed button and return the private reply as Discord embeds."""
        try:
            result = self.controls.execute(interaction['user_id'], interaction['id'], interaction['custom_id'])
        except ButtonRefused as refused:
            # Refusals carry fixed, member-safe sentences (policy, expiry, ownership).
            return {'embeds': [refusal_embed(str(refused), datetime.now(timezone.utc))]}
        except Exception:
            return {'embeds': [refusal_embed('일시적으로 사용권을 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.', datetime.now(timezone.utc))]}
        return {'embeds': [action_embed(result, datetime.now(timezone.utc))]}
