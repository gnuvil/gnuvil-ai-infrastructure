"""Check admission against authoritative leases without Docker or GPU."""
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY
from platform_builtin_gpu import BuiltinRuntime
from platform_gpu_queue import GpuQueue
from platform_state import Store, timestamp, utcnow


class BuiltinJobTests(unittest.TestCase):
    """gpu-smoke goes through the same lease queue as every other GPU service."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.store = Store(Path(self.folder.name) / "platform.db", POLICY)
        gpu = Mock()
        gpu.COMPOSE = ("docker", "compose")
        gpu.active_containers.return_value = []
        policy = {"services": {"gpu-smoke": "job"}, "idle_timeout_seconds": 1}
        self.runtime = BuiltinRuntime(POLICY, Mock(), self.store, gpu, policy, project="project", compose={})
        self.lease = GpuQueue(self.store, available=True, builtins=self.runtime.builtins).request(
            MEMBER, "builtin:gpu-smoke", 30)
        self.proof = {"gpu": "test", "targets": {"gpu-smoke": ["a", "image", "now"]}}
        self.runtime._proof = Mock(return_value=self.proof)
        self.runtime._running_gpu_containers = Mock(return_value=set())
        self.runtime.gpu_idle = Mock(return_value=True)
        with self.store.transaction() as db:
            db.execute("UPDATE builtin_gpu_leases SET workload=? WHERE lease_id=?", (json.dumps(self.proof), self.lease))

    def container(self, status, code=0):
        self.runtime._inspect = Mock(return_value={"State": {"Status": status, "ExitCode": code}})

    def test_queue_offers_gpu_smoke_and_start_forces_a_fresh_job_container(self):
        self.assertIn("gpu-smoke", self.runtime.builtins)
        self.runtime.start({"builtin": "gpu-smoke"})
        self.assertIn("--force-recreate", self.runtime.gpu.run.call_args.args[0])
        self.runtime._proof.assert_called_with("gpu-smoke", running=False)

    def test_running_job_is_never_signalled(self):
        self.container("running")
        self.assertEqual(self.runtime.readiness("builtin:gpu-smoke", self.lease), "ready")
        self.assertEqual(self.runtime.work_result("builtin:gpu-smoke", self.lease), "running")
        self.assertEqual(self.runtime.drain("builtin:gpu-smoke", self.lease), "busy")
        self.assertFalse(self.runtime.stop("builtin:gpu-smoke", self.lease))
        self.runtime.gpu.stop_targets.assert_not_called()

    def test_exit_code_decides_job_result(self):
        for code, expected in ((0, "completed"), (1, "failed"), (143, "failed")):
            self.container("exited", code)
            with self.subTest(code=code):
                self.assertEqual(self.runtime.readiness("builtin:gpu-smoke", self.lease), expected)
        self.container("exited", 0)
        self.assertEqual(self.runtime.drain("builtin:gpu-smoke", self.lease), "idle")
        self.assertTrue(self.runtime.stop("builtin:gpu-smoke", self.lease))

    def test_builtin_tail_streams_the_bound_container_logs(self):
        self.container("running")
        self.runtime.command = Mock(return_value="2026-01-01T00:00:01.000000001Z hi\n")
        result = self.runtime.tail("builtin:gpu-smoke", self.lease, None)
        self.assertTrue(result["running"])
        self.assertEqual(result["lines"], [{"ts": 1767225601000000, "text": "hi"}])
        self.assertEqual(self.runtime.command.call_args.args[0][:3], ("logs", "--tail", "200"))
        self.runtime.tail("builtin:gpu-smoke", self.lease, 1767225601000000)
        self.assertEqual(self.runtime.command.call_args.args[0][1:3], ("--since", "1767225601.000000000"))
        self.container("exited", 3)
        result = self.runtime.tail("builtin:gpu-smoke", self.lease, None)
        self.assertFalse(result["running"])
        self.assertEqual(result["exit_code"], 3)


class BuiltinAccessTests(unittest.TestCase):
    def test_companion_can_finish_accepted_jobs_before_primary_admission_closes(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "platform.db", POLICY)
            service = {"mode": "service", "probe_socket": "/run/gnuvil-comfyui/lifecycle.sock",
                       "companion_probe_sockets": ["/run/gnuvil-studio/lifecycle.sock"], "companions": ["studio"]}
            runtime = BuiltinRuntime(POLICY, Mock(), store, Mock(), {"services": {"comfyui": service}},
                                     project="project", compose={})
            lease = GpuQueue(store, available=True, builtins=runtime.builtins).request(MEMBER, "builtin:comfyui", 30)
            with patch.object(runtime, "_owned_builtin"), patch(
                "platform_builtin_gpu.hold_drain_services", side_effect=[False, True, True]
            ) as drain:
                self.assertEqual(runtime.drain("builtin:comfyui", lease), "busy")
                drain.assert_called_once_with([{"probe_socket": "/run/gnuvil-studio/lifecycle.sock"}])
                self.assertEqual(runtime.drain("builtin:comfyui", lease), "idle")
                self.assertEqual(drain.call_args_list[-2:], [call([{"probe_socket": "/run/gnuvil-studio/lifecycle.sock"}]),
                                                           call([runtime._spec("comfyui")])])

    def test_owner_companion_expiry_and_workload_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "platform.db", POLICY)
            runtime = BuiltinRuntime(POLICY, Mock(), store, Mock(), {"services": {"comfyui": {}}},
                                     project="project", compose={})
            queue = GpuQueue(store, available=True, builtins=runtime.builtins)
            lease = queue.request(MEMBER, "builtin:comfyui", 60, visibility="private")
            proof = {"gpu": "test", "targets": {"comfyui": ["id"], "studio": ["companion"]}}
            runtime._proof = Mock(return_value=proof)
            with store.transaction() as db:
                db.execute("UPDATE leases SET status='ready',expires_at=? WHERE id=?",
                           (timestamp(utcnow() + timedelta(minutes=1)), lease))
                db.execute("UPDATE builtin_gpu_leases SET workload=? WHERE lease_id=?", (json.dumps(proof), lease))
            for principal in (OTHER, ADMIN):
                with self.assertRaises(PermissionError):
                    runtime.authorize_access(principal, "studio")
            runtime._proof.assert_not_called()
            runtime.authorize_access(MEMBER, "studio")
            runtime._proof.assert_called_once_with("comfyui", local_only=True)
            runtime._verified.clear()  # Past the short reuse window: inspect again.
            runtime._proof.return_value = {"targets": {}}
            with self.assertRaises(PermissionError):
                runtime.authorize_access(MEMBER, "comfyui")
            runtime._proof.return_value = proof
            with store.transaction() as db:
                db.execute("UPDATE leases SET expires_at=? WHERE id=?", (timestamp(utcnow() - timedelta(seconds=1)), lease))
            with self.assertRaises(PermissionError):
                runtime.authorize_access(MEMBER, "comfyui")
