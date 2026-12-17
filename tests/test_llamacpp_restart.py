"""llama.cpp restart and lease recovery with a Docker/GPU double."""
from contextlib import closing, nullcontext
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_platform_state import ADMIN, MEMBER, POLICY
from platform_builtin_gpu import BuiltinRuntime
from platform_gpu_queue import GpuQueue, GpuQueueUnavailable
from platform_scheduler import Scheduler
from platform_state import Store, timestamp, utcnow


class LlamaRestartTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "platform.db", POLICY)
        self.now = utcnow()
        self.started = timestamp(self.now - timedelta(minutes=5))
        self.expires = timestamp(self.now + timedelta(minutes=25))
        self.container_id = "a" * 64
        self.gpu = Mock(DOCKER=("docker",))
        config = {"services": {"llamacpp": {"mode": "service", "probe_socket": "/run/gnuvil-llamacpp/lifecycle.sock"}},
                  "ready_timeout_seconds": 120, "stop_timeout_seconds": 300, "idle_timeout_seconds": 30}
        self.runtime = BuiltinRuntime(POLICY, Mock(), self.store, self.gpu, config, project="gnuvil", compose={})
        self.runtime.exclusive = nullcontext
        self.runtime.gpu_idle = Mock(return_value=True)
        self.runtime._uuid = Mock(return_value="gpu")
        self.runtime._running_gpu_containers = Mock(return_value={self.container_id})
        self.gpu.container_ids.return_value = [self.container_id]
        self.state = {"Status": "running", "StartedAt": self.started, "ExitCode": 143}
        self.image = "sha256:" + "b" * 64
        self.runtime._inspect = self.inspect
        self.queue = GpuQueue(self.store, available=True, builtins=self.runtime.builtins)
        self.lease = self.queue.request(MEMBER, "builtin:llamacpp", 30)
        self.proof = self.runtime._proof("llamacpp")
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', started_at=?, expires_at=? WHERE id=?",
                       (self.started, self.expires, self.lease))
            db.execute("UPDATE builtin_gpu_leases SET workload=? WHERE lease_id=?", (json.dumps(self.proof), self.lease))
        self.scheduler = Scheduler(self.store, self.runtime)
        for module, value in (("probe", {"ready": True, "busy": False, "drained": False}),
                              ("http_ready", True), ("drain_services", None)):
            mock = patch(f"platform_builtin_gpu.{module}", return_value=value)
            setattr(self, module, mock.start())
            self.addCleanup(mock.stop)

    def inspect(self, container_id):
        return {"Id": container_id, "Image": self.image, "State": dict(self.state),
                "Config": {"Labels": {"com.docker.compose.project": "gnuvil",
                                      "com.docker.compose.service": "llamacpp", "com.docker.compose.oneoff": "False"}},
                "HostConfig": {"PortBindings": {"8080/tcp": [{"HostIp": "127.0.0.1"}]}}}

    def lease_row(self):
        with closing(self.store.connect()) as db:
            return db.execute("SELECT * FROM leases WHERE id=?", (self.lease,)).fetchone()

    def test_manual_restart_waits_for_readiness_and_keeps_original_expiry(self):
        self.state.update(Status="exited", FinishedAt=timestamp(self.now))
        self.scheduler.tick(self.now)
        self.assertEqual(self.lease_row()["status"], "ready")
        self.state.update(Status="running", StartedAt=timestamp(self.now + timedelta(seconds=1)))
        self.http_ready.return_value = False
        self.scheduler.tick(self.now + timedelta(seconds=2))
        self.scheduler.tick(self.now + timedelta(seconds=3))
        self.assertEqual(self.lease_row()["status"], "recovery_required")
        self.assertEqual(json.loads(self.runtime._binding(self.lease)["workload"]), self.proof)
        self.http_ready.return_value = True
        self.scheduler.tick(self.now + timedelta(seconds=4))
        row = self.lease_row()
        self.assertEqual((row["status"], row["started_at"], row["expires_at"]), ("ready", self.started, self.expires))
        self.runtime.authorize_access(MEMBER, "llamacpp")
        self.gpu.run.assert_not_called()

    def test_manual_reconciliation_does_not_adopt_a_replacement_or_share_the_gpu(self):
        self.state["StartedAt"] = timestamp(self.now)
        self.gpu.container_ids.return_value = ["c" * 64]
        self.assertFalse(self.runtime.reconcile_restart(self.lease))
        self.gpu.container_ids.return_value = [self.container_id]
        self.runtime._running_gpu_containers.return_value = {self.container_id, "c" * 64}
        self.assertFalse(self.runtime.reconcile_restart(self.lease))
        self.assertEqual(json.loads(self.runtime._binding(self.lease)["workload"]), self.proof)

    def test_expired_lease_resumes_return_after_manual_restart(self):
        self.state["StartedAt"] = timestamp(self.now)
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='recovery_required', reason=?, expires_at=? WHERE id=?",
                       ("lease workload changed or cannot be verified", timestamp(self.now), self.lease))
        self.scheduler.tick(self.now)
        self.assertEqual(self.lease_row()["status"], "draining")

    def test_admin_restart_is_deduplicated_and_starts_the_same_container(self):
        with self.assertRaises(PermissionError):
            self.queue.request_restart(MEMBER, self.lease, self.runtime)
        self.queue.request_restart(ADMIN, self.lease, self.runtime)
        self.queue.request_restart(ADMIN, self.lease, self.runtime)
        with self.assertRaises(GpuQueueUnavailable):
            self.queue.request_takedown(ADMIN, self.lease, True)

        def stop(*args, **kwargs):
            self.state["Status"] = "exited"

        def start(command):
            self.assertEqual(command, ("docker", "start", "--", self.container_id))
            self.state.update(Status="running", StartedAt=timestamp(self.now))

        def wait(predicate, seconds, message):
            self.assertTrue(predicate(), message)

        self.gpu.stop_targets.side_effect = stop
        self.gpu.run.side_effect = start
        self.gpu.wait_until.side_effect = wait
        self.scheduler.tick(self.now)
        self.gpu.run.assert_called_once()
        self.assertEqual(self.lease_row()["expires_at"], self.expires)
        self.assertEqual(self.queue.snapshot(ADMIN)["active"]["restart"]["result"], "done")

    def test_staged_strata_switch_only_after_idle_and_preserves_lease(self):
        self.runtime.builtins["strata"] = "Strata"
        self.runtime.gpu_policy["services"]["strata"] = {
            "mode": "service", "probe_socket": "/run/gnuvil-strata/lifecycle.sock"}
        original = self.inspect

        def inspect_strata(cid):
            obj = original(cid)
            obj["Config"]["Labels"]["com.docker.compose.service"] = "strata"
            return obj

        self.runtime._inspect = inspect_strata
        proof = self.runtime._proof("strata")
        with self.store.transaction() as db:
            db.execute("UPDATE builtin_gpu_leases SET service='strata', workload=? WHERE lease_id=?",
                       (json.dumps(proof), self.lease))
        self.gpu.stop_targets.side_effect = lambda *args, **kwargs: self.state.update(Status="exited")
        self.gpu.run.side_effect = lambda cmd: self.state.update(Status="running", StartedAt=timestamp(self.now))
        def wait(predicate, seconds, message):
            if seconds == 600:
                from platform_sandbox import RuntimeRefused
                self.http_ready.return_value = False
                self.runtime._running_gpu_containers.reset_mock()
                self.assertFalse(predicate())
                self.runtime._running_gpu_containers.assert_not_called()
                self.http_ready.return_value = True
                self.runtime._running_gpu_containers.side_effect = RuntimeRefused("container state unavailable")
                self.assertFalse(predicate())
                self.runtime._running_gpu_containers.side_effect = None
            self.assertTrue(predicate(), message)

        self.gpu.wait_until.side_effect = wait
        switched = Mock(side_effect=lambda: self.assertEqual(self.state["Status"], "exited"))
        self.assertTrue(self.runtime.restart_bound_service(
            "strata", self.lease, self.now + timedelta(minutes=25), lambda seconds: seconds == 600,
            before_start=switched))
        switched.assert_called_once()
        self.gpu.run.assert_called_once_with(("docker", "start", "--", self.container_id))
        self.assertEqual(self.lease_row()["expires_at"], self.expires)
        self.assertEqual(self.lease_row()["status"], "ready")
        self.assertEqual(json.loads(self.runtime._binding(self.lease)["workload"]), self.runtime._proof("strata"))

    def test_busy_service_is_never_stopped(self):
        self.probe.return_value["busy"] = True
        self.queue.request_restart(ADMIN, self.lease, self.runtime)
        self.scheduler.tick(self.now)
        self.gpu.stop_targets.assert_not_called()
        self.assertEqual(self.queue.snapshot(ADMIN)["active"]["restart"]["result"], "refused")


    def test_restart_never_starts_with_an_unverified_gpu_return(self):
        self.queue.request_restart(ADMIN, self.lease, self.runtime)
        self.gpu.wait_until.side_effect = RuntimeError("GPU return not verified")
        self.scheduler.tick(self.now)
        self.gpu.run.assert_not_called()
        self.assertEqual(self.lease_row()["status"], "recovery_required")
        self.assertEqual(self.queue.snapshot(ADMIN)["active"]["restart"]["result"], "failed")
