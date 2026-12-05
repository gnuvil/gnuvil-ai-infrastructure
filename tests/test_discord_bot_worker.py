"""Standalone sender locking and loop tests; no Discord connection."""
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
spec = importlib.util.spec_from_file_location('discord_bot_worker', Path(__file__).resolve().parents[1] / 'scripts/discord-bot.py')
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class BotWorkerTests(unittest.TestCase):
    def test_exclusive_lock_prevents_second_sender(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'bot.lock'
            with worker.exclusive(path):
                with self.assertRaises(BlockingIOError):
                    with worker.exclusive(path): pass
            with worker.exclusive(path): pass

    def test_idle_and_failure_wait_and_never_log_error_contents(self):
        outbox = Mock()
        outbox.deliver_one.side_effect = [True, RuntimeError('sensitive text')]
        def stop(_): raise StopIteration()
        with self.assertLogs('gnuvil.discord', level='ERROR') as logs:
            with self.assertRaises(StopIteration): worker.run(outbox, wait=stop)
        self.assertEqual(outbox.deliver_one.call_count, 2)
        self.assertNotIn('sensitive text', ''.join(logs.output))
