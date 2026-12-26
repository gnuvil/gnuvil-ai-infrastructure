#!/usr/bin/env python3
"""Root-owned, bounded JSON-line API over a permission-restricted Unix socket."""

import argparse
from collections import deque
from contextlib import closing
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
import signal
import socketserver
import sqlite3
import subprocess
import threading
import time

from service_config import load_portal, load_yaml, portal_spec, validate_portal
from platform_api import Dispatcher
from platform_update import Mailbox
from platform_sandbox import RuntimeRefused, legacy_cpu_stopped
from platform_state import GPU_ACTIVE
from service_runtime import ControlRefused, container_state, idle_for
from model_manager import ModelManager

ROOT = Path(__file__).resolve().parents[1]
module_spec = importlib.util.spec_from_file_location("gpu_switch", ROOT / "scripts/gpu-switch.py")
gpu = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(gpu)
LOG = logging.getLogger("gnuvil.controller")
IDLE_RETRY_SECONDS = 60
HISTORY_RANGES = {600, 1800, 3600, 21600, 86400, 604800}
HISTORY_INTERVAL = 10
HISTORY_FLUSH_SECONDS = 60
DOCKER_CGROUP = re.compile(r"(?:^|/)(?:docker-|docker/)([0-9a-f]{64})(?:\.scope|/|$)")


def external_gpu_containers(registered_ids, assigned_ids=(), *, run=None, proc_root=Path("/proc")):
    """Report externally assigned containers and match compute PIDs by Docker cgroup."""
    if registered_ids is None:
        return None
    run = run or gpu.run
    external_ids = set(assigned_ids) - registered_ids
    try:
        raw = run(("nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader,nounits"), timeout=3)
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if len(lines) > 128 or any(not line.isascii() or not line.isdecimal() or int(line) <= 0 for line in lines):
            raise ValueError("Invalid GPU process list")
        pids = set(lines)
    except (OSError, ValueError, subprocess.SubprocessError):
        pids = None
    names = {}
    try:
        listing = (run((*gpu.DOCKER, "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"), timeout=3)
                   if pids or external_ids else "")
        for row in listing.splitlines():
            container_id, name = row.split("\t", 1)
            if (re.fullmatch(r"[0-9a-f]{64}", container_id)
                    and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name)):
                names[container_id] = name
    except (OSError, ValueError, subprocess.SubprocessError):
        names = {}
    if pids is None and not external_ids:
        return None
    found = {names[item]: 0 for item in external_ids if item in names}
    unknown = 0
    for pid in pids or ():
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
    return {"containers": containers, "unknown_processes": unknown,
            "unknown_containers": len(external_ids - names.keys()) + sum(count == 0 for _, count in sorted(found.items())[16:])}


def host_gpu_state(active_gpu, external, memory_used, idle_limit, assigned):
    if external and any(external.values()):
        return "external"
    memory_known = type(memory_used) in (int, float) and math.isfinite(memory_used) and memory_used >= 0
    if active_gpu or assigned or (memory_known and memory_used > idle_limit):
        return "occupied"
    if assigned is None or external is None or not memory_known:
        return "unknown"
    return "idle"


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
            legacy_stopped=legacy_cpu_stopped)
        if os.environ.get("PLATFORM_UPDATE_DIR"):
            self.platform.updater = Mailbox(os.environ["PLATFORM_UPDATE_DIR"])
        self.policy = gpu.read_policy()
        self.compose = gpu.compose_config()
        gpu.validate_compose(self.policy, self.compose)
        self.portal = validate_portal(load_portal(ROOT / "configs/portal.yaml"), self.policy, self.compose)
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
        self.cache = None
        self.cache_time = 0
        self.cpu_sample = None
        self.gpu_history = deque(maxlen=604800 // HISTORY_INTERVAL + 1)
        self.gpu_flushed_through = 0
        platform_state = Path(os.environ.get("PLATFORM_STATE_PATH", "/srv/ai-data/state/platform/platform.sqlite3"))
        self.gpu_history_db = Path(os.environ.get("GNUVIL_GPU_HISTORY_DB", platform_state.with_name("gpu-usage.sqlite3")))
        self.next_history_flush = time.monotonic() + HISTORY_FLUSH_SECONDS
        self.load_gpu_history()
        self.models = ModelManager()
        self.sampler_stop = threading.Event()
        if start_sampler:
            self.platform.start_gpu_worker(gpu, self.policy, project=self.project, compose=self.compose)
            self.platform.start_image_worker()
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
        assigned = None
        runtime = self.platform.gpu_runtime
        if runtime is not None and registered_ids is not None:
            try:
                with closing(runtime.store.connect()) as db:
                    managed = db.execute(f"""SELECT w.container_id FROM gpu_lease_workloads w
                        JOIN leases l ON l.id=w.lease_id WHERE l.status IN ({','.join('?' * len(GPU_ACTIVE))})""", GPU_ACTIVE)
                    registered_ids.update(row["container_id"] for row in managed)
                assigned = runtime._running_gpu_containers()
            except (OSError, RuntimeError, RuntimeRefused, ValueError, sqlite3.Error, subprocess.SubprocessError):
                pass  # Missing inventory must never be presented as an idle GPU.
        external_gpu = external_gpu_containers(registered_ids, assigned if assigned is not None else ())
        metrics, self.cpu_sample = system_metrics(self.cpu_sample)
        host_gpu = host_gpu_state(active_gpu, external_gpu, (metrics.get("gpu") or {}).get("memory_used"),
                                  self.policy["idle_memory_mib"], assigned)
        with self.cache_lock:
            now = int(time.time())
            bucket = now // HISTORY_INTERVAL * HISTORY_INTERVAL
            value = (metrics.get("gpu") or {}).get("utilization")
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100:
                value = None
            if self.gpu_history and bucket < self.gpu_history[-1][0]:
                self.gpu_history.clear()
                self.gpu_flushed_through = 0
            if self.gpu_history and bucket == self.gpu_history[-1][0]:
                previous = self.gpu_history[-1][1]
                self.gpu_history[-1] = (bucket, max(previous, value) if previous is not None and value is not None else previous if value is None else value)
            else:
                self.gpu_history.append((bucket, value))
            while self.gpu_history and self.gpu_history[0][0] < now - 604800:
                self.gpu_history.popleft()
            self.cache = {"services": states, "metrics": metrics, "active_gpu": active_gpu, "external_gpu": external_gpu,
                          "host_gpu": host_gpu, "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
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

    def load_gpu_history(self):
        """Restore persisted peaks so a controller restart does not erase the usage chart."""
        if not self.gpu_history_db.exists():
            return
        try:
            with closing(sqlite3.connect(self.gpu_history_db, timeout=5, isolation_level=None)) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS gpu_usage_history (
                    bucket INTEGER PRIMARY KEY, peak REAL)""")
                rows = db.execute("SELECT bucket, peak FROM gpu_usage_history WHERE bucket >= ? ORDER BY bucket",
                                  (int(time.time()) - 604800,)).fetchall()
            for bucket, peak in rows:
                self.gpu_history.append((bucket, peak))
            self.gpu_flushed_through = rows[-1][0] if rows else 0
        except (OSError, sqlite3.Error):
            LOG.warning("GPU usage history database unavailable; chart runs in memory only")

    def flush_gpu_history(self):
        """Persist peaks not yet written in one batched transaction; idle periods cost no writes."""
        with self.cache_lock:
            pending = [(bucket, peak) for bucket, peak in self.gpu_history if bucket > self.gpu_flushed_through]
            if not pending:
                return
            last = pending[-1][0]
        try:
            with closing(sqlite3.connect(self.gpu_history_db, timeout=5, isolation_level=None)) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS gpu_usage_history (
                    bucket INTEGER PRIMARY KEY, peak REAL)""")
                db.execute("BEGIN")
                db.executemany("""INSERT INTO gpu_usage_history(bucket, peak) VALUES(?, ?)
                    ON CONFLICT(bucket) DO UPDATE SET peak = COALESCE(max(gpu_usage_history.peak, excluded.peak),
                        gpu_usage_history.peak, excluded.peak)""", pending)
                db.execute("DELETE FROM gpu_usage_history WHERE bucket < ?", (int(time.time()) - 604800,))
                db.execute("COMMIT")
        except (OSError, sqlite3.Error):
            LOG.warning("GPU usage history flush failed; retrying on the next flush")
            return
        with self.cache_lock:
            self.gpu_flushed_through = max(self.gpu_flushed_through, last)

    def schedule_idle_shutdown(self, states):
        for key, seconds in self.idle_shutdowns.items():
            state = states[key]
            if state["state"] != "ready" or not state["can_stop"] or not idle_for(state, seconds):
                continue
            now = time.monotonic()
            if now < self.idle_retry_at.get(key, 0):
                continue
            if self.queue_idle_stop(key):
                self.idle_retry_at[key] = now + IDLE_RETRY_SECONDS
                break

    def sample(self):
        while not self.sampler_stop.is_set():
            try:
                self.refresh()
                if time.monotonic() >= self.next_history_flush:
                    self.next_history_flush = time.monotonic() + HISTORY_FLUSH_SECONDS
                    self.flush_gpu_history()
            except Exception:
                LOG.warning("host sampling failed")
            self.sampler_stop.wait(2)

    def host_gpu_state(self):
        with self.cache_lock:
            if self.cache is None or time.monotonic() - self.cache_time >= 10:
                return "unknown"
            return self.cache.get("host_gpu", "unknown")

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
                group = self.portal["services"][self.operation].get("gpu_service")
                for card, state in states.items():
                    if card == self.operation or (group and self.portal["services"][card].get("gpu_service") == group):
                        state.update(state="stopping", can_stop=False,
                                     reason="유휴 서비스를 안전하게 종료하고 있습니다.")
            for key, state in states.items():
                instance_id = state.pop("_instance_id", None)
                instance_started_at = state.pop("_instance_started_at", None)
                companion_activities = state.pop("_companion_activities", {})
                if key in companion_activities:
                    state["activity"] = companion_activities[key]
                if instance_id and isinstance(instance_started_at, str) and not snapshot["stale"]:
                    try:
                        datetime.fromisoformat(instance_started_at.replace("Z", "+00:00"))
                        state["started_at"] = instance_started_at
                    except ValueError:
                        pass
                # Shutdown eligibility stays inside the controller: the web has no stop button.
                state.pop("can_stop", None)
            snapshot["services"] = states
            snapshot["operation"] = self.operation
            snapshot["notice"] = self.notice[0] if self.notice and time.monotonic() - self.notice[1] < 15 else None
        return snapshot

    def queue_idle_stop(self, key):
        """The only controller-initiated change outside the lease scheduler: a safe idle stop."""
        if not self.operation_lock.acquire(blocking=False):
            return False
        with self.state_lock:
            self.operation = key
            self.errors.pop(key, None)
            self.notice = None
        self.worker.submit(self.idle_stop, key)
        return True

    def idle_stop(self, key):
        try:
            service = self.portal["services"][key]
            spec = portal_spec(service, self.policy)
            gpu_service = "gpu_service" in service
            seconds = self.idle_shutdowns[key]
            stopped = gpu.stop_registered_service(
                self.project, spec, self.policy,
                gpu_service=gpu_service, min_idle_seconds=seconds,
                guard=self.platform.guard_idle_stop if gpu_service else None)
            if stopped:
                with self.state_lock:
                    self.notice = (f"{service['name']} 서비스가 유휴 시간 기준에 따라 종료되었습니다.", time.monotonic())
                LOG.info("idle shutdown completed: service=%s threshold_seconds=%d", key, seconds)
        except ControlRefused:
            LOG.info("idle shutdown refused: service=%s", key)
        except Exception as error:
            # Never serialize subprocess stderr, paths or probe bodies to a browser.
            message = str(error) if isinstance(error, RuntimeError) else "유휴 종료에 실패했습니다. 운영자가 Controller 로그를 확인해야 합니다."
            with self.state_lock:
                self.errors[key] = message
            LOG.warning("idle shutdown failed: service=%s type=%s", key, type(error).__name__)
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
            elif isinstance(request, dict) and request.get("action") in {"platform-catalog", "platform-list", "platform-admin-audit", "platform-shared-list", "platform-shared-change", "platform-update-status", "platform-update-request", "platform-builtin-gpu-access", "platform-web-route", "platform-api-key-list", "platform-api-key-create", "platform-api-key-revoke", "platform-api-key-access", "platform-image-download-list", "platform-image-download-request", "platform-image-download-clear", "platform-local-images", "platform-registration-image", "platform-storage-status", "platform-gpu-queue", "platform-gpu-availability", "platform-gpu-preview", "platform-gpu-history", "platform-gpu-logs", "platform-gpu-log-tail", "platform-gpu-cleanup", "platform-gpu-recover", "platform-gpu-recover-absent", "platform-gpu-takedown", "platform-gpu-restart", "platform-gpu-request", "platform-gpu-sharing", "platform-gpu-q4lp", "platform-gpu-cancel", "platform-gpu-advance", "platform-gpu-extend", "platform-gpu-idle-keep", "platform-gpu-release", "platform-notification-settings", "platform-notification-update", "platform-notification-test", "platform-discord-status", "platform-discord-begin", "platform-discord-finish", "platform-discord-unlink", "platform-register", "platform-decide", "platform-update-image", "platform-update-settings", "platform-decide-image", "platform-inspect-image", "platform-gpu-attest", "platform-delete-request", "platform-delete-cancel", "platform-delete-decide"}:
                result = self.server.controller.platform.dispatch(request)
                if request["action"] == "platform-gpu-queue" and result.get("ok"):
                    result["host_gpu"] = self.server.controller.host_gpu_state()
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

    def service_actions(self):
        failure = getattr(self.controller.platform, "gpu_worker_failure", None)
        if failure:
            LOG.critical("GPU worker failed (%s); exiting for service restart", failure)
            raise SystemExit(1)
        image_failure = getattr(self.controller.platform, "image_worker_failure", None)
        if image_failure:
            LOG.critical("Image worker failed (%s); exiting for service restart", image_failure)
            raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", default="/run/gnuvil-ai/controller.sock")
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError("Controller must run under the managed systemd unit")
    os.umask(0o007)
    controller = Controller()

    def shutdown(signum, frame):
        # Flush pending peaks before exit so a planned restart loses no history.
        try:
            controller.flush_gpu_history()
        except Exception:
            LOG.warning("GPU history shutdown flush failed")
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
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
