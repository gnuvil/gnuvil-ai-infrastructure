#!/usr/bin/env python3
"""Operate the configured GPU jobs on the local AI VM."""

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

import yaml

from service_config import strata_memory_block, START_BLOCKS, load_yaml, service_spec
from service_runtime import (ControlRefused, TakedownRefused, container_state, drain_services,
                             hold_drain_services, lifecycle_probes)

ROOT = Path(__file__).resolve().parents[1]
DOCKER = ("/usr/bin/docker", "--host=unix:///var/run/docker.sock")
COMPOSE = (*DOCKER, "compose", "--file", str(ROOT / "compose.yaml"))
LOCK_PATH = Path("/run/gnuvil-ai-gpu.lock")
PLATFORM_STATE = Path(os.environ.get("PLATFORM_STATE_PATH", "/srv/ai-data/state/platform/platform.sqlite3"))
GPU_FIELDS = "--query-gpu=name,compute_cap,driver_version,memory.used,memory.total"
GPU_ACTIVE = ("starting", "ready", "draining", "stopping", "blocked", "recovery_required")
FORCE_GRACE_SECONDS = 30


def run(command, *, capture=True, timeout=30):
    return subprocess.run(
        command, cwd=ROOT, text=True, check=True, capture_output=capture, timeout=timeout
    ).stdout


def read_policy():
    policy = load_yaml(ROOT / "configs/gpu-policy.yaml")
    for key in ("stop_timeout_seconds", "idle_timeout_seconds", "job_timeout_seconds", "ready_timeout_seconds"):
        if key == "ready_timeout_seconds" and key not in policy:
            continue
        if type(policy.get(key)) is not int or policy[key] <= 0:
            raise ValueError(f"{key} must be a positive integer")
    if type(policy.get("idle_memory_mib")) is not int or policy["idle_memory_mib"] < 0:
        raise ValueError("idle_memory_mib must be a non-negative integer")
    if not isinstance(policy.get("services"), dict) or not policy["services"]:
        raise ValueError("GPU policy must list at least one service")
    for service, mode in policy["services"].items():
        if not isinstance(service, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", service):
            raise ValueError(f"Invalid GPU service name: {service!r}")
        service_spec(service, mode)
    groups = [target for name, value in policy["services"].items()
              for target in service_spec(name, value)["targets"]]
    if len(groups) != len(set(groups)) or "portal" in groups:
        raise ValueError("GPU groups must be disjoint and cannot control the portal")
    return policy


def compose_config():
    return json.loads(run((*COMPOSE, "--profile", "*", "config", "--format", "json")))


def validate_compose(policy, config):
    services = config["services"]
    gpu_services = {
        name for name, service in services.items()
        if service.get("gpus")
        or service.get("runtime") == "nvidia"
        or any(
            device.get("driver") == "nvidia" or "gpu" in device.get("capabilities", [])
            for device in service.get("deploy", {}).get("resources", {})
            .get("reservations", {}).get("devices", [])
        )
    }
    if gpu_services != set(policy["services"]):
        raise ValueError("GPU Compose services must match configs/gpu-policy.yaml")
    for name, value in policy["services"].items():
        spec = service_spec(name, value)
        for target in spec["targets"]:
            if target not in services:
                raise ValueError(f"{name}: unknown companion {target}")
            member = services[target]
            if member.get("stop_signal", "SIGTERM") not in {"SIGTERM", "SIGINT"}:
                raise ValueError(f"{target}: stop_signal must be SIGTERM or SIGINT")
            if member.get("restart") != "no" or member.get("profiles") != [name]:
                raise ValueError(f"{target}: GPU group members need the group profile and restart: no")
            if not member.get("image") or member.get("pull_policy") != "never":
                raise ValueError(f"{target}: use a prebuilt local image and pull_policy: never")
            if spec["mode"] == "service" and not member.get("healthcheck", {}).get("test"):
                raise ValueError(f"{target}: long-running services require a healthcheck")
        service = services[name]
        if service.get("profiles") != [name] or service.get("restart") != "no":
            raise ValueError(f"{name}: set its own profile and restart: 'no'")
        if service.get("privileged") or service.get("deploy", {}).get("restart_policy"):
            raise ValueError(f"{name}: privileged mode and deploy restart policies are forbidden")
        if not service.get("image") or service.get("pull_policy") != "never":
            raise ValueError(f"{name}: use a local image and pull_policy: never")


def container_ids(project, service, *, running):
    command = [
        *DOCKER, "ps", "--quiet", "--no-trunc",
        "--filter", f"label=com.docker.compose.project={project}",
        "--filter", f"label=com.docker.compose.service={service}",
    ]
    if not running:
        command.extend(("--all", "--filter", "label=com.docker.compose.oneoff=False"))
    return run(command).split()


def active_containers(project, services):
    return [container for service in services for container in container_ids(project, service, running=True)]


def active_lease_containers():
    """A running lease keeps its GPU reservation even when no process uses VRAM."""
    ids = run((*DOCKER, "ps", "--quiet", "--no-trunc",
               "--filter", "label=org.gnuvil.gpu.lease")).split()
    if len(ids) > 256 or any(not re.fullmatch(r"[0-9a-f]{64}", item) for item in ids):
        raise RuntimeError("GPU 작업 컨테이너 상태를 확인할 수 없습니다.")
    return ids


def wait_until(predicate, seconds, message):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise RuntimeError(message)
        time.sleep(1)


def gpu_idle(memory_limit):
    processes = run((
        "nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader,nounits",
    )).strip()
    memory = run((
        "nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits",
    )).splitlines()
    if len(memory) != 1 or not memory[0].strip().isdecimal():
        raise RuntimeError("Expected one NVIDIA GPU reporting numeric VRAM usage")
    return not processes and int(memory[0]) <= memory_limit


def managed_specs(policy):
    return [service_spec(name, value) for name, value in policy["services"].items()]


def stop_targets(project, specs, policy, config=None, *, expected=None):
    targets = [target for spec in specs for target in spec["targets"]]
    active = active_containers(project, targets)
    if active:
        config = config if config is not None else compose_config()
        for target in targets:
            containers = container_ids(project, target, running=True)
            if containers:
                if expected is not None and containers != [expected.get(target)]:
                    raise ControlRefused("사용권의 컨테이너가 변경되어 종료를 중단했습니다.")
                signal = config["services"][target].get("stop_signal", "SIGTERM")
                if signal not in {"SIGTERM", "SIGINT"}:
                    raise RuntimeError("Unsupported stop signal")
                run((*DOCKER, "kill", f"--signal={signal}", *containers))
        wait_until(
            lambda: not active_containers(project, targets),
            policy["stop_timeout_seconds"],
            "종료 시간 제한을 초과했습니다. 운영자가 상태를 확인해야 합니다.",
        )


def stop_managed_services(project, policy, confirm_stop=False, *, safe=False):
    specs = [spec for spec in managed_specs(policy) if active_containers(project, spec["targets"])]
    if specs:
        if safe:
            safe_stop(project, specs, policy, require_gpu_idle=True)
            return
        elif not confirm_stop:
            raise RuntimeError(
                "A managed GPU container is active. Check status, drain its work, "
                "then rerun with CONFIRM=1."
            )
        stop_targets(project, specs, policy)
    wait_until(
        lambda: gpu_idle(policy["idle_memory_mib"]),
        policy["idle_timeout_seconds"],
        "GPU 프로세스가 남아 있거나 VRAM이 회수되지 않았습니다. 전환을 중단했습니다.",
    )


def lease_container_ids(lease_id):
    ids = run((*DOCKER, "ps", "--quiet", "--no-trunc", "--filter", f"label=org.gnuvil.gpu.lease={int(lease_id)}")).split()
    if len(ids) > 16 or any(not re.fullmatch(r"[0-9a-f]{64}", item) for item in ids):
        raise RuntimeError("GPU 작업 컨테이너 상태를 확인할 수 없습니다.")
    return ids


def halt_containers(list_ids, signal_for, policy, *, force):
    """Ask for a graceful stop; send SIGKILL only when an administrator chose force."""
    for container in list_ids():
        try:
            run((*DOCKER, "kill", f"--signal={signal_for(container)}", container))
        except subprocess.CalledProcessError:
            pass  # It may already be exiting; the wait below decides.
    grace = min(policy["stop_timeout_seconds"], FORCE_GRACE_SECONDS) if force else policy["stop_timeout_seconds"]
    try:
        wait_until(lambda: not list_ids(), grace, "graceful stop timed out")
    except RuntimeError:
        if not force:
            raise TakedownRefused("정상 종료가 제한 시간 안에 끝나지 않았습니다. 강제 종료를 선택해 다시 실행하세요.") from None
        for container in list_ids():
            try:
                run((*DOCKER, "kill", "--signal=SIGKILL", container))
            except subprocess.CalledProcessError:
                pass
        wait_until(lambda: not list_ids(), FORCE_GRACE_SECONDS,
                   "강제 종료 후에도 컨테이너가 남아 있습니다. Docker 상태를 확인하세요.")


def _idle_now(policy):
    try:
        return gpu_idle(policy["idle_memory_mib"]) and not active_lease_containers()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        return False  # A failed reading is retried until the timeout, never taken as idle.


def takedown_workload(policy, *, lease_id, force, project=None, config=None, service=None):
    """Bring one lease's workload down and wait for an idle GPU. The caller holds the GPU lock.

    Without force, admission is closed first and running work is never cut off: a busy or
    unverifiable service refuses with a message. With force, SIGKILL follows a short grace.
    """
    if service is not None:
        spec = service_spec(service, policy["services"][service])
        def list_ids():
            return active_containers(project, spec["targets"])
        if list_ids() and not force:
            if spec["mode"] == "job":
                raise TakedownRefused("일회성 작업이 아직 실행 중입니다. 끝날 때까지 기다리거나 강제 종료를 선택하세요.")
            try:
                idle = all(hold_drain_services([adapter]) for adapter in lifecycle_probes(spec))
            except ControlRefused as error:
                raise TakedownRefused("서비스의 작업 상태를 확인할 수 없습니다. 강제 종료를 선택하면 바로 내립니다.") from error
            if not idle:
                raise TakedownRefused("진행 중인 작업이 있습니다. 새 작업은 막아 두었으니 끝난 뒤 다시 실행하거나 강제 종료를 선택하세요.")
        signals = {}
        for target in spec["targets"]:
            signal = ((config or {}).get("services", {}).get(target) or {}).get("stop_signal", "SIGTERM")
            for container in container_ids(project, target, running=True):
                signals[container] = signal if signal in {"SIGTERM", "SIGINT"} else "SIGTERM"
        halt_containers(list_ids, lambda container: signals.get(container, "SIGTERM"), policy, force=force)
    halt_containers(lambda: lease_container_ids(lease_id), lambda container: "SIGTERM", policy, force=force)
    try:
        wait_until(lambda: _idle_now(policy), policy["idle_timeout_seconds"], "GPU idle not reached")
    except RuntimeError:
        raise TakedownRefused("서비스는 내렸지만 GPU가 비지 않았습니다. nvidia-smi로 남은 프로세스를 확인하세요.") from None


@contextmanager
def gpu_lock_waiting(seconds):
    """The scheduler holds the lock only briefly; an operator command waits for it."""
    with LOCK_PATH.open("a") as lock:
        deadline = time.monotonic() + seconds
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ControlRefused("GPU 잠금을 얻지 못했습니다. 잠시 후 다시 실행하세요.") from None
                time.sleep(0.5)
        yield


def takedown_lease(project, policy, config, lease_id, *, force, actor):
    """Server-console fallback that works even when the controller or the portal does not."""
    with gpu_lock_waiting(60):
        with closing(sqlite3.connect(PLATFORM_STATE, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            lease = db.execute("""SELECT l.status, b.service FROM leases l
                LEFT JOIN builtin_gpu_leases b ON b.lease_id=l.id WHERE l.id=?""", (lease_id,)).fetchone()
        if not lease or lease["status"] not in GPU_ACTIVE:
            raise RuntimeError(f"사용권 #{lease_id}은 진행 중인 사용권이 아닙니다.")
        if lease["service"] and lease["service"] not in policy["services"]:
            raise RuntimeError(f"사용권 #{lease_id}의 서비스를 GPU 정책에서 찾을 수 없습니다.")
        takedown_workload(policy, lease_id=lease_id, force=force, project=project, config=config, service=lease["service"])
        ended = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        with closing(sqlite3.connect(PLATFORM_STATE, timeout=10, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(f"""UPDATE leases SET status='failed', reason='admin_takedown', ended_at=?
                    WHERE id=? AND status IN ({','.join('?' * len(GPU_ACTIVE))})""", (ended, lease_id, *GPU_ACTIVE))
                db.execute("""UPDATE builtin_gpu_leases SET work_status='failed', checked_at=?, recovered_by=?, recovered_at=?
                    WHERE lease_id=?""", (ended, actor, ended, lease_id))
                db.execute("UPDATE gpu_lease_workloads SET work_status='failed', checked_at=? WHERE lease_id=?", (ended, lease_id))
                try:
                    db.execute("""INSERT INTO gpu_admin_takedowns(lease_id, actor_uid, force, requested_at, started_at, finished_at, result, message)
                        VALUES (?, ?, ?, ?, ?, ?, 'done', '서버 콘솔에서 서비스를 내리고 사용권을 끝냈습니다.')""",
                                  (lease_id, actor, int(force), ended, ended, ended))
                except sqlite3.OperationalError:
                    pass  # A database the controller has not migrated yet keeps the lease update.
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise


def check_images(config, spec):
    for target in spec["targets"]:
        try:
            run((*DOCKER, "image", "inspect", config["services"][target]["image"]))
        except subprocess.CalledProcessError:
            raise RuntimeError(f"{target}: 로컬 이미지가 없습니다. 운영자가 먼저 빌드해야 합니다.") from None


def start_service(project, spec, policy):
    run((*COMPOSE, "up", "--detach", "--no-deps", "--no-build", "--pull", "never", *spec["targets"]))
    def ready():
        state = container_state(run, DOCKER, project, spec, container_ids)
        if state["state"] == "error":
            raise RuntimeError(state["reason"])
        return state["state"] in {"ready", "busy"}
    wait_until(ready, policy.get("ready_timeout_seconds", 120), "서비스 준비 시간 제한을 초과했습니다.")


@contextmanager
def gpu_lock():
    with LOCK_PATH.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ControlRefused("다른 서비스 전환이 진행 중입니다. 잠시 후 다시 시도하세요.") from None
        yield


def safe_stop(project, specs, policy, *, require_gpu_idle, min_idle_seconds=None):
    if any(spec["mode"] == "job" for spec in specs):
        raise ControlRefused("실행 중인 일회성 작업은 웹에서 종료할 수 없습니다.")
    for spec in specs:
        for target in spec["targets"]:
            active = set(container_ids(project, target, running=True))
            regular = set(container_ids(project, target, running=False))
            if active - regular:
                raise ControlRefused("일회성 Compose 컨테이너가 실행 중이어서 웹 종료를 제한합니다.")
            if min_idle_seconds is not None and not active:
                raise ControlRefused("서비스 전체가 실행 중인지 확인할 수 없어 자동 종료하지 않았습니다.")
    if min_idle_seconds is None:
        drain_services(specs)
    else:
        drain_services(specs, min_idle_seconds=min_idle_seconds)
    stop_targets(project, specs, policy)
    if require_gpu_idle:
        wait_until(lambda: gpu_idle(policy["idle_memory_mib"]), policy["idle_timeout_seconds"],
                   "GPU 프로세스가 남아 있거나 VRAM이 회수되지 않았습니다. 전환을 중단했습니다.")


def stop_registered_service(project, spec, policy, *, gpu_service, min_idle_seconds=None, guard=None):
    """Targeted safe stop (idle shutdown), using the same host lock and shutdown rules."""
    with gpu_lock():
        if guard is not None:
            guard()
        if not active_containers(project, spec["targets"]):
            return False
        safe_stop(project, [spec], policy, require_gpu_idle=gpu_service, min_idle_seconds=min_idle_seconds)
        return True


def refuse_lease_conflict(*, starting):
    """Keep maintenance commands from colliding with a member's GPU lease.

    Runs while the shared GPU lock is held, so the scheduler cannot change a
    lease between this check and the command. Unreadable state refuses.
    """
    if not os.path.lexists(PLATFORM_STATE):
        return  # The platform has never recorded a lease on this host.
    try:
        with closing(sqlite3.connect(PLATFORM_STATE.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            rows = db.execute("""SELECT id, status FROM leases WHERE status IN
                ('starting','ready','draining','stopping','blocked','recovery_required') ORDER BY id""").fetchall()
    except (sqlite3.Error, ValueError) as error:
        raise ControlRefused("GPU 사용권 상태를 확인할 수 없어 중단했습니다.") from error
    for lease_id, status in rows:
        if status not in {"blocked", "recovery_required"}:
            raise ControlRefused(f"GPU 사용권 #{lease_id}이(가) 사용 중({status})입니다. 웹에서 반납하거나 만료를 기다리세요.")
        # A stuck lease needs its containers stopped by hand before web recovery,
        # so `off` stays available while starting anything new does not.
        if starting:
            raise ControlRefused(f"GPU 사용권 #{lease_id}이(가) 복구 대기 중입니다. `off`로 서비스를 정지한 뒤 웹에서 복구를 확인하세요.")


def transition(project, service, policy, config, *, confirm_stop=False, safe=False, confirm_switch=False, guard=None):
    """Maintenance switch under the shared GPU lock. Members use the lease scheduler instead."""
    if service == "gpu-heater":
        raise ControlRefused("난방은 포털의 GPU 사용권으로만 실행할 수 있습니다.")
    if service in START_BLOCKS:
        raise ControlRefused(START_BLOCKS[service])
    if service in {"strata", "polystrata", "muse"} and (reason := strata_memory_block(service)):
        raise ControlRefused(reason)
    with gpu_lock():
        if guard is not None:
            guard()
        if active_lease_containers():
            raise RuntimeError("GPU 작업 컨테이너가 실행 중입니다. 종료를 확인한 후 다시 시도하세요.")
        if service:
            spec = service_spec(service, policy["services"][service])
            active_others = [other for other in policy["services"] if other != service
                             and active_containers(project, service_spec(other, policy["services"][other])["targets"])]
            target_running = active_containers(project, spec["targets"])
            if target_running:
                if active_others:
                    raise RuntimeError("여러 GPU 서비스가 동시에 실행 중입니다. 운영자가 확인해야 합니다.")
                if all(container_ids(project, target, running=True) for target in spec["targets"]):
                    return False  # Idempotent start; never restart an existing job/service.
                raise RuntimeError("서비스 일부만 실행 중입니다. 운영자가 확인해야 합니다.")
            if safe and active_others and not confirm_switch:
                raise ControlRefused("다른 GPU 서비스를 종료하는 전환입니다. 상태를 새로 확인하고 전환에 동의하세요.")
            check_images(config, spec)
        stop_managed_services(project, policy, confirm_stop, safe=safe)
        if service:
            if spec["mode"] == "job":
                run_job(project, service, policy)
            else:
                start_service(project, spec, {**policy, "ready_timeout_seconds": 600} if service in {"polystrata", "muse"} else policy)
            return True


def run_job(project, service, policy):
    run((
        *COMPOSE, "up", "--detach", "--no-deps", "--no-build", "--pull", "never",
        "--force-recreate", service,
    ), capture=False)
    containers = container_ids(project, service, running=False)
    if len(containers) != 1:
        raise RuntimeError(f"Expected exactly one container for {service}, found {len(containers)}")
    container = containers[0]
    status = run((*DOCKER, "wait", container), timeout=policy["job_timeout_seconds"]).strip()
    run((*DOCKER, "logs", container), capture=False)
    if status != "0":
        raise RuntimeError(f"{service} exited with status {status}")
    wait_until(
        lambda: gpu_idle(policy["idle_memory_mib"]),
        policy["idle_timeout_seconds"],
        "The job exited, but the GPU has not returned to its idle state.",
    )
    print(f"{service} completed successfully. The GPU is idle.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "switch", "off", "status", "takedown"))
    parser.add_argument("service", nargs="?")
    parser.add_argument("--confirm-stop", action="store_true")
    parser.add_argument("--lease", type=int, help="takedown: the GPU lease to end")
    parser.add_argument("--force", action="store_true", help="takedown: also stop running work (SIGKILL after a short grace)")
    args = parser.parse_args()
    if (args.action in {"switch", "build"}) != bool(args.service):
        parser.error("build and switch require exactly one GPU service")
    if args.confirm_stop and args.action not in {"switch", "off"}:
        parser.error("--confirm-stop is for switch and off")
    if (args.action == "takedown") != (args.lease is not None) or (args.force and args.action != "takedown"):
        parser.error("takedown needs --lease N (and optionally --force); the other actions take neither")
    if args.lease is not None and args.lease < 1:
        parser.error("--lease must be a positive lease number")
    if os.geteuid() != 0:
        raise RuntimeError("Run this command on the AI VM with sudo")

    policy = read_policy()
    if args.service and args.service not in policy["services"]:
        raise ValueError(f"Unknown GPU service {args.service!r}. Available: {', '.join(policy['services'])}")
    config = compose_config()
    validate_compose(policy, config)
    project = config["name"]

    if args.action == "status":
        run((*COMPOSE, "--profile", "*", "ps", "--all"), capture=False)
        run(("nvidia-smi", GPU_FIELDS, "--format=csv"), capture=False)
        run(("nvidia-smi", "--query-compute-apps=pid,process_name", "--format=csv"), capture=False)
        return
    if args.action == "build":
        run((*COMPOSE, "build", args.service), capture=False, timeout=None)
        return
    if args.action == "takedown":
        actor = "cli:" + (os.environ.get("SUDO_USER") or "root")
        try:
            takedown_lease(project, policy, config, args.lease, force=args.force, actor=actor)
        except TakedownRefused as error:
            raise RuntimeError(str(error)) from None
        print(f"Lease #{args.lease} was taken down: its workload is stopped, the GPU is idle and the queue can continue.")
        return

    transition(project, args.service, policy, config, confirm_stop=args.confirm_stop,
               guard=lambda: refuse_lease_conflict(starting=bool(args.service)))
    if not args.service:
        print("All managed GPU services are stopped and the GPU is idle.")


if __name__ == "__main__":
    try:
        main()
    except subprocess.TimeoutExpired as error:
        print(f"Timed out running {error.cmd[0]} after {error.timeout}s. Inspect status before retrying.", file=sys.stderr)
        sys.exit(1)
    except subprocess.CalledProcessError as error:
        print((error.stderr or str(error)).strip(), file=sys.stderr)
        sys.exit(1)
    except (OSError, RuntimeError, ValueError, yaml.YAMLError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
