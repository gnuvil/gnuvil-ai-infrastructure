"""Offline reservation and permit checks for the built-in V100 heater."""
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from test_platform_state import MEMBER, OTHER, POLICY, ROOT
from platform_builtin_gpu import BuiltinRuntime
from platform_gpu_queue import GpuQueue
from platform_scheduler import Scheduler
from platform_state import KST, ReservationRefused, Store
from service_config import load_yaml


class HeaterTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "platform.db", POLICY)
        gpu = Mock(COMPOSE=("docker", "compose"))
        gpu.active_containers.return_value = []
        self.runtime = BuiltinRuntime(POLICY, Mock(), self.store, gpu, load_yaml(ROOT / "configs/gpu-policy.yaml"),
                                      project="test", compose={}, command=Mock())
        self.runtime.exclusive = Mock(side_effect=nullcontext)
        self.runtime.is_current_member = Mock(return_value=True)
        self.runtime.gpu_idle = Mock(return_value=True)
        self.runtime._proof = Mock(return_value={"gpu": "test", "targets": {"gpu-heater": ["abc", "image", "now"]}})
        self.runtime._running_gpu_containers = Mock(return_value={"abc"})
        self.runtime._inspect = Mock(return_value={"State": {"Status": "running"}})
        self.queue = GpuQueue(self.store, available=True, builtins=self.runtime.builtins)
        self.scheduler = Scheduler(self.store, self.runtime)
        self.start = datetime(2026, 12, 6, 1, tzinfo=timezone.utc)
        self.end = self.start + timedelta(minutes=15)
        slot = self.start.astimezone(KST).strftime("%Y-%m-%dT%H:%M")
        with patch("platform_gpu_queue.utcnow", return_value=self.start - timedelta(hours=1)):
            self.lease = self.queue.request(MEMBER, "builtin:gpu-heater", 15, scheduled_at=slot)
            with self.assertRaises(ReservationRefused):
                self.queue.request(OTHER, "builtin:gpu-smoke", 15, scheduled_at=slot)

    def tick(self, now):
        with patch("platform_builtin_gpu.utcnow", return_value=now):
            self.scheduler.tick(now)
        with closing(self.store.connect()) as db:
            return db.execute("SELECT status FROM leases WHERE id=?", (self.lease,)).fetchone()[0]

    def test_permits_only_inside_verified_reservation(self):
        self.assertEqual(self.tick(self.start - timedelta(minutes=10)), "queued")
        self.assertEqual(self.tick(self.start), "starting")
        self.assertEqual(self.tick(self.start + timedelta(seconds=5)), "ready")
        self.runtime.command.assert_not_called()
        self.assertEqual(self.tick(self.start + timedelta(seconds=10)), "ready")
        args = self.runtime.command.call_args.args[0]
        self.assertEqual(args[:3], ("exec", "--", "abc"))
        self.assertEqual(int(args[-1]), int(self.start.timestamp()) + 30)
        self.tick(self.end - timedelta(seconds=4))
        self.assertEqual(int(self.runtime.command.call_args.args[0][-1]), int(self.end.timestamp()))
        self.runtime.command.reset_mock()
        self.assertEqual(self.tick(self.end), "draining")
        self.runtime.command.assert_not_called()

    def test_release_stops_renewal_and_waits_for_exit(self):
        self.tick(self.start)
        self.tick(self.start + timedelta(seconds=5))
        self.queue.release(MEMBER, self.lease)
        self.assertEqual(self.tick(self.start + timedelta(seconds=10)), "draining")
        self.assertEqual(self.runtime.command.call_args.args[0][-1], "stop")
        self.runtime._inspect.return_value = {"State": {"Status": "exited", "ExitCode": 0}}
        self.assertEqual(self.tick(self.start + timedelta(seconds=30)), "stopping")
        self.assertEqual(self.tick(self.start + timedelta(seconds=35)), "completed")
        self.runtime.gpu.stop_targets.assert_not_called()

    def test_changed_container_cannot_receive_a_permit(self):
        self.tick(self.start)
        self.tick(self.start + timedelta(seconds=5))
        self.runtime._proof.return_value["targets"]["gpu-heater"][0] = "replacement"
        self.assertEqual(self.tick(self.start + timedelta(seconds=10)), "recovery_required")
        self.runtime.command.assert_not_called()
