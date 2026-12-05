#!/usr/bin/env python3
"""Root-owned, bounded JSON-line API over a permission-restricted Unix socket."""

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timezone
import importlib.util
import io
import json
import logging
import math
import os
import shutil
from pathlib import Path
import re
import socketserver
import subprocess
import threading
import time

from service_config import load_yaml, portal_spec, validate_portal
from platform_api import Dispatcher
from platform_web_runtime import verify_member_web_stopped
from service_runtime import ControlRefused, container_state, idle_for
from model_manager import ModelManager

ROOT = Path(__file__).resolve().parents[1]
module_spec = importlib.util.spec_from_file_location("gpu_switch", ROOT / "scripts/gpu-switch.py")
gpu = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(gpu)
LOG = logging.getLogger("gnuvil.controller")
IDLE_STOP = "idle-stop"
IDLE_RETRY_SECONDS = 60
HISTORY_RANGES = {600, 1800, 3600, 21600, 86400, 604800}
HISTORY_INTERVAL = 10
DOCKER_CGROUP = re.compile(r"(?:^|/)(?:docker-|docker/)([0-9a-f]{64})(?:\.scope|/|$)")


def valid_actor(actor):
    if actor is None:
        return True
    if not isinstance(actor, dict) or set(actor) != {"uid", "name", "username"}:
        return False
    return (bool(actor["uid"]) and bool(actor["name"])
            and all(isinstance(v, str) and len(v) <= 256
                    and not any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in v)
                    for v in actor.values()))


def external_gpu_containers(registered_ids, *, run=None, proc_root=Path("/proc")):
    """Read GPU PIDs and match Docker cgroups; never infer ownership from a name."""
    if registered_ids is None:
        return None
    run = run or gpu.run
    try:
        raw = run(("nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader,nounits"), timeout=3)
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if len(lines) > 128 or any(not line.isascii() or not line.isdecimal() or int(line) <= 0 for line in lines):
            raise ValueError("Invalid GPU process list")
        pids = set(lines)
        if not pids:
            return {"containers": [], "unknown_processes": 0}
        listing = run((*gpu.DOCKER, "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"), timeout=3)
        names = {}
        for row in listing.splitlines():
            container_id, name = row.split("\t", 1)
            if (re.fullmatch(r"[0-9a-f]{64}", container_id)
                    and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name)):
                names[container_id] = name
        found, unknown = {}, 0
        for pid in pids:
            try:
                cgroup = (proc_root / pid / "cgroup").read_text()
                match = DOCKER_CGROUP.search(cgroup)
                container_id = match.group(1) if match else None
            except (OSError, UnicodeError):
                container_id = None
            if container_id in registered_ids:
                continue
            if container_id not in names:
                unknown += 1
                continue
            name = names[container_id]
            found[name] = found.get(name, 0) + 1
        containers = [{"name": name, "processes": count} for name, count in sorted(found.items())[:16]]
        unknown += sum(count for name, count in sorted(found.items())[16:])
        return {"containers": containers, "unknown_processes": unknown}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def system_metrics(previous_cpu=None):
    result = {"gpu": None, "cpu_percent": None, "ram_used_mib": None, "ram_total_mib": None,
              "storage_used_mib": None, "storage_total_mib": None}
    try:
        rows = list(csv.reader(io.StringIO(gpu.run((
            "nvidia-smi", "--query-gpu=name,utilization.gpu,temperature.gpu,memory.used,memory.total,power.draw",
            "--format=csv,noheader,nounits",
        ), timeout=3))))
        if len(rows) != 1 or len(rows[0]) != 6:
            raise ValueError("Expected one GPU")
        row = [cell.strip() for cell in rows[0]]
        def number(value):
            try:
                return float(value)
            except ValueError:
                return None
        result["gpu"] = dict(zip(("name", "utilization", "temperature", "memory_used", "memory_total", "power"),
                                 [row[0], *(number(value) for value in row[1:])]))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        values = [int(value) for value in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
        current = (sum(values), values[3] + values[4])
        if previous_cpu and current[0] > previous_cpu[0]:
            result["cpu_percent"] = round(100 * (1 - (current[1] - previous_cpu[1]) / (current[0] - previous_cpu[0])), 1)
        previous_cpu = current
        memory = {line.split(":")[0]: int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines()}
        result["ram_total_mib"] = round(memory["MemTotal"] / 1024)
        result["ram_used_mib"] = round((memory["MemTotal"] - memory["MemAvailable"]) / 1024)
    except (OSError, ValueError, KeyError, IndexError):
        pass
    try:
        data_root = os.environ.get("GNUVIL_DATA_ROOT", "/srv/ai-data")
        if os.path.ismount(data_root):
            disk = shutil.disk_usage(data_root)
            result["storage_total_mib"] = disk.total // (1024 * 1024)
            result["storage_used_mib"] = disk.used // (1024 * 1024)
    except (OSError, ValueError):
        pass
    return result, previous_cpu


class Controller:
    def __init__(self, *, start_sampler=True):
        self.platform = Dispatcher(
            os.environ.get("PLATFORM_STATE_PATH", "/srv/ai-data/state/platform/platform.sqlite3"),
            load_yaml(ROOT / "configs/platform-policy.yaml"), os.environ.get("PLATFORM_IDENTITY_TOKEN", ""),
            web_stopped=verify_member_web_stopped)
        self.policy = gpu.read_policy()
        self.compose = gpu.compose_config()
        gpu.validate_compose(self.policy, self.compose)
        self.portal = validate_portal(load_yaml(ROOT / "configs/portal.yaml"), self.policy, self.compose)
        if os.environ.get("PLATFORM_DISCORD_CLIENT_ID") or os.environ.get("PLATFORM_DISCORD_CLIENT_SECRET"):
            from platform_discord import DiscordOAuth
            try:
                self.platform.discord_oauth = DiscordOAuth(os.environ.get("PLATFORM_DISCORD_CLIENT_ID", ""),
                    os.environ.get("PLATFORM_DISCORD_CLIENT_SECRET", ""), self.portal["public_origin"])
            except ValueError:
                logging.getLogger("gnuvil.controller").error("Discord OAuth configuration unavailable")
        self.idle_shutdowns = {}
        for key, service in self.portal["services"].items():
            spec = portal_spec(service, self.policy)
            if spec["idle_shutdown_seconds"] is not None:
                self.idle_shutdowns[key] = spec["idle_shutdown_seconds"]
        self.idle_retry_at = {}
        self.project = self.compose["name"]
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="service-control")
        self.operation_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.cache_lock = threading.Lock()
        self.operation = None
        self.errors = {}
        self.notice = None
        self.started_by = {}
        self.last_control = {}
        self.cache = None
        self.cache_time = 0
        self.cpu_sample = None
        self.gpu_history = deque(maxlen=604800 // HISTORY_INTERVAL + 1)
        self.models = ModelManager()
        self.sampler_stop = threading.Event()
        if start_sampler:
            self.platform.start_cpu_worker()
            self.platform.start_gpu_worker(gpu, self.policy, project=self.project, compose=self.compose)
            self.platform.start_image_worker()
            self.platform.configure_web_runtime()
            threading.Thread(target=self.sample, daemon=True, name="host-sampler").start()

    def refresh(self):
        # Slow host commands run in a sampler, never in a web/Unix-socket request.
        states = {}
        group_states = {}
        for key, service in self.portal["services"].items():
            spec = portal_spec(service, self.policy)
            targets = tuple(spec["targets"])
            if targets in group_states:
                states[key] = group_states[targets]
                continue
            try:
                states[key] = container_state(gpu.run, gpu.DOCKER, self.project,
                                              spec, gpu.container_ids)
            except Exception:
                states[key] = {"state": "unknown", "reason": "서비스 상태를 확인할 수 없습니다.", "can_stop": False}
            group_states[targets] = states[key]
        try:
            active_gpu, registered_ids = [], set()
            for name in self.policy["services"]:
                ids = gpu.active_containers(self.project, portal_spec({"gpu_service": name}, self.policy)["targets"])
                if ids:
                    active_gpu.append(name)
                    registered_ids.update(ids)
        except Exception:
            active_gpu, registered_ids = None, None
        external_gpu = external_gpu_containers(registered_ids)
        metrics, self.cpu_sample = system_metrics(self.cpu_sample)
        with self.cache_lock:
            now = int(time.time())
            bucket = now // HISTORY_INTERVAL * HISTORY_INTERVAL
            value = (metrics.get("gpu") or {}).get("utilization")
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100:
                value = None
            if self.gpu_history and bucket < self.gpu_history[-1][0]:
                self.gpu_history.clear()
            if self.gpu_history and bucket == self.gpu_history[-1][0]:
                previous = self.gpu_history[-1][1]
                self.gpu_history[-1] = (bucket, max(previous, value) if previous is not None and value is not None else previous if value is None else value)
            else:
                self.gpu_history.append((bucket, value))
            while self.gpu_history and self.gpu_history[0][0] < now - 604800:
                self.gpu_history.popleft()
            self.cache = {"services": states, "metrics": metrics, "active_gpu": active_gpu, "external_gpu": external_gpu,
                          "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            self.cache_time = time.monotonic()
        self.schedule_idle_shutdown(states)

    def history(self, seconds):
        if type(seconds) is not int or seconds not in HISTORY_RANGES:
            raise ValueError("Invalid history range")
        end = int(time.time())
        start = end - seconds
        count = min(360, seconds // HISTORY_INTERVAL)
        values = [None] * count
        with self.cache_lock:
            for timestamp, value in self.gpu_history:
                if start <= timestamp <= end and value is not None:
                    index = min(count - 1, (timestamp - start) * count // seconds)
                    values[index] = value if values[index] is None else max(values[index], value)
        return {"start": start, "end": end, "values": values}

    def schedule_idle_shutdown(self, states):
        for key, seconds in self.idle_shutdowns.items():
            state = states[key]
            if state["state"] != "ready" or not state["can_stop"] or not idle_for(state, seconds):
                continue
            now = time.monotonic()
            if now < self.idle_retry_at.get(key, 0):
                continue
            result = self.queue_operation(key, IDLE_STOP, False)
            if result["ok"]:
                self.idle_retry_at[key] = now + IDLE_RETRY_SECONDS
                break

    def sample(self):
        while not self.sampler_stop.is_set():
            try:
                self.refresh()
            except Exception:
                LOG.warning("host sampling failed")
            self.sampler_stop.wait(2)

    def start_block_reason(self, key, states, active_gpu):
        service = self.portal["services"][key]
        if "gpu_service" not in service:
            return ""
        if active_gpu is None:
            return "GPU 서비스 상태를 확인할 수 없어 시작할 수 없습니다."
        for other in active_gpu:
            if other == service["gpu_service"]:
                continue
            definition = next((value for value in self.portal["services"].values()
                               if value.get("gpu_service") == other), {})
            label = definition.get("name", other)
            spec = portal_spec({"gpu_service": other}, self.policy)
            if spec["mode"] == "job":
                return f"{label} 작업이 실행 중이어서 전환할 수 없습니다."
            if not (spec.get("probe_url") or spec.get("probe_socket")):
                return f"{label}의 안전한 종료를 확인할 수 없어 전환할 수 없습니다."
            other_state = next((states[other_key] for other_key, value in self.portal["services"].items()
                                if value.get("gpu_service") == other), {})
            if not other_state.get("can_stop", False):
                return f"{label}이 작업 중이거나 작업 상태를 확인할 수 없어 전환할 수 없습니다."
        return ""

    def snapshot(self):
        with self.cache_lock:
            fresh = self.cache is not None and time.monotonic() - self.cache_time < 10
            snapshot = dict(self.cache) if fresh else {
                "services": {key: {"state": "unknown", "reason": "호스트 상태를 확인할 수 없습니다.", "can_stop": False}
                             for key in self.portal["services"]},
                "metrics": (self.cache or {}).get("metrics", {}),
                "collected_at": (self.cache or {}).get("collected_at"),
            }
            snapshot["stale"] = not fresh
        with self.state_lock:
            states = {key: dict(value) for key, value in snapshot["services"].items()}
            for key, message in self.errors.items():
                states[key]["reason"] = message
                states[key]["state"] = "error"
                states[key]["can_stop"] = False
            if self.operation:
                key, action = self.operation
                stopping = action in {"stop", IDLE_STOP}
                phase = "stopping" if stopping else "starting"
                if not stopping and portal_spec(self.portal["services"][key], self.policy)["mode"] == "job" and states[key]["state"] == "busy":
                    phase = "busy"
                group = self.portal["services"][key].get("gpu_service")
                for card, state in states.items():
                    if card == key or (group and self.portal["services"][card].get("gpu_service") == group):
                        state.update(state=phase, can_stop=False,
                                     reason="일회성 작업이 실행 중입니다. 완료될 때까지 기다려 주세요." if phase == "busy" else "요청을 처리하고 있습니다. 잠시 기다려 주세요.")
            for key, state in states.items():
                instance_id = state.pop("_instance_id", None)
                instance_started_at = state.pop("_instance_started_at", None)
                companion_activities = state.pop("_companion_activities", {})
                if key in companion_activities:
                    state["activity"] = companion_activities[key]
                group = self.portal["services"][key].get("gpu_service", key)
                if instance_id and isinstance(instance_started_at, str) and not snapshot["stale"]:
                    try:
                        datetime.fromisoformat(instance_started_at.replace("Z", "+00:00"))
                        state["started_at"] = instance_started_at
                    except ValueError:
                        pass
                if group in self.last_control:
                    state["last_control"] = self.last_control[group]
                started = self.started_by.get(group)
                if (started and instance_id == started["instance_id"] and instance_started_at == started["started_at"]
                        and not snapshot["stale"]):
                    state["started_by"] = started["actor"]
                reason = self.start_block_reason(key, states, snapshot.get("active_gpu"))
                state["start_reason"] = reason
                state["can_start"] = state["state"] in {"stopped", "error"} and not reason and self.operation is None
            snapshot["services"] = states
            snapshot["operation"] = self.operation
            snapshot["notice"] = self.notice[0] if self.notice and time.monotonic() - self.notice[1] < 15 else None
        return snapshot

    def submit(self, key, action, confirm, actor=None):
        if key not in self.portal["services"] or action not in {"start", "stop", "switch"} or type(confirm) is not bool or not valid_actor(actor):
            raise ValueError("등록되지 않은 서비스 또는 허용되지 않은 요청입니다.")
        with self.state_lock:
            group = self.portal["services"][key].get("gpu_service", key)
            self.last_control[group] = {"action": action, "actor": actor}
        LOG.info("operation requested: service=%s action=%s actor_uid=%s", key, action,
                 actor["uid"] if actor else "unknown")
        return self.queue_operation(key, action, confirm, actor) if actor else self.queue_operation(key, action, confirm)

    def queue_operation(self, key, action, confirm, actor=None):
        if not self.operation_lock.acquire(blocking=False):
            with self.state_lock:
                if self.operation == (key, action):
                    return {"ok": True, "message": "이미 같은 요청을 처리하고 있습니다."}
            return {"ok": False, "message": "다른 서비스 제어가 진행 중입니다. 잠시 후 다시 시도하세요."}
        with self.state_lock:
            self.operation = (key, action)
            self.errors.pop(key, None)
            self.notice = None
        self.worker.submit(self.execute, key, action, confirm, actor)
        return {"ok": True, "message": "요청을 접수했습니다. 진행 상태가 자동으로 갱신됩니다."}

    def execute(self, key, action, confirm, actor=None):
        try:
            service = self.portal["services"][key]
            spec = portal_spec(service, self.policy)
            gpu_service = "gpu_service" in service
            if action == IDLE_STOP:
                seconds = self.idle_shutdowns[key]
                stopped = gpu.control_registered_service(self.project, spec, self.policy, self.compose, "stop",
                                                          gpu_service=gpu_service, min_idle_seconds=seconds,
                                                          guard=(lambda: self.platform.guard_builtin_gpu("stop")) if gpu_service else None)
                if stopped:
                    with self.state_lock:
                        self.notice = (f"{service['name']} 서비스가 유휴 시간 기준에 따라 종료되었습니다.", time.monotonic())
                    LOG.info("idle shutdown completed: service=%s threshold_seconds=%d", key, seconds)
            elif gpu_service and action != "stop":
                started = gpu.transition(self.project, service["gpu_service"], self.policy, self.compose,
                                         safe=True, confirm_switch=confirm,
                                         guard=lambda: self.platform.guard_builtin_gpu(action))
            else:
                started = gpu.control_registered_service(self.project, spec, self.policy, self.compose, action,
                                                         gpu_service=gpu_service,
                                                         guard=(lambda: self.platform.guard_builtin_gpu(action)) if gpu_service else None)
            if action in {"start", "switch"} and started and spec["mode"] == "service":
                try:
                    ids = gpu.container_ids(self.project, spec["targets"][0], running=True)
                    if len(ids) == 1:
                        raw = gpu.run((*gpu.DOCKER, "inspect", "--format", "{{.State.StartedAt}}", ids[0])).strip()
                        datetime.fromisoformat(raw.replace("Z", "+00:00"))
                        with self.state_lock:
                            self.started_by[service.get("gpu_service", key)] = {"instance_id": ids[0], "actor": actor,
                                                                                 "started_at": raw}
                except (OSError, ValueError, subprocess.SubprocessError):
                    LOG.warning("service start attribution unavailable: service=%s", key)
            LOG.info("operation completed: service=%s action=%s actor_uid=%s", key, action,
                     actor["uid"] if actor else "unknown")
        except ControlRefused as error:
            if action != IDLE_STOP:
                with self.state_lock:
                    self.notice = (str(error), time.monotonic())
            LOG.info("operation refused: service=%s action=%s actor_uid=%s", key, action,
                     actor["uid"] if actor else "unknown")
        except Exception as error:
            # Never serialize subprocess stderr, paths or probe bodies to a browser.
            message = str(error) if isinstance(error, RuntimeError) else "제어 작업에 실패했습니다. 운영자가 Controller 로그를 확인해야 합니다."
            with self.state_lock:
                self.errors[key] = message
            LOG.warning("operation failed: service=%s action=%s actor_uid=%s type=%s", key, action,
                        actor["uid"] if actor else "unknown", type(error).__name__)
        finally:
            with self.state_lock:
                self.operation = None
            self.operation_lock.release()


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        try:
            payload = self.rfile.readline(4097)
            if len(payload) > 4096 or not payload.endswith(b"\n"):
                raise ValueError("Invalid payload")
            request = json.loads(payload)
            if request == {"action": "snapshot"}:
                result = {"ok": True, "data": self.server.controller.snapshot()}
            elif isinstance(request, dict) and request.get("action") in {"platform-catalog", "platform-list", "platform-admin-audit", "platform-builtin-gpu-access", "platform-web-route", "platform-web-status", "platform-web-start", "platform-web-stop", "platform-web-replace", "platform-web-logs", "platform-image-download-list", "platform-image-download-request", "platform-image-download-clear", "platform-local-images", "platform-registration-image", "platform-storage-status", "platform-gpu-queue", "platform-gpu-history", "platform-gpu-logs", "platform-gpu-cleanup", "platform-gpu-recover", "platform-gpu-recover-absent", "platform-gpu-request", "platform-gpu-cancel", "platform-gpu-extend", "platform-gpu-release", "platform-notification-settings", "platform-notification-update", "platform-notification-test", "platform-discord-status", "platform-discord-begin", "platform-discord-finish", "platform-discord-unlink", "platform-register", "platform-decide", "platform-update-image", "platform-update-settings", "platform-decide-image", "platform-inspect-image", "platform-preview-cpu", "platform-preview-web", "platform-cpu-submit", "platform-cpu-cancel", "platform-cpu-retry", "platform-cpu-logs", "platform-cpu-attest", "platform-gpu-attest", "platform-cpu-recover", "platform-cpu-cleanup", "platform-cpu-history", "platform-delete-request", "platform-delete-cancel", "platform-delete-decide"}:
                result = self.server.controller.platform.dispatch(request)
            elif isinstance(request, dict) and set(request) == {"action", "seconds"} and request["action"] == "history":
                result = {"ok": True, "data": self.server.controller.history(request["seconds"])}
            elif request == {"action": "models"}:
                result = {"ok": True, "data": self.server.controller.models.list()}
            elif isinstance(request, dict) and set(request) == {"action", "url"} and request["action"] == "model-inspect":
                self.server.controller.models.inspect(request["url"])
                result = {"ok": True}
            elif isinstance(request, dict) and set(request) == {"action", "name"} and request["action"] == "model-download":
                self.server.controller.models.download(request["name"])
                result = {"ok": True}
            elif isinstance(request, dict) and set(request) == {"action", "name", "confirm"} and request["action"] == "model-delete" and request["confirm"] is True:
                controller = self.server.controller
                with gpu.gpu_lock():
                    targets = portal_spec({"gpu_service": "llamacpp"}, controller.policy)["targets"]
                    if gpu.active_containers(controller.project, targets):
                        raise ValueError("모델 삭제 전 llama.cpp를 종료하세요.")
                    controller.models.delete(request["name"])
                result = {"ok": True}
            elif isinstance(request, dict) and set(request) == {"action", "service", "confirm"}:
                result = self.server.controller.submit(request["service"], request["action"], request["confirm"])
            elif isinstance(request, dict) and set(request) == {"action", "service", "confirm", "actor"}:
                result = self.server.controller.submit(request["service"], request["action"], request["confirm"], request["actor"])
            else:
                raise ValueError("Invalid action")
        except (ValueError, ControlRefused) as error:
            result = {"ok": False, "message": str(error)}
        except Exception:
            result = {"ok": False, "message": "허용되지 않은 요청이거나 Controller 조회에 실패했습니다."}
        try:
            self.wfile.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")
        except OSError:
            pass


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address, controller):
        self.controller = controller
        self.clients = threading.BoundedSemaphore(16)
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.clients.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.clients.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.clients.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", default="/run/gnuvil-ai/controller.sock")
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError("Controller must run under the managed systemd unit")
    os.umask(0o007)
    controller = Controller()
    path = Path(args.socket)
    if path.exists():
        if not path.is_socket():
            raise RuntimeError("Refusing to replace a non-socket path")
        path.unlink()
    with Server(str(path), controller) as server:
        os.chmod(path, 0o660)
        server.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
