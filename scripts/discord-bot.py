#!/usr/bin/env python3
"""Optional standalone Discord notification sender; disabled until started by an operator."""
import argparse
from contextlib import contextmanager
import fcntl
import logging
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


def run(outbox, *, wait=time.sleep):
    while True:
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
    parser.add_argument('--token-file', default='/etc/gnuvil-ai/discord-bot-token')
    parser.add_argument('--lock', default='/run/gnuvil-ai/discord-bot.lock')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    with exclusive(args.lock):
        token = read_api_token(Path(args.token_file))
        client = DiscordBotClient(token)
        store = Store(args.state, load_yaml(args.policy))
        # Buttons are deliberately omitted until the signed interaction receiver
        # is deployed; plain notifications are usable independently.
        run(Outbox(store, client, None))


if __name__ == '__main__':
    main()
