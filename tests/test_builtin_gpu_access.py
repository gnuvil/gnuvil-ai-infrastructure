"""Check admission against authoritative leases without Docker or GPU."""
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY
from platform_builtin_gpu import BuiltinRuntime
from platform_gpu_queue import GpuQueue
from platform_state import Store, timestamp, utcnow


class BuiltinAccessTests(unittest.TestCase):
    def test_owner_companion_expiry_and_workload_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "platform.db", POLICY)
            runtime = BuiltinRuntime(POLICY, Mock(), store, Mock(), {"services": {"comfyui": {}}},
                                     project="project", compose={})
            queue = GpuQueue(store, available=True, builtins=runtime.builtins)
            lease = queue.request(MEMBER, "builtin:comfyui", 60)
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
            runtime._proof.return_value = {"targets": {}}
            with self.assertRaises(PermissionError):
                runtime.authorize_access(MEMBER, "comfyui")
            runtime._proof.return_value = proof
            with store.transaction() as db:
                db.execute("UPDATE leases SET expires_at=? WHERE id=?", (timestamp(utcnow() - timedelta(seconds=1)), lease))
            with self.assertRaises(PermissionError):
                runtime.authorize_access(MEMBER, "comfyui")
