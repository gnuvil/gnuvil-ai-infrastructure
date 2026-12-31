"""Safety regressions: no Docker daemon, GPU, models or host changes required."""

import asyncio
from contextlib import closing
from copy import deepcopy
import importlib.util
import io
import http.client
import socket
import sqlite3
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from service_config import load_yaml, portal_spec, service_spec, validate_portal
import service_runtime as runtime


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


gpu = module("gpu_test", ROOT / "scripts/gpu-switch.py")
controller_module = module("controller_test", ROOT / "scripts/service-controller.py")
comfy_lifecycle = module("comfy_lifecycle", ROOT / "services/comfyui/gnuvil_lifecycle/lifecycle.py")
with patch.dict("os.environ", {"PORTAL_PROXY_TOKEN": "a" * 48}):
    web = module("portal_test", ROOT / "services/portal/app.py")
from fastapi.testclient import TestClient


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.portal = load_yaml(ROOT / "configs/portal.yaml")
        self.policy = gpu.read_policy()

    def test_actual_configuration_and_job_shorthand(self):
        validate_portal(self.portal, self.policy)
        self.assertEqual(service_spec("gpu-smoke", "job")["targets"], ["gpu-smoke"])

    def test_duplicate_yaml_keys_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "duplicate.yaml"
            path.write_text("title: one\ntitle: two\n")
            with self.assertRaises(ValueError):
                load_yaml(path)

    def test_unknown_gpu_mapping_rejected(self):
        self.portal["services"]["gpu-smoke"]["gpu_service"] = "unknown"
        with self.assertRaises(ValueError):
            validate_portal(self.portal, self.policy)

    def test_invalid_identifiers_and_probe_destinations(self):
        for identifier in ("../etc", "--help", "a;id", "$(id)", "a b"):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                service_spec(identifier, "service")
        for url in ("http://example.com:80", "file:///etc/passwd", "http://127.0.0.1:80/path", "http://user@127.0.0.1:80"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                service_spec("chat", {"mode": "service", "probe_url": url})

    def test_multicontainer_service_and_cpu_service(self):
        self.policy["services"]["chat"] = {"mode": "service", "companions": ["frontend"], "probe_url": "http://127.0.0.1:9001"}
        self.portal["services"]["chat"] = {"name": "Chat", "description": "Test", "category": "chat", "icon": "message-square", "gpu_service": "chat"}
        self.portal["services"]["cpu"] = {"name": "CPU", "description": "Test", "category": "cpu", "icon": "chip", "cpu_service": {"service": "cpu-ui"}}
        validate_portal(self.portal, self.policy)
        self.assertEqual(portal_spec(self.portal["services"]["chat"], self.policy)["targets"], ["chat", "frontend"])

    def test_cards_may_share_a_gpu_group_but_not_cpu_targets(self):
        # comfyui and studio cards both control the comfyui group (studio is its companion)
        self.assertEqual(portal_spec(self.portal["services"]["studio"], self.policy)["targets"], ["comfyui", "studio"])
        validate_portal(self.portal, self.policy)
        self.portal["services"]["cpu"] = {"name": "CPU", "description": "Test", "category": "cpu", "icon": "chip", "cpu_service": {"service": "studio"}}
        with self.assertRaises(ValueError):
            validate_portal(self.portal, self.policy)

    def test_studio_supports_loopback_gateway_and_has_a_lifecycle_probe(self):
        studio = load_yaml(ROOT / "services/studio/compose.yaml")["services"]["studio"]
        self.assertEqual(studio["ports"], ["127.0.0.1:8190:8000", "${GNUVIL_GPU_PROXY_BIND:-127.0.0.2}:8190:8000"])
        self.assertEqual(service_spec("comfyui", self.policy["services"]["comfyui"])["companion_probe_sockets"],
                         ["/run/gnuvil-studio/lifecycle.sock"])

    def test_language_models_have_no_web_gateway(self):
        for key in ("studio", "bitda", "live2d"):
            self.assertEqual(self.portal["services"][key]["url"], f"https://{key}.ai.gnuvil.org")
        from service_config import load_portal
        services = load_portal(ROOT / "configs/portal.yaml")["services"]
        for key in ("comfyui", "llamacpp", "strata", "polystrata"):
            self.assertIsNone(services[key]["url"])
        command = load_yaml(ROOT / "services/llamacpp/compose.yaml")["services"]["llamacpp"]["command"]
        self.assertIn("--no-ui", command)
        self.assertNotIn("--cors-origins", command)

    def test_two_cards_can_control_one_registered_gpu_group(self):
        self.portal["services"]["second-card"] = dict(self.portal["services"]["comfyui"])
        validate_portal(self.portal, self.policy)

    def test_cpu_cannot_control_gpu_or_portal(self):
        for name in ("gpu-smoke", "portal"):
            self.portal["services"]["cpu"] = {"name": "CPU", "description": "Test", "category": "cpu", "icon": "chip", "cpu_service": {"service": name}}
            with self.assertRaises(ValueError):
                validate_portal(self.portal, self.policy)

    def test_unsafe_public_url_and_wildcard_host_rejected(self):
        self.portal["services"]["gpu-smoke"]["url"] = "javascript:alert(1)"
        with self.assertRaises(ValueError):
            validate_portal(self.portal, self.policy)
        self.portal = load_yaml(ROOT / "configs/portal.yaml")
        self.portal["allowed_hosts"] = ["*"]
        with self.assertRaises(ValueError):
            validate_portal(self.portal)

    def test_embedded_portal_requires_explicit_https_origins(self):
        self.portal["embed_origins"] = ["https://example.org"]
        validate_portal(self.portal)
        for origin in ("http://example.org", "https://evil.example/path", "https://evil.example;script-src *"):
            self.portal["embed_origins"] = [origin]
            with self.assertRaises(ValueError):
                validate_portal(self.portal)

    def test_compose_gpu_allowlist_mismatch(self):
        with self.assertRaises(ValueError):
            gpu.validate_compose(self.policy, {"services": {}})

    def test_idle_shutdown_requires_a_positive_timeout_and_lifecycle_probe(self):
        for value in (0, -1, True, "14400", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                service_spec("chat", {"mode": "service", "probe_url": "http://127.0.0.1:9001",
                                      "idle_shutdown_seconds": value})
        for mode in ("job", "service"):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                service_spec("chat", {"mode": mode, "idle_shutdown_seconds": 14400})


class ComfyLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.server = Mock()
        self.queue = self.server.prompt_queue
        self.queue.mutex = threading.RLock()
        self.queue.get_tasks_remaining.return_value = 0
        self.lifecycle = comfy_lifecycle.QueueLifecycle(self.server)

    def test_pending_or_running_work_prevents_drain_and_submission_remains_open(self):
        self.queue.get_tasks_remaining.return_value = 1
        state = self.lifecycle.state(action="drain")
        self.assertTrue(state["busy"])
        self.assertFalse(state["drained"])
        self.lifecycle.put("next")
        self.queue.put.assert_called_once_with("next")

    def test_empty_queue_drain_blocks_submissions_until_resumed(self):
        state = self.lifecycle.state(action="drain")
        self.assertTrue(state["drained"])
        with self.assertRaises(comfy_lifecycle.WorkAdmissionClosed):
            self.lifecycle.put("must not be accepted")
        self.queue.put.assert_not_called()
        self.lifecycle.state(action="resume")
        self.lifecycle.put("accepted again")
        self.queue.put.assert_called_once_with("accepted again")

    def test_short_job_between_samples_resets_idle_time(self):
        with patch.object(comfy_lifecycle.time, "monotonic", side_effect=[0, 500, 501, 502]):
            self.lifecycle.state()
            self.queue.get_tasks_remaining.return_value = 1
            self.lifecycle.queue_updated()
            self.queue.get_tasks_remaining.return_value = 0
            self.lifecycle.queue_updated()
            state = self.lifecycle.state(action="drain", minimum_idle=400)
        self.assertEqual(state["idle_seconds"], 1)
        self.assertFalse(state["drained"])

    def test_queue_activity_is_keyed_by_trusted_uid_and_duplicate_ids_are_unknown(self):
        self.queue.queue, self.queue.currently_running = [], {}
        self.queue.get_tasks_remaining.side_effect = lambda: len(self.queue.queue) + len(self.queue.currently_running)
        self.queue.put.side_effect = self.queue.queue.append
        alice = {"uid": "u1", "name": "홍길동", "username": "a"}
        bob = {"uid": "u2", "name": "홍길동", "username": "b"}
        for actor, item in ((alice, (1, "id-a")), (bob, (2, "id-b"))):
            token = comfy_lifecycle.CURRENT_ACTOR.set(actor)
            try:
                self.lifecycle.put(item)
            finally:
                comfy_lifecycle.CURRENT_ACTOR.reset(token)
        activity = self.lifecycle.state()["activity"]
        self.assertEqual({u["uid"] for u in activity["active_users"]}, {"u1", "u2"})
        token = comfy_lifecycle.CURRENT_ACTOR.set(bob)
        try:
            self.lifecycle.put((3, "id-a"))
        finally:
            comfy_lifecycle.CURRENT_ACTOR.reset(token)
        self.assertEqual(self.lifecycle.state()["activity"]["unknown_queued"], 2)
        self.queue.currently_running[1] = self.queue.queue.pop(1)
        self.assertEqual(self.lifecycle.state()["activity"]["active_users"][0]["running"], 1)
        self.queue.queue.clear()
        self.queue.currently_running.clear()
        self.lifecycle.state()
        self.assertEqual(self.lifecycle.actors, {})


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.spec = service_spec("chat", {"mode": "service", "probe_url": "http://127.0.0.1:9001"})

    def test_busy_or_undrained_probe_never_authorizes_shutdown(self):
        for state in ({"ready": True, "busy": True, "drained": True}, {"ready": True, "busy": False, "drained": False}):
            with patch.object(runtime, "probe", return_value=state) as probe:
                with self.assertRaises(RuntimeError):
                    runtime.drain_services([self.spec])
                self.assertEqual(probe.call_args_list[-1].args[1], "resume")

    def test_probe_failure_resumes_every_attempted_service(self):
        with patch.object(runtime, "probe", side_effect=[{"ready": True, "busy": False, "drained": True}, TimeoutError(), {}, {}]) as probe:
            with self.assertRaises(TimeoutError):
                runtime.drain_services([self.spec, self.spec])
            self.assertEqual([call.args[1] for call in probe.call_args_list], ["drain", "drain", "resume", "resume"])

    def test_companion_drains_first_and_resumes_if_main_is_busy(self):
        self.spec["companion_probe_sockets"] = ["/run/gnuvil-studio/lifecycle.sock"]
        ready = {"ready": True, "busy": False, "drained": True}
        busy = {"ready": True, "busy": True, "drained": False}
        with patch.object(runtime, "probe", side_effect=[ready, busy, {}, {}]) as probe:
            with self.assertRaises(runtime.ControlRefused):
                runtime.drain_services([self.spec])
            self.assertEqual(probe.call_args_list[0].args[0]["probe_socket"], "/run/gnuvil-studio/lifecycle.sock")
            self.assertEqual([c.args[1] for c in probe.call_args_list], ["drain", "drain", "resume", "resume"])

    def test_companion_busy_prevents_stop(self):
        self.spec["companion_probe_sockets"] = ["/run/gnuvil-studio/lifecycle.sock"]
        busy = {"ready": True, "busy": True, "drained": False}
        idle = {"ready": True, "busy": False, "drained": False}
        with patch.object(runtime, "probe", side_effect=[busy, idle]):
            state = runtime.container_state(Mock(return_value=json.dumps({"Status": "running", "Health": {"Status": "healthy"}})),
                                            ("docker",), "test", self.spec, Mock(return_value=["id"]))
        self.assertEqual(state["state"], "busy")
        self.assertFalse(state["can_stop"])

    def test_invalid_activity_does_not_weaken_or_break_safe_state(self):
        work = {"ready": True, "busy": True, "drained": False,
                "activity": {"active_users": [{"uid": "u", "name": "n", "running": -1}]}}
        with patch.object(runtime, "probe", return_value=work):
            state = runtime.container_state(Mock(return_value=json.dumps({"Status": "running", "Health": {"Status": "healthy"}})),
                                            ("docker",), "test", self.spec, Mock(return_value=["id"]))
        self.assertEqual(state["state"], "busy")
        self.assertFalse(state["can_stop"])
        self.assertTrue(state["activity_error"])

    def test_idle_shutdown_rechecks_activity_after_draining(self):
        for idle_seconds in (None, True, 0, 14399, 14400):
            work = {"ready": True, "busy": False, "drained": True, "idle_seconds": idle_seconds}
            with self.subTest(idle_seconds=idle_seconds), patch.object(runtime, "probe", return_value=work) as probe:
                if idle_seconds == 14400:
                    runtime.drain_services([self.spec], min_idle_seconds=14400)
                    probe.assert_called_once_with(self.spec, "drain", min_idle_seconds=14400)
                else:
                    with self.assertRaises(runtime.ControlRefused):
                        runtime.drain_services([self.spec], min_idle_seconds=14400)
                    probe.assert_called_with(self.spec, "resume")

    def test_missing_probe_denies_safe_shutdown(self):
        with self.assertRaises(RuntimeError):
            runtime.drain_services([service_spec("chat", "service")])

    def test_healthy_container_is_not_enough_to_allow_stop(self):
        run = Mock(return_value=json.dumps({"Status": "running", "Health": {"Status": "healthy"}}))
        with patch.object(runtime, "probe", side_effect=TimeoutError()):
            state = runtime.container_state(run, ("docker",), "test", self.spec, Mock(return_value=["id"]))
        self.assertEqual(state["state"], "ready")
        self.assertFalse(state["can_stop"])

    def test_running_without_health_is_starting(self):
        state = runtime.container_state(Mock(return_value=json.dumps({"Status": "running"})), ("docker",),
                                        "test", self.spec, Mock(return_value=["id"]))
        self.assertEqual(state["state"], "starting")

    def test_existing_container_without_health_can_use_registered_ready_endpoint(self):
        self.spec["ready_url"] = "http://127.0.0.1:8188/system_stats"
        with patch.object(runtime, "http_ready", return_value=True), patch.object(runtime, "probe", side_effect=RuntimeError("no drain")):
            state = runtime.container_state(Mock(return_value=json.dumps({"Status": "running"})), ("docker",),
                                            "test", self.spec, Mock(return_value=["id"]))
        self.assertEqual(state["state"], "ready")
        self.assertFalse(state["can_stop"])

    def test_unhealthy_and_nonzero_exit(self):
        for container in ({"Status": "running", "Health": {"Status": "unhealthy"}}, {"Status": "exited", "ExitCode": 1}):
            state = runtime.container_state(Mock(return_value=json.dumps(container)), ("docker",), "test", self.spec, Mock(return_value=["id"]))
            self.assertEqual(state["state"], "error")

    def test_busy_probe_is_busy_and_not_stoppable(self):
        with patch.object(runtime, "probe", return_value={"ready": True, "busy": True, "drained": False}):
            state = runtime.container_state(Mock(return_value=json.dumps({"Status": "running", "Health": {"Status": "healthy"}})),
                                            ("docker",), "test", self.spec, Mock(return_value=["id"]))
        self.assertEqual(state["state"], "busy")
        self.assertFalse(state["can_stop"])

    def test_probe_schema_redirect_and_size_are_restricted(self):
        with self.assertRaises(RuntimeError):
            runtime.NoRedirect().redirect_request(None, None, 302, "", {}, "http://example.com")
        for payload in (b'{"ready":1,"busy":false,"drained":true}', b"x" * 4097):
            response = Mock()
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            response.read.return_value = payload
            with patch.object(runtime.PROBE_HTTP, "open", return_value=response), self.assertRaises(RuntimeError):
                runtime.probe(self.spec)


class GPUTransitionTests(unittest.TestCase):
    @patch("service_config.Path.read_text", autospec=True, wraps=Path.read_text)
    def test_strata_memory_threshold(self, read):
        from service_config import strata_memory_block
        for kib, blocked in ((42 * 1024**2 - 1, True), (42 * 1024**2, False)):
            read.return_value = f"MemAvailable: {kib} kB"
            self.assertEqual(bool(strata_memory_block()), blocked)

    @patch("platform_builtin_gpu.strata_memory_block", return_value="low RAM")
    @patch.object(gpu, "strata_memory_block", return_value="low RAM")
    def test_strata_memory_guard_never_displaces_an_active_service(self, cli_guard, runtime_guard):
        from platform_builtin_gpu import BuiltinRuntime
        from platform_sandbox import RuntimeRefused
        policy = gpu.read_policy()
        runtime_adapter = BuiltinRuntime({}, None, None, gpu, policy, project="test", compose={})
        from platform_gpu_queue import GpuQueue
        self.assertIn("strata", runtime_adapter.builtins)
        queue = GpuQueue(None, builtins=runtime_adapter.builtins)
        for service in ("strata", "polystrata"):
            self.assertIn(service, queue.builtins)
            self.assertEqual(runtime_adapter.start_delay(service), "low RAM")
        self.assertIn("llamacpp", runtime_adapter.builtins)
        with self.assertRaises(RuntimeRefused):
            runtime_adapter.start({"builtin": "strata"})
        with patch.object(gpu, "gpu_lock") as lock, self.assertRaises(runtime.ControlRefused):
            gpu.transition("test", "strata", policy, {}, confirm_stop=True)
        lock.assert_not_called()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.lock = patch.object(gpu, "LOCK_PATH", Path(self.temp.name) / "gpu.lock")
        self.lock.start()
        self.addCleanup(self.lock.stop)
        lease_patch = patch.object(gpu, "active_lease_containers", return_value=[])
        lease_patch.start()
        self.addCleanup(lease_patch.stop)
        self.policy = {"services": {"chat": {"mode": "service", "probe_url": "http://127.0.0.1:9001"}, "image": "service"},
                       "stop_timeout_seconds": 1, "idle_timeout_seconds": 1, "idle_memory_mib": 64}
        self.config = {"services": {"chat": {"image": "chat:1"}, "image": {"image": "image:1"}}}

    def test_running_lease_blocks_cli_without_stopping_it(self):
        with patch.object(gpu, "active_lease_containers", return_value=["a" * 64]), \
             patch.object(gpu, "stop_managed_services") as stop:
            with self.assertRaises(RuntimeError):
                gpu.transition("test", "chat", self.policy, self.config)
        stop.assert_not_called()

    def test_start_from_idle_uses_same_transition(self):
        with patch.object(gpu, "active_containers", return_value=[]), patch.object(gpu, "check_images"), \
             patch.object(gpu, "gpu_idle", return_value=True), patch.object(gpu, "start_service") as start:
            gpu.transition("test", "chat", self.policy, self.config, safe=True)
        start.assert_called_once()

    def test_portal_guard_runs_inside_gpu_lock_and_cli_remains_independent(self):
        def guard():
            with self.assertRaises(runtime.ControlRefused):
                with gpu.gpu_lock():
                    self.fail('guard must hold the GPU lock')
            raise runtime.ControlRefused('active lease')
        with patch.object(gpu, 'active_containers', return_value=[]), patch.object(gpu, 'check_images'), \
             patch.object(gpu, 'gpu_idle', return_value=True), patch.object(gpu, 'start_service') as start:
            with self.assertRaises(runtime.ControlRefused):
                gpu.transition('test', 'chat', self.policy, self.config, safe=True, guard=guard)
            start.assert_not_called()
            gpu.transition('test', 'chat', self.policy, self.config)
            start.assert_called_once()

    def test_duplicate_start_does_not_restart(self):
        with patch.object(gpu, "active_containers", side_effect=lambda project, targets: ["id"] if "chat" in targets else []), \
             patch.object(gpu, "container_ids", return_value=["id"]), patch.object(gpu, "start_service") as start:
            gpu.transition("test", "chat", self.policy, self.config, safe=True)
        start.assert_not_called()

    def test_switch_requires_confirmation_under_lock(self):
        with patch.object(gpu, "active_containers", side_effect=lambda project, targets: ["id"] if "image" in targets else []), \
             patch.object(gpu, "stop_managed_services") as stop:
            with self.assertRaises(RuntimeError):
                gpu.transition("test", "chat", self.policy, self.config, safe=True)
        stop.assert_not_called()

    def test_vram_failure_prevents_next_start(self):
        with patch.object(gpu, "active_containers", return_value=[]), patch.object(gpu, "check_images"), \
             patch.object(gpu, "wait_until", side_effect=RuntimeError("VRAM")), patch.object(gpu, "start_service") as start:
            with self.assertRaises(RuntimeError):
                gpu.transition("test", "chat", self.policy, self.config, safe=True)
        start.assert_not_called()

    def test_busy_and_unknown_stop_never_signal(self):
        with patch.object(gpu, "active_containers", return_value=["id"]), \
             patch.object(gpu, "container_ids", return_value=["id"]), \
             patch.object(gpu, "drain_services", side_effect=RuntimeError("busy")), patch.object(gpu, "stop_targets") as stop:
            with self.assertRaises(RuntimeError):
                gpu.stop_managed_services("test", self.policy, safe=True)
        stop.assert_not_called()

    def test_web_never_stops_running_job(self):
        self.policy["services"] = {"gpu-smoke": "job"}
        with patch.object(gpu, "active_containers", return_value=["id"]), patch.object(gpu, "stop_targets") as stop:
            with self.assertRaises(RuntimeError):
                gpu.stop_managed_services("test", self.policy, safe=True)
        stop.assert_not_called()

    def test_safe_stop_drains_before_sigterm_and_idle_check(self):
        calls = []
        with patch.object(gpu, "active_containers", return_value=["id"]), \
             patch.object(gpu, "container_ids", return_value=["id"]), \
             patch.object(gpu, "drain_services", side_effect=lambda specs: calls.append("drain")), \
             patch.object(gpu, "stop_targets", side_effect=lambda *args: calls.append("stop")), \
             patch.object(gpu, "gpu_idle", side_effect=lambda *args: calls.append("idle") or True):
            gpu.stop_managed_services("test", self.policy, safe=True)
        self.assertEqual(calls, ["drain", "stop", "idle"])

    def test_oneoff_compose_container_cannot_be_stopped_by_a_service_probe(self):
        with patch.object(gpu, "container_ids", side_effect=lambda *args, running: ["oneoff"] if running else []), \
             patch.object(gpu, "stop_targets") as stop, patch.object(gpu, "drain_services") as drain:
            with self.assertRaises(RuntimeError):
                gpu.safe_stop("test", [service_spec("chat", "service")], self.policy, require_gpu_idle=True)
        stop.assert_not_called()
        drain.assert_not_called()

    def test_cli_confirmation_behavior_preserved(self):
        with patch.object(gpu, "active_containers", return_value=["id"]), patch.object(gpu, "stop_targets") as stop, \
             patch.object(gpu, "gpu_idle", return_value=True):
            with self.assertRaises(RuntimeError):
                gpu.stop_managed_services("test", self.policy)
            gpu.stop_managed_services("test", self.policy, confirm_stop=True)
        stop.assert_called_once()

    def test_comfyui_sigint_is_preserved_without_forced_kill(self):
        spec = service_spec("comfyui", "service")
        config = {"services": {"comfyui": {"stop_signal": "SIGINT"}}}
        with patch.object(gpu, "active_containers", side_effect=[["id"], []]), \
             patch.object(gpu, "container_ids", return_value=["id"]), patch.object(gpu, "run") as run:
            gpu.stop_targets("test", [spec], self.policy, config)
        self.assertEqual(run.call_args.args[0], (*gpu.DOCKER, "kill", "--signal=SIGINT", "id"))

    def test_external_gpu_process_or_vram_blocks_idle(self):
        for output in (["123", "0"], ["", "100"]):
            with patch.object(gpu, "run", side_effect=output):
                self.assertFalse(gpu.gpu_idle(64))

    def test_health_failure_and_start_failure_propagate(self):
        with patch.object(gpu, "run"), patch.object(gpu, "container_state", return_value={"state": "error", "reason": "health failed"}):
            with self.assertRaises(RuntimeError):
                gpu.start_service("test", service_spec("chat", "service"), self.policy)
        with patch.object(gpu, "run", side_effect=subprocess.CalledProcessError(1, ["docker"])):
            with self.assertRaises(subprocess.CalledProcessError):
                gpu.start_service("test", service_spec("chat", "service"), self.policy)

    def test_concurrent_cli_and_web_share_nonblocking_lock(self):
        entered, release = threading.Event(), threading.Event()
        def hold(*args):
            entered.set()
            release.wait(2)
        with patch.object(gpu, "active_containers", return_value=[]), patch.object(gpu, "check_images"), \
             patch.object(gpu, "gpu_idle", return_value=True), patch.object(gpu, "start_service", side_effect=hold):
            thread = threading.Thread(target=gpu.transition, args=("test", "chat", self.policy, self.config))
            thread.start()
            try:
                self.assertTrue(entered.wait(1))
                with self.assertRaises(RuntimeError):
                    gpu.transition("test", "image", self.policy, self.config, safe=True)
            finally:
                release.set()
                thread.join()


class MaintenanceLeaseGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "platform.sqlite3"
        patched = patch.object(gpu, "PLATFORM_STATE", self.state)
        patched.start()
        self.addCleanup(patched.stop)

    def lease(self, status):
        with closing(sqlite3.connect(self.state)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS leases (id INTEGER PRIMARY KEY, status TEXT)")
            db.execute("DELETE FROM leases")
            db.execute("INSERT INTO leases VALUES (7, ?)", (status,))
            db.commit()

    def test_no_platform_state_or_idle_queue_allows_maintenance(self):
        gpu.refuse_lease_conflict(starting=True)
        for status in ("queued", "completed", "failed", "cancelled"):
            self.lease(status)
            gpu.refuse_lease_conflict(starting=True)
            gpu.refuse_lease_conflict(starting=False)

    def test_running_lease_blocks_both_switch_and_off(self):
        for status in ("starting", "ready", "draining", "stopping"):
            self.lease(status)
            for starting in (True, False):
                with self.subTest(status=status, starting=starting), self.assertRaises(runtime.ControlRefused):
                    gpu.refuse_lease_conflict(starting=starting)

    def test_stuck_lease_allows_only_stopping(self):
        for status in ("blocked", "recovery_required"):
            self.lease(status)
            gpu.refuse_lease_conflict(starting=False)
            with self.assertRaises(runtime.ControlRefused):
                gpu.refuse_lease_conflict(starting=True)

    def test_unreadable_state_fails_closed(self):
        self.state.write_bytes(b"not a database" * 100)
        for starting in (True, False):
            with self.assertRaises(runtime.ControlRefused):
                gpu.refuse_lease_conflict(starting=starting)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        policy = gpu.read_policy()
        portal = load_yaml(ROOT / "configs/portal.yaml")
        targets = {target: {} for name, value in policy["services"].items()
                   for target in service_spec(name, value)["targets"]}
        targets.update(load_yaml(ROOT / "services/live2d/compose.yaml")["services"])
        with patch.object(controller_module.gpu, "read_policy", return_value=policy), \
             patch.object(controller_module.gpu, "compose_config", return_value={"name": "test", "services": targets}), \
             patch.object(controller_module.gpu, "validate_compose"):
            self.controller = controller_module.Controller(start_sampler=False)
        self.addCleanup(self.controller.worker.shutdown)

    def test_storage_metrics_require_the_data_mount(self):
        with patch.object(controller_module.subprocess, 'run', side_effect=OSError('unavailable')), \
             patch.object(controller_module.os.path, 'ismount', return_value=False), \
             patch.object(controller_module.shutil, 'disk_usage') as usage:
            metrics, _ = controller_module.system_metrics()
            self.assertIsNone(metrics['storage_total_mib'])
            usage.assert_not_called()
        with patch.object(controller_module.subprocess, 'run', side_effect=OSError('unavailable')), \
             patch.object(controller_module.os.path, 'ismount', return_value=True), \
             patch.object(controller_module.shutil, 'disk_usage', return_value=Mock(total=4 * 1024**3, used=1024**3)):
            metrics, _ = controller_module.system_metrics()
            self.assertEqual((metrics['storage_used_mib'], metrics['storage_total_mib']), (1024, 4096))

    def test_model_deletion_requires_confirmation_and_stopped_llama(self):
        def send(payload):
            handler = object.__new__(controller_module.Handler)
            handler.request = Mock()
            handler.rfile, handler.wfile = io.BytesIO(json.dumps(payload).encode() + b'\n'), io.BytesIO()
            handler.server = Mock(controller=self.controller)
            handler.handle()
            return json.loads(handler.wfile.getvalue())

        with tempfile.TemporaryDirectory() as directory, patch.object(self.controller.models, 'delete') as delete, \
             patch.object(controller_module.gpu, 'LOCK_PATH', Path(directory) / 'gpu.lock'), \
             patch.object(controller_module.gpu, 'active_containers', return_value=['running']):
            self.assertFalse(send({'action': 'model-delete', 'name': 'test.gguf', 'confirm': False})['ok'])
            self.assertFalse(send({'action': 'model-delete', 'name': 'test.gguf', 'confirm': True})['ok'])
            delete.assert_not_called()

    def test_history_retains_peaks_and_gaps_and_rejects_invalid_ranges(self):
        with patch.object(controller_module, "container_state", return_value={"state": "stopped", "reason": "", "can_stop": False}), \
             patch.object(controller_module.gpu, "active_containers", return_value=[]), \
             patch.object(controller_module.time, "time", side_effect=[1000, 1002, 1020]), \
             patch.object(controller_module, "system_metrics", side_effect=[({"gpu": {"utilization": value}}, None) for value in (5, 87, None)]):
            for _ in range(3):
                self.controller.refresh()
        with patch.object(controller_module.time, "time", return_value=1020):
            history = self.controller.history(600)
        self.assertEqual(max(value for value in history["values"] if value is not None), 87)
        self.assertIn(None, history["values"])
        for invalid in (True, 10, 604801):
            with self.assertRaises(ValueError):
                self.controller.history(invalid)

    def test_gpu_history_survives_controller_restart(self):
        policy = gpu.read_policy()
        targets = {target: {} for name, value in policy["services"].items()
                   for target in service_spec(name, value)["targets"]}
        targets.update(load_yaml(ROOT / "services/live2d/compose.yaml")["services"])
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"GNUVIL_GPU_HISTORY_DB": str(Path(directory) / "gpu-usage.sqlite3")}):
            def build():
                with patch.object(controller_module.gpu, "read_policy", return_value=policy), \
                     patch.object(controller_module.gpu, "compose_config", return_value={"name": "test", "services": targets}), \
                     patch.object(controller_module.gpu, "validate_compose"):
                    controller = controller_module.Controller(start_sampler=False)
                self.addCleanup(controller.worker.shutdown)
                return controller

            controller = build()
            with patch.object(controller_module, "container_state", return_value={"state": "stopped", "reason": "", "can_stop": False}), \
                 patch.object(controller_module.gpu, "active_containers", return_value=[]), \
                 patch.object(controller_module, "system_metrics", side_effect=[({"gpu": {"utilization": value}}, None) for value in (5, 87)]):
                controller.refresh()
                controller.refresh()
            controller.flush_gpu_history()
            restarted = build()
            history = restarted.history(600)
        values = [value for value in history["values"] if value is not None]
        self.assertTrue(values, "persisted peaks were not reloaded after restart")
        self.assertEqual(max(values), 87)

    def test_socket_protocol_has_no_direct_start_stop_or_switch(self):
        actor = {"uid": "u1", "name": "홍길동", "username": "hong"}
        for action in ("start", "stop", "switch", "idle-stop"):
            for payload in ({"action": action, "service": "gpu-smoke", "confirm": False},
                            {"action": action, "service": "comfyui", "confirm": True, "actor": actor}):
                handler = object.__new__(controller_module.Handler)
                handler.request = Mock()
                handler.rfile, handler.wfile = io.BytesIO(json.dumps(payload).encode() + b"\n"), io.BytesIO()
                handler.server = Mock(controller=self.controller)
                with patch.object(controller_module.gpu, "transition") as transition, \
                     patch.object(controller_module.gpu, "stop_registered_service") as stop:
                    handler.handle()
                self.assertFalse(json.loads(handler.wfile.getvalue())["ok"], payload)
                transition.assert_not_called()
                stop.assert_not_called()
        self.assertFalse(hasattr(self.controller, "submit"))

    def test_external_gpu_processes_are_mapped_to_actual_docker_cgroups(self):
        registered, external = "a" * 64, "b" * 64
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for pid, content in (("101", f"0::/system.slice/docker-{registered}.scope\n"),
                                 ("102", f"0::/system.slice/docker-{external}.scope\n"),
                                 ("103", "0::/user.slice\n")):
                (root / pid).mkdir()
                (root / pid / "cgroup").write_text(content)
            def run(command, **_kwargs):
                if command[0] == "nvidia-smi":
                    return "101\n102\n103\n"
                return f"{registered}\tmanaged\n{external}\tsage-test\n"
            result = controller_module.external_gpu_containers({registered}, run=run, proc_root=root)
        self.assertEqual(result, {"containers": [{"name": "sage-test", "processes": 1}], "unknown_processes": 1, "unknown_containers": 0})

    def test_external_gpu_lookup_failure_and_empty_gpu_are_distinct(self):
        self.assertIsNone(controller_module.external_gpu_containers(None))
        self.assertIsNone(controller_module.external_gpu_containers(set(), run=Mock(side_effect=OSError())))
        self.assertEqual(controller_module.external_gpu_containers(set(), run=Mock(return_value="")),
                         {"containers": [], "unknown_processes": 0, "unknown_containers": 0})

    def test_external_gpu_assignment_without_a_compute_process_is_not_idle(self):
        assigned, managed = "a" * 64, "b" * 64
        run = Mock(side_effect=["", f"{assigned}\tbitda-test\n{managed}\tmanaged\n"])
        external = controller_module.external_gpu_containers({managed}, {assigned, managed}, run=run)
        self.assertEqual(external["containers"], [{"name": "bitda-test", "processes": 0}])
        state = controller_module.host_gpu_state
        self.assertEqual(state([], external, 4, 64, {assigned, managed}), "external")
        empty = {"containers": [], "unknown_processes": 0, "unknown_containers": 0}
        self.assertEqual(state([], empty, 4, 64, set()), "idle")
        self.assertEqual(state([], empty, 65, 64, set()), "occupied")
        self.assertEqual(state([], empty, 4, 64, None), "unknown")
        self.assertEqual(state([], None, 4, 64, set()), "unknown")

    def test_docker_lookup_error_keeps_unknown_gpu_process_and_container_visible(self):
        assigned = "a" * 64
        run = Mock(side_effect=["42\n", OSError()])
        with tempfile.TemporaryDirectory() as directory:
            external = controller_module.external_gpu_containers(set(), {assigned}, run=run, proc_root=Path(directory))
        self.assertEqual(external, {"containers": [], "unknown_processes": 1, "unknown_containers": 1})

    def test_queue_socket_uses_fresh_gpu_sample_and_hides_stale_occupancy(self):
        self.controller.cache = {"host_gpu": "external"}
        self.controller.cache_time = time.monotonic()
        handler = object.__new__(controller_module.Handler)
        handler.request = Mock()
        handler.server = Mock(controller=self.controller)
        with patch.object(self.controller.platform, "dispatch", return_value={"ok": True}):
            for offset, expected in ((0, "external"), (20, "unknown")):
                self.controller.cache_time -= offset
                handler.rfile = io.BytesIO(b'{"action":"platform-gpu-queue"}\n')
                handler.wfile = io.BytesIO()
                handler.handle()
                self.assertEqual(json.loads(handler.wfile.getvalue())["host_gpu"], expected)

    def test_idle_shutdown_schedules_only_an_opted_in_ready_service_at_threshold(self):
        self.assertNotIn("gpu-smoke", self.controller.idle_shutdowns)
        self.controller.idle_shutdowns = {"comfyui": 14400}
        ready = {"state": "ready", "can_stop": True, "idle_seconds": 14400}
        states = {"comfyui": ready, "gpu-smoke": ready}
        with patch.object(self.controller, "queue_idle_stop", return_value=True) as queue:
            for state in ({**ready, "state": "busy"}, {**ready, "can_stop": False},
                          {**ready, "idle_seconds": 14399}, {**ready, "idle_seconds": None}):
                self.controller.schedule_idle_shutdown({**states, "comfyui": state})
            queue.assert_not_called()
            self.controller.schedule_idle_shutdown(states)
            self.controller.schedule_idle_shutdown(states)
            queue.assert_called_once_with("comfyui")

    def test_automatic_shutdown_uses_the_shared_stop_path_with_the_idle_threshold(self):
        self.controller.idle_shutdowns = {"comfyui": 14400}
        with patch.object(controller_module.gpu, "stop_registered_service", return_value=True) as stop:
            self.controller.operation_lock.acquire()
            self.controller.idle_stop("comfyui")
        self.assertEqual({key: value for key, value in stop.call_args.kwargs.items() if key != "guard"},
                         {"gpu_service": True, "min_idle_seconds": 14400})
        self.assertEqual(stop.call_args.kwargs["guard"], self.controller.platform.guard_idle_stop)

    def test_long_operation_does_not_block_snapshot_or_queue_more_work(self):
        entered, release = threading.Event(), threading.Event()
        def work(*args, **kwargs):
            entered.set()
            release.wait(2)
        self.controller.idle_shutdowns = {"gpu-smoke": 60}
        with patch.object(controller_module.gpu, "stop_registered_service", side_effect=work):
            try:
                self.assertTrue(self.controller.queue_idle_stop("gpu-smoke"))
                self.assertTrue(entered.wait(1))
                self.assertFalse(self.controller.queue_idle_stop("gpu-smoke"))
                self.assertEqual(self.controller.snapshot()["services"]["gpu-smoke"]["state"], "stopping")
            finally:
                release.set()
                self.controller.worker.shutdown()

    def test_idle_stop_does_nothing_when_the_service_is_already_gone(self):
        self.controller.idle_shutdowns = {"comfyui": 60}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(controller_module.gpu, "LOCK_PATH", Path(directory) / "lock"), \
             patch.object(controller_module.gpu, "active_containers", return_value=[]), \
             patch.object(self.controller.platform, "guard_idle_stop"), \
             patch.object(controller_module.gpu, "stop_targets") as stop:
            self.controller.operation_lock.acquire()
            self.controller.idle_stop("comfyui")
        stop.assert_not_called()

    def test_shared_gpu_cards_are_sampled_once_and_show_the_same_operation(self):
        self.controller.portal["services"]["second-card"] = dict(self.controller.portal["services"]["comfyui"])
        with patch.object(controller_module, "container_state", return_value={"state": "ready", "reason": "", "can_stop": True}) as inspect, \
             patch.object(controller_module, "system_metrics", return_value=({}, None)), \
             patch.object(controller_module.gpu, "active_containers", return_value=[]):
            self.controller.refresh()
        targets = [tuple(call.args[3]["targets"]) for call in inspect.call_args_list]
        self.assertEqual(len(targets), len(set(targets)))
        self.controller.operation = "second-card"
        states = self.controller.snapshot()["services"]
        for key in ("second-card", "comfyui"):
            self.assertEqual(states[key]["state"], "stopping")
            self.assertNotIn("can_stop", states[key])

    def test_sample_time_is_stable_until_new_collection_and_retained_when_stale(self):
        with patch.object(controller_module, "container_state", return_value={"state": "stopped", "reason": "", "can_stop": False}), \
             patch.object(controller_module, "system_metrics", return_value=({"cpu_percent": 42}, None)), \
             patch.object(controller_module.gpu, "active_containers", return_value=[]):
            self.controller.refresh()
        first = self.controller.snapshot()
        self.assertEqual(first["collected_at"], self.controller.snapshot()["collected_at"])
        self.assertFalse(first["stale"])
        self.controller.cache_time -= 20
        stale = self.controller.snapshot()
        self.assertEqual(first["collected_at"], stale["collected_at"])
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["metrics"]["cpu_percent"], 42)
        self.assertEqual(stale["services"]["gpu-smoke"]["state"], "unknown")

    def test_snapshot_offers_no_start_or_stop_eligibility(self):
        self.controller.cache = {"services": {key: {"state": "stopped", "reason": "", "can_stop": False}
                                              for key in self.controller.portal["services"]}, "metrics": {}, "active_gpu": []}
        self.controller.cache_time = time.monotonic()
        for state in self.controller.snapshot()["services"].values():
            self.assertFalse({"can_start", "can_stop", "start_reason", "started_by", "last_control"} & state.keys())

    def test_safety_refusal_does_not_change_container_state_to_error(self):
        self.controller.cache = {"services": {key: {"state": "ready", "reason": "", "can_stop": True}
                                              for key in self.controller.portal["services"]}, "metrics": {}, "active_gpu": []}
        self.controller.cache_time = time.monotonic()
        self.controller.idle_shutdowns = {"comfyui": 60}
        with patch.object(controller_module.gpu, "stop_registered_service",
                          side_effect=runtime.ControlRefused("안전한 종료 확인 불가")):
            self.controller.operation_lock.acquire()
            self.controller.idle_stop("comfyui")
        self.assertEqual(self.controller.snapshot()["services"]["comfyui"]["state"], "ready")

    def test_restart_reconstructs_container_state(self):
        with patch.object(controller_module, "container_state", return_value={"state": "busy", "reason": "job", "can_stop": False}), \
             patch.object(controller_module, "system_metrics", return_value=({}, None)), \
             patch.object(controller_module.gpu, "active_containers", return_value=[]):
            self.controller.refresh()
        self.assertEqual(self.controller.snapshot()["services"]["gpu-smoke"]["state"], "busy")

    def test_failed_command_does_not_leak_stderr(self):
        self.controller.idle_shutdowns = {"comfyui": 60}
        with patch.object(controller_module.gpu, "stop_registered_service",
                          side_effect=subprocess.CalledProcessError(1, "docker", stderr="SECRET_TOKEN")):
            self.controller.operation_lock.acquire()
            self.controller.idle_stop("comfyui")
        snapshot = self.controller.snapshot()
        self.assertNotIn("SECRET_TOKEN", json.dumps(snapshot))
        self.assertEqual(snapshot["services"]["comfyui"]["state"], "error")

    def test_unix_protocol_rejects_extra_fields_and_non_newline(self):
        for payload in (b'{"action":"snapshot","command":"id"}\n', b'{"action":"snapshot"}', b'x' * 4097):
            handler = object.__new__(controller_module.Handler)
            handler.request = Mock()
            handler.rfile, handler.wfile = io.BytesIO(payload), io.BytesIO()
            handler.server = Mock(controller=self.controller)
            handler.handle()
            self.assertFalse(json.loads(handler.wfile.getvalue())["ok"])


class UnixTransportTests(unittest.TestCase):
    def test_web_client_and_host_server_round_trip_without_docker(self):
        # AF_UNIX sun_path is limited to 104 bytes on macOS (108 on Linux); prefer /tmp when present.
        tmp_dir = "/tmp" if Path("/tmp").is_dir() else None
        with tempfile.TemporaryDirectory(prefix="gnuvil-", dir=tmp_dir) as directory:
            path = str(Path(directory) / "controller.sock")
            controller = Mock()
            controller.platform.gpu_worker_failure = controller.platform.image_worker_failure = None
            controller.snapshot.return_value = {"services": {}, "metrics": {}}
            try:
                server = controller_module.Server(path, controller)
            except PermissionError:
                self.skipTest("Sandbox denies local Unix socket binding; rerun with local test permissions")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(web, "SOCKET_PATH", path):
                    response = asyncio.run(web.controller_request({"action": "snapshot"}))
                    self.assertEqual(response, {"ok": True, "data": {"services": {}, "metrics": {}}})
                    response = asyncio.run(web.controller_request({"action": "start", "service": "gpu-smoke", "confirm": False}))
                    self.assertFalse(response["ok"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


class StaticStreamingTests(unittest.TestCase):
    def test_actual_http_server_sends_complete_logo_with_security_headers(self):
        import uvicorn
        listener = socket.socket()
        try:
            listener.bind(("127.0.0.1", 0))
        except PermissionError:
            listener.close()
            self.skipTest("Sandbox denies loopback HTTP binding")
        listener.listen(16)
        server = uvicorn.Server(uvicorn.Config(web.app, host="127.0.0.1", log_level="critical", lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(server.started)
            expected = (ROOT / "services/portal/static/gnuvil-logo.png").read_bytes()
            for _ in range(2):
                connection = http.client.HTTPConnection("127.0.0.1", listener.getsockname()[1], timeout=5)
                try:
                    connection.request("GET", "/static/gnuvil-logo.png", headers={"X-Portal-Token": "a" * 48})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), expected)
                    self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
                finally:
                    connection.close()
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            listener.close()


class WebTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(web.app, base_url=web.SETTINGS["public_origin"])
        self.addCleanup(self.client.close)
        web._cache, web._cache_until = None, 0
        # Fresh locks per isolated TestClient event loop.
        web._cache_lock = asyncio.Lock()
        self.headers = {"X-Portal-Token": "a" * 48}
        self.data = {"services": {"gpu-smoke": {"state": "stopped", "reason": ""}},
                     "metrics": {}, "operation": None, "active_gpu": []}
        self.mock = patch.object(web, "controller_request", side_effect=self.respond)
        self.request = self.mock.start()
        self.addCleanup(self.mock.stop)

    async def respond(self, payload):
        if payload["action"] == "snapshot":
            return {"ok": True, "data": deepcopy(self.data)}
        return {"ok": True, "message": "요청 접수"}

    def csrf_headers(self):
        self.client.get("/", headers=self.headers)
        return {**self.headers, "Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}

    def model_headers(self, *, csrf=False):
        token = "p" * 48
        auth = patch.object(web.platform_ui, "SECRET", token)
        auth.start()
        self.addCleanup(auth.stop)
        headers = self.csrf_headers() if csrf else self.headers
        return {**headers, "X-Platform-Identity-Token": token, "X-Authentik-Uid": "member",
                "X-Authentik-Groups": "gnuvil-members"}

    def test_polystrata_model_switch_lease_csrf_and_secret(self):
        import httpx
        headers = self.model_headers(csrf=True)
        self.request.side_effect = None
        lease = {"builtin_key": "polystrata", "status": "starting"}
        self.request.return_value = {"ok": True, "active": lease}
        url = "/llm-test/polystrata/load"
        self.assertEqual(self.client.get("/llm-test/polystrata/models", headers=headers).status_code, 403)
        self.assertEqual(self.client.post(url, headers=headers, json={}).status_code, 403)
        lease["status"] = "ready"
        self.assertEqual(self.client.post(url, headers=self.headers, json={}).status_code, 403)
        self.assertEqual(self.client.post("/llm-test/polystrata/models/unload", headers=headers, json={}).status_code, 404)
        self.assertEqual(self.client.post(url, headers=headers, json={"model": "a"*1025}).status_code, 413)

        def relay(request):
            self.assertEqual(str(request.url), "http://polystrata:8093/api/models/load")
            self.assertEqual(request.headers["authorization"], "Bearer server-only")
            self.assertNotIn("cookie", request.headers)
            self.assertNotIn("x-portal-token", request.headers)
            return httpx.Response(202, json={"switching": "test"})

        client = httpx.AsyncClient(transport=httpx.MockTransport(relay))
        with patch.object(Path, "read_text", return_value="server-only"), patch.object(httpx, "AsyncClient", return_value=client):
            response = self.client.post(url, headers=headers, json={"model": "test"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"switching": "test"})

    def test_llm_model_list_and_test_boundaries(self):
        import httpx
        headers = self.model_headers(csrf=True)
        self.request.side_effect = None
        self.assertEqual(self.client.get("/llm-test/studio/models", headers=headers).status_code, 404)
        for service in ("llamacpp", "strata", "polystrata"):
            self.request.return_value = {"ok": True, "active": {"builtin_key": service, "status": "ready"}}
            url = f"/llm-test/{service}"
            def models(request):
                self.assertEqual(request.url.path, "/api/models" if service == "polystrata" else "/v1/models")
                self.assertNotIn("cookie", request.headers)
                return httpx.Response(200, json={"models" if service == "polystrata" else "data": [{"id": "m"}]})
            client = httpx.AsyncClient(transport=httpx.MockTransport(models))
            with patch.object(Path, "read_text", return_value="internal"), patch.object(httpx, "AsyncClient", return_value=client):
                response = self.client.get(url + "/models", headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(client.is_closed)
            self.assertEqual(self.client.post(url + "/run", headers=self.headers, json={}).status_code, 403)
            self.assertEqual(self.client.post(url + "/run", headers=headers, json={"model": "m", "prompt": "x"*4001}).status_code, 400)
            self.assertEqual(self.client.post(url + "/run", headers=headers, json={"model": "m", "prompt": "x"*33000}).status_code, 413)
            self.assertEqual(self.client.get(url + "/admin", headers=headers).status_code, 404)

    def test_api_test_uses_session_and_limits_requests(self):
        import httpx
        headers = self.model_headers(csrf=True)
        self.request.side_effect = None
        for service, port in (("strata", 8092), ("polystrata", 8093), ("llamacpp", 8080)):
            url = f"/llm-test/{service}"
            self.assertEqual(self.client.get(f"/{service}/", headers=headers).status_code, 404)
            self.request.return_value = {"ok": False}
            self.assertEqual(self.client.get(url + "/models", headers=headers).status_code, 403)
            lease = {"builtin_key": "other", "status": "ready"}
            self.request.return_value = {"ok": True, "active": lease}
            self.assertEqual(self.client.post(url + "/run", headers=headers, json={}).status_code, 403)
            lease["builtin_key"] = service
            self.assertIn('id="api-test"', self.client.get(f"/services/{service}", headers=headers).text)
            self.assertEqual(self.client.post(url + "/run", headers=headers, json={"model": "m"}).status_code, 400)
            def relay(request):
                self.assertEqual(str(request.url), f"http://{service}:{port}/v1/chat/completions")
                self.assertEqual(request.headers.get("authorization"), None if service == "llamacpp" else "Bearer internal")
                self.assertNotIn("cookie", request.headers)
                self.assertNotIn("x-portal-token", request.headers)
                doc = json.loads(request.content)
                self.assertTrue(doc["stream"])
                self.assertEqual(doc["max_tokens"], 512)
                self.assertEqual(doc["messages"], [{"role": "user", "content": "안녕"}])
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, text="data: [DONE]\n\n")
            client = httpx.AsyncClient(transport=httpx.MockTransport(relay))
            with patch.object(Path, "read_text", return_value="internal"), patch.object(httpx, "AsyncClient", return_value=client):
                response = self.client.post(url + "/run", headers=headers,
                                            json={"model": "m", "prompt": "안녕", "max_tokens": 999999})
            self.assertEqual(response.text, "data: [DONE]\n\n")
            self.assertTrue(client.is_closed)

    def test_lapilli_service_card(self):
        self.data["services"]["muse"] = {"state": "stopped"}
        for path in ("/services", "/services/muse", "/status?view=services&service_id=muse"):
            response = self.client.get(path, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertIn("Lapilli", response.text)
            self.assertIn("Muse Glimmer 1.5 30B 모델을 실행합니다.", response.text)
            self.assertIn("/static/lapilli-logo.svg", response.text)

    def test_strata_request_available_after_memory_upgrade(self):
        self.data["services"]["strata"] = {"state": "stopped"}
        response = self.client.get("/services/strata", headers=self.headers)
        self.assertIn("service=builtin:strata", response.text)

    @patch.dict(web.START_BLOCKS, {"strata": "서버 메모리 증설 대기"})
    def test_paused_strata_has_no_request_link_even_with_stale_ready_state(self):
        self.data["services"]["strata"] = {"state": "ready"}
        for path in ("/services", "/services/strata", "/status?view=services&service_id=strata"):
            response = self.client.get(path, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertIn("Strata", response.text)
            self.assertIn("빠른 추론을 위해 설계된 언어 모델 API", response.text)
            self.assertNotIn("Qwen4-35B-A3B", response.text)
            self.assertIn("/static/strata-logo.svg", response.text)
            self.assertIn("서버 메모리 증설", response.text)
            self.assertIn("disabled>GPU 사용 신청 일시 중지", response.text)
            self.assertNotIn("service=builtin:strata", response.text)

    def test_unauthenticated_rejected_but_liveness_works(self):
        self.assertEqual(self.client.get("/").status_code, 403)
        self.assertEqual(self.client.post("/services/gpu-smoke/start").status_code, 403)
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.request.assert_not_called()

    def test_identity_requires_separate_proxy_secret_and_is_request_scoped(self):
        token = "b" * 48
        headers = {**self.headers, "X-Identity-Token": token, "X-Authentik-Uid": "user-1",
                   "X-Authentik-Name": "%ED%99%8D%EA%B8%B8%EB%8F%99", "X-Authentik-Username": "hong"}
        with patch.object(web, "IDENTITY_TOKEN", token), patch.object(web, "IDENTITY_ENCODING", "percent"):
            self.assertIn("홍길동", self.client.get("/", headers=headers).text)
            self.assertNotIn("홍길동", self.client.get("/", headers=self.headers).text)
            headers["X-Identity-Token"] = "wrong"
            self.assertNotIn("홍길동", self.client.get("/", headers=headers).text)

    def test_configured_embed_preserves_csp_and_cookie_protection(self):
        with patch.object(web, "EMBED_ORIGINS", ["https://example.org"]), \
             patch.object(web, "FRAME_ANCESTORS", "'self' https://example.org"):
            response = self.client.get("/", headers=self.headers)
        self.assertIn("frame-ancestors 'self' https://example.org", response.headers["content-security-policy"])
        self.assertIn("Partitioned", response.headers["set-cookie"])
        self.assertIn("SameSite=none", response.headers["set-cookie"])

    def test_duplicate_and_malformed_identity_fields_are_not_attributed(self):
        from starlette.datastructures import Headers
        token = "b" * 48
        with patch.object(web, "IDENTITY_TOKEN", token), patch.object(web, "IDENTITY_ENCODING", "percent"):
            for fields in ([('x-identity-token', token), ('x-authentik-uid', '1'), ('x-authentik-uid', '2'), ('x-authentik-name', 'name')],
                           [('x-identity-token', token), ('x-authentik-uid', '1'), ('x-authentik-name', '%0A')],
                           [('x-identity-token', token), ('x-authentik-uid', '1'), ('x-authentik-name', '%FF')]):
                self.assertIsNone(web.trusted_identity(Headers(raw=[(k.encode(), v.encode()) for k, v in fields])))

    def test_raw_utf8_identity_and_literal_percent(self):
        from starlette.datastructures import Headers
        fields = [(b"x-identity-token", b"b" * 48), (b"x-authentik-uid", b"1"),
                  (b"x-authentik-name", "홍길동 100%".encode())]
        with patch.object(web, "IDENTITY_TOKEN", "b" * 48), patch.object(web, "IDENTITY_ENCODING", "raw"):
            self.assertEqual(web.trusted_identity(Headers(raw=fields))["name"], "홍길동 100%")

    def test_forwarded_identity_can_be_enabled_for_existing_proxy(self):
        from starlette.datastructures import Headers
        headers = Headers(raw=[(b"x-authentik-uid", b"u1"), (b"x-authentik-name", b"Alice")])
        with patch.object(web, "IDENTITY_TOKEN", ""), patch.object(web, "TRUST_FORWARDED_IDENTITY", True):
            self.assertEqual(web.trusted_identity(headers)["uid"], "u1")
        with patch.object(web, "IDENTITY_TOKEN", "x" * 48), patch.object(web, "TRUST_FORWARDED_IDENTITY", True):
            self.assertIsNone(web.trusted_identity(headers))

    def test_history_endpoint_is_authenticated_and_validates_range(self):
        self.assertEqual(self.client.get("/gpu-history").status_code, 403)
        self.assertEqual(self.client.get("/gpu-history?seconds=5", headers=self.headers).status_code, 400)
        self.request.return_value = {"ok": True, "data": {"start": 0, "end": 600, "values": [None, 80]}}
        self.request.side_effect = None
        response = self.client.get("/gpu-history?seconds=600", headers=self.headers)
        self.assertEqual(response.json()["values"], [None, 80])
        self.request.assert_called_once_with({"action": "history", "seconds": 600})

    def test_model_management_requires_authentication_csrf_and_confirmation(self):
        self.assertEqual(self.client.get('/models').status_code, 403)
        self.assertEqual(self.client.post('/models/delete', headers=self.headers, json={'name': 'test.gguf', 'confirm': True}).status_code, 403)
        headers = self.model_headers(csrf=True)
        self.assertEqual(self.client.post('/models/delete', headers=headers, json={'name': 'test.gguf', 'confirm': False}).status_code, 400)
        self.assertNotIn('model-delete', [call.args[0]['action'] for call in self.request.call_args_list])

    def test_service_filters_model_page_and_gpu_summary_are_present(self):
        headers = self.model_headers()
        response = self.client.get('/', headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="gpu-activity-title"', response.text)
        self.assertIn('id="gpu-history-card"', response.text)
        self.assertIn('href="/models/manage"', response.text)
        listing = self.client.get('/services', headers=self.headers)
        self.assertIn('id="service-category"', listing.text)
        self.assertIn('id="service-type"', listing.text)
        models = self.client.get('/models/manage', headers=headers)
        self.assertIn('id="model-page"', models.text)
        self.assertIn('id="model-search"', models.text)
        self.assertIn('id="model-download"', models.text)

    def test_unconfigured_or_wrong_proxy_token_rejected(self):
        with patch.object(web, "PROXY_TOKEN", ""):
            self.assertEqual(self.client.get("/", headers=self.headers).status_code, 403)
        self.assertEqual(self.client.get("/", headers={"X-Portal-Token": "wrong"}).status_code, 403)

    def test_csrf_missing_or_cross_origin_rejected(self):
        body = {"name": "test.gguf", "confirm": True}
        self.assertEqual(self.client.post("/models/delete", headers=self.headers, json=body).status_code, 403)
        headers = self.csrf_headers()
        headers["Origin"] = "https://evil.example"
        self.assertEqual(self.client.post("/models/delete", headers=headers, json=body).status_code, 403)

    def test_portal_has_no_direct_service_control(self):
        headers = self.csrf_headers()
        self.request.reset_mock()
        for action in ("start", "stop", "switch"):
            for service in ("gpu-smoke", "comfyui", "studio", "llamacpp"):
                response = self.client.post(f"/services/{service}/{action}", headers=headers, json={"confirm": True})
                self.assertIn(response.status_code, (404, 405))
        self.request.assert_not_called()
        self.assertFalse([route.path for route in web.app.routes if "{action}" in route.path and route.path.startswith("/services")])
        for page in ("/", "/services", "/services/comfyui"):
            html = self.client.get(page, headers=self.headers).text
            self.assertNotIn("hx-post", html)
            self.assertNotIn("/start", html)

    def test_gpu_absence_and_controller_failure_render_unknown_not_fake_values(self):
        with patch.object(web, "controller_request", side_effect=OSError("SECRET_PATH")):
            response = self.client.get("/", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Controller 연결 확인 필요", response.text)
        self.assertIn("확인 불가", response.text)
        self.assertNotIn("SECRET_PATH", response.text)
        self.assertNotIn("<strong>0%</strong>", response.text)
        self.assertNotIn("<meter ", response.text)

    def test_dashboard_shows_external_gpu_container_without_controls(self):
        self.data["external_gpu"] = {"containers": [{"name": "sage-test", "processes": 1}], "unknown_processes": 0}
        response = self.client.get("/", headers=self.headers)
        self.assertIn("등록되지 않은 컨테이너 · GPU", response.text)
        self.assertIn("sage-test", response.text)
        self.assertNotIn('hx-post="/services/sage-test/', response.text)

    def test_dashboard_names_gpu_assigned_container_without_claiming_a_process(self):
        self.data["external_gpu"] = {"containers": [{"name": "bitda-test", "processes": 0}], "unknown_processes": 0}
        response = self.client.get("/", headers=self.headers)
        self.assertIn("bitda-test · GPU 할당됨", response.text)
        self.assertNotIn("프로세스 0개", response.text)

    def test_activity_card_separates_summary_users_and_unknown_work(self):
        self.data["active_gpu"] = ["comfyui"]
        self.data["services"]["comfyui"] = {
            "state": "busy", "reason": "진행 중인 작업이 있습니다.",
            "started_at": "2026-11-29T00:00:00Z",
            "activity": {"active_users": [{"uid": "1", "name": "홍길동", "running": 1, "queued": 0},
                                          {"uid": "2", "name": "김민수", "running": 0, "queued": 2}],
                         "unknown_running": 0, "unknown_queued": 1},
        }
        response = self.client.get("/", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn("가동 시간", response.text)
        self.assertIn("실행 1 · 대기 3", response.text)
        self.assertIn("홍길동", response.text)
        self.assertIn("김민수", response.text)
        self.assertIn("사용자 미확인", response.text)
        card = response.text.split('<div class="gpu-work-card">', 1)[1].split("</section>", 1)[0]
        self.assertIn('class="gpu-work-summary"', card)
        self.assertIn('class="service-activity"', card)

    def test_llama_backend_busy_is_not_presented_as_idle(self):
        self.data["active_gpu"] = ["llamacpp"]
        self.data["services"]["llamacpp"] = {
            "state": "busy", "reason": "작업 중", "can_stop": False,
            "activity": {"active_users": [], "unknown_active_requests": 0, "backend_unattributed_busy": True},
        }
        response = self.client.get("/", headers=self.headers)
        self.assertIn("백엔드 작업 상태 확인 중", response.text)
        self.assertNotIn("현재 유휴 상태", response.text)

    def test_dashboard_shows_resource_usage_bars_and_percentages(self):
        self.data["metrics"] = {
            "gpu": {"name": "Tesla V100", "utilization": 0, "memory_used": 6144, "memory_total": 16384},
            "cpu_percent": 8, "ram_used_mib": 8192, "ram_total_mib": 16384,
        }
        response = self.client.get("/status", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        for label, value, text in (("GPU 사용률", 0.0, "0%"), ("GPU 메모리 (VRAM)", 37.5, "37.5%"),
                                   ("시스템 메모리 (RAM)", 50.0, "50%")):
            self.assertIn(f'aria-label="{label}" min="0" max="100" value="{value}"', response.text)
            self.assertIn(f"<strong>{text}</strong>", response.text)
        self.assertIn("6.0 / 16.0 GB", response.text)
        self.assertIn("CPU 8%", response.text)

    def test_invalid_memory_capacity_leaves_percentage_unavailable(self):
        self.data["metrics"] = {"gpu": {"memory_used": 2048, "memory_total": 0}, "ram_total_mib": 8192}
        response = self.client.get("/status", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("<meter ", response.text)
        self.assertEqual(response.text.count("용량 확인 불가"), 2)

    def test_controller_timeout_retains_timestamped_metrics_without_controls(self):
        self.data["collected_at"] = "2026-11-26T01:02:03+00:00"
        self.data["metrics"] = {"ram_used_mib": 256, "ram_total_mib": 1024}
        self.client.get("/", headers=self.headers)
        with patch.object(web, "controller_request", side_effect=TimeoutError):
            for _ in range(2):
                web._cache_until = 0
                html = self.client.get("/status", headers=self.headers).text
                self.assertIn("<strong>25%</strong>", html)
                self.assertIn("마지막 수집값", html)
                self.assertIn(self.data["collected_at"], html)
                self.assertNotIn("hx-post=", html)

    def test_large_body_and_forged_confirmation_rejected(self):
        headers = self.model_headers(csrf=True)
        self.request.reset_mock()
        self.assertEqual(self.client.post("/models/delete", headers=headers, content="x" * 4096).status_code, 400)
        self.assertEqual(self.client.post("/models/delete", headers=headers, json={"name": "a.gguf", "confirm": "yes"}).status_code, 400)
        self.assertEqual(self.client.post("/models/delete", headers=headers, json={"name": "a.gguf", "confirm": 1}).status_code, 400)
        self.assertFalse([call for call in self.request.call_args_list if call.args[0]["action"] == "model-delete"])

    def test_collected_time_uses_host_timestamp_in_korea_time(self):
        self.data["collected_at"] = "2026-11-26T01:02:03+00:00"
        response = self.client.get("/", headers=self.headers)
        self.assertIn("2026-11-26 10:02:03 KST", response.text)
        self.assertIn('datetime="2026-11-26T01:02:03+00:00"', response.text)

    def test_missing_collection_time_is_not_replaced_by_current_time(self):
        response = self.client.get("/", headers=self.headers)
        self.assertIn("수집 시각 확인 불가", response.text)
        self.assertNotIn("<time ", response.text)

    def test_spinner_renders_only_while_starting_or_stopping(self):
        for state in ("starting", "stopping", "ready", "stopped", "busy"):
            with self.subTest(state=state):
                self.data["services"]["gpu-smoke"]["state"] = state
                web._cache_until = 0
                response = self.client.get("/status", headers=self.headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual('class="status-spinner"' in response.text, state in {"starting", "stopping"})

    def test_dashboard_polling_is_cached_across_requests(self):
        for _ in range(3):
            self.assertEqual(self.client.get("/status", headers=self.headers).status_code, 200)
        self.request.assert_called_once_with({"action": "snapshot"})

    def test_unready_service_link_disabled_and_templates_escape_text(self):
        definition = web.SETTINGS["services"]["gpu-smoke"]
        with patch.dict(definition, {"url": "https://ai.example", "description": "<script>bad()</script>"}):
            response = self.client.get("/services", headers=self.headers)
        self.assertNotIn('href="https://ai.example"', response.text)
        self.assertIn("&lt;script&gt;", response.text)
        origins = web.SETTINGS.get("embed_origins", [])
        ancestors = "'self' " + " ".join(origins) if origins else "'none'"
        self.assertIn(f"frame-ancestors {ancestors};", response.headers["content-security-policy"])

    def test_loopback_healthcheck_remains_available(self):
        response = self.client.get("http://127.0.0.1:8080/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_host_header_restricted(self):
        self.assertEqual(self.client.get("/", headers={**self.headers, "Host": "evil.example"}).status_code, 400)

    def test_gpu_log_page_renders_tail_and_resume_cursor(self):
        headers = self.model_headers()
        self.request.side_effect = None
        self.request.return_value = {"ok": True, "lease_id": 12,
                                     "lines": [{"ts": 1767225601000000, "text": "hello <b>"},
                                               {"ts": 1767225601000000, "text": "second"}],
                                     "running": True, "exit_code": 0}
        response = self.client.get("/platform/gpu-logs/12?from=jobs", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn("hello &lt;b&gt;", response.text)
        self.assertIn('data-cursor-us="1767225601000000"', response.text)
        self.assertIn('data-cursor-seen="2"', response.text)
        self.assertIn("/platform/gpu-logs/12/stream", response.text)
        self.assertIn("실행 중", response.text)
        self.assertIn('href="/platform/jobs"', response.text)
        payload = self.request.call_args.args[0]
        self.assertEqual(payload["action"], "platform-gpu-log-tail")
        self.assertEqual(payload["data"], {"lease_id": 12})

    def test_gpu_log_page_rejects_bad_input_and_reports_failures(self):
        headers = self.model_headers()
        self.request.side_effect = None
        self.request.return_value = {"ok": True, "lines": [], "running": True, "exit_code": 0}
        self.assertEqual(self.client.get("/platform/gpu-logs/01", headers=headers).status_code, 400)
        self.assertEqual(self.client.get("/platform/gpu-logs/12?from=admin", headers=headers).status_code, 400)
        self.request.return_value = {"ok": False, "code": "unavailable", "message": "로그를 확인할 수 없습니다."}
        self.assertEqual(self.client.get("/platform/gpu-logs/12", headers=headers).status_code, 503)
        self.request.return_value = {"ok": False, "code": "forbidden", "message": "작업을 볼 권한이 없습니다."}
        self.assertEqual(self.client.get("/platform/gpu-logs/12", headers=headers).status_code, 403)
        self.request.reset_mock()
        self.assertEqual(self.client.get("/platform/gpu-logs/12", headers=self.headers).status_code, 403)
        self.request.assert_not_called()

    def test_gpu_log_stream_emits_frames_and_ends_when_container_exits(self):
        headers = self.model_headers()
        self.request.side_effect = None
        self.request.return_value = {"ok": True, "lease_id": 12, "lines": [{"ts": 5, "text": "done work"}],
                                     "running": False, "exit_code": 0}
        response = self.client.get("/platform/gpu-logs/12/stream", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"].split(";")[0], "text/event-stream")
        self.assertEqual(response.headers["x-accel-buffering"], "no")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn('"type": "lines"', response.text)
        self.assertIn('"type": "done"', response.text)
        payload = self.request.call_args.args[0]
        self.assertEqual(payload["action"], "platform-gpu-log-tail")
        self.assertEqual(payload["data"], {"lease_id": 12})

    def test_gpu_log_stream_resumes_from_cursor_and_validates_it(self):
        headers = self.model_headers()
        self.request.side_effect = None
        self.request.return_value = {"ok": True, "lease_id": 12, "lines": [], "running": False, "exit_code": 0}
        response = self.client.get("/platform/gpu-logs/12/stream?after=1767225601000000&seen=2", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.request.call_args.args[0]["data"], {"lease_id": 12, "after": 1767225601000000})
        self.request.reset_mock()
        self.assertEqual(self.client.get("/platform/gpu-logs/12/stream?after=0&seen=0", headers=headers).status_code, 400)
        self.assertEqual(self.client.get("/platform/gpu-logs/12/stream?after=abc", headers=headers).status_code, 400)
        self.assertEqual(self.client.get("/platform/gpu-logs/12/stream?seen=1", headers=headers).status_code, 400)
        self.request.assert_not_called()
        self.request.return_value = {"ok": False, "code": "unavailable", "message": "로그를 확인할 수 없습니다."}
        self.assertIn('"type": "error"', self.client.get("/platform/gpu-logs/12/stream", headers=headers).text)


class GpuLogTailTests(unittest.TestCase):
    """The stream resume point: --since repeats the boundary timestamp and rows can share it."""

    def setUp(self):
        import platform_ui
        self.merge = platform_ui.merge_log_tail

    def test_first_batch_sets_the_resume_point(self):
        lines = [{"ts": 5, "text": "a"}, {"ts": 5, "text": "b"}, {"ts": 7, "text": "c"}]
        emitted, cursor, seen = self.merge(None, 0, lines)
        self.assertEqual([item["text"] for item in emitted], ["a", "b", "c"])
        self.assertEqual((cursor, seen), (7, 1))

    def test_boundary_rows_already_on_screen_are_skipped(self):
        lines = [{"ts": 7, "text": "c"}, {"ts": 7, "text": "d"}, {"ts": 9, "text": "e"}]
        emitted, cursor, seen = self.merge(7, 1, lines)
        self.assertEqual([item["text"] for item in emitted], ["d", "e"])
        self.assertEqual((cursor, seen), (9, 1))

    def test_a_grown_boundary_group_and_repeated_polls_stay_exact(self):
        emitted, cursor, seen = self.merge(7, 2, [{"ts": 7, "text": "c"}, {"ts": 7, "text": "d"}])
        self.assertEqual(emitted, [])
        self.assertEqual((cursor, seen), (7, 2))
        lines = [{"ts": 7, "text": "c"}, {"ts": 7, "text": "d"}, {"ts": 7, "text": "f"}]
        emitted, cursor, seen = self.merge(7, 2, lines)
        self.assertEqual([item["text"] for item in emitted], ["f"])
        self.assertEqual((cursor, seen), (7, 3))

    def test_empty_replies_never_move_the_resume_point(self):
        self.assertEqual(self.merge(None, 0, []), ([], None, 0))
        self.assertEqual(self.merge(7, 2, []), ([], 7, 2))


if __name__ == "__main__":
    unittest.main()
