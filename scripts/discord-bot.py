#!/usr/bin/env python3
"""Optional standalone Discord notification sender; disabled until started by an operator."""
import argparse
from contextlib import contextmanager
import fcntl
import logging
import ipaddress
import threading
import os
from pathlib import Path
import stat
import time

from discord_bot_client import DiscordBotClient
from discord_outbox import Outbox
from platform_identity_lookup import read_api_token
from platform_state import Store
from service_config import load_yaml

ROOT = Path(__file__).resolve().parents[1]
LOG = logging.getLogger('gnuvil.discord')


@contextmanager
def exclusive(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise RuntimeError('Invalid bot lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def run(outbox, *, wait=time.sleep, healthy=lambda: True):
    while True:
        if not healthy():
            raise RuntimeError('Interaction listener stopped')
        try:
            pending = outbox.deliver_one()
        except Exception as exc:
            LOG.error('Notification processing failed: %s', type(exc).__name__)
            pending = False
        if not pending:
            wait(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', default='/srv/ai-data/state/platform/platform.sqlite3')
    parser.add_argument('--policy', default=str(ROOT / 'configs/platform-policy.yaml'))
    parser.add_argument('--portal', default=str(ROOT / 'configs/portal.yaml'), help='portal catalog; its public_origin becomes the link button')
    parser.add_argument('--token-file', default='/etc/gnuvil-ai/discord-bot-token')
    parser.add_argument('--lock', default='/run/gnuvil-ai/discord-bot.lock')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    with exclusive(args.lock):
        token = read_api_token(Path(args.token_file))
        client = DiscordBotClient(token)
        store = Store(args.state, load_yaml(args.policy))
        controls = None
        server = None
        if os.environ.get('GNUVIL_DISCORD_INTERACTIONS', '0') == '1':
            from discord_http import InteractionServer
            from discord_interactions import InteractionHandler
            from platform_discord_control import DiscordLeaseControls
            from platform_identity_lookup import AuthentikMembership
            policy = store.policy
            membership = AuthentikMembership(os.environ.get('PLATFORM_AUTHENTIK_API_ORIGIN', ''), read_api_token(), policy)
            controls = DiscordLeaseControls(store, membership, read_api_token(Path('/etc/gnuvil-ai/discord-button-secret')))
            verifier = InteractionHandler(os.environ.get('DISCORD_PUBLIC_KEY', ''), os.environ.get('DISCORD_APPLICATION_ID', ''), controls)
            host = str(ipaddress.IPv4Address(os.environ.get('DISCORD_INTERACTION_HOST', '127.0.0.1')))
            port = int(os.environ.get('DISCORD_INTERACTION_PORT', '8766'))
            if not 1024 <= port <= 65535:
                raise ValueError('Invalid interaction port')
            server = InteractionServer((host, port), verifier, client)
            listener = threading.Thread(target=server.serve_forever, daemon=True, name='discord-interactions')
            listener.start()
        try:
            origin = load_yaml(Path(args.portal)).get('public_origin')
            run(Outbox(store, client, controls, portal_origin=origin), healthy=listener.is_alive if server else lambda: True)
        finally:
            if server:
                server.shutdown()
                server.server_close()


if __name__ == '__main__':
    main()
