#!/usr/bin/env python3
"""Operator commands for the staged backend. Never switch away from another service."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta
import json
import tempfile
import fcntl
import importlib
import os
from pathlib import Path
import secrets
import subprocess

from service_config import START_BLOCKS, service_spec

gpu = importlib.import_module("gpu-switch")
DATA = Path("/srv/ai-data/state/strata")
KEY = Path("/etc/gnuvil-ai/strata/api-key")
RUN = Path("/run/gnuvil-strata")


def provision():
    # The container runs as nobody. Keep the secret and its parent root-owned.
    KEY.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not KEY.exists():
        with KEY.open("x") as stream:
            stream.write(secrets.token_hex(32) + "\n")
            os.fchown(stream.fileno(), 0, 65534)
            os.fchmod(stream.fileno(), 0o440)
    for directory in (DATA, RUN):
        if not directory.exists():
            directory.mkdir(mode=0o700)
            os.chown(directory, 65534, 65534)


def activate(lease_id, policy, config):
    """Switch only the idle, currently leased Strata container. Preserve its deadline."""
    from platform_builtin_gpu import BuiltinRuntime
    from platform_state import Store, utcnow
    from service_config import load_yaml

    folder = DATA / "prepared" / "8c10000e08a4c97def0fdddf0aeda3bb9c801c832eb256d56aee03c0b5e4b4f3"
    candidate = (folder / "strata-qwen4.json").read_bytes()
    cfg = json.loads(candidate)
    head = folder / "multilingual-fix-v3.1-q8_0.gguf"
    if (cfg["model_name"] != "qwen4-35b-a3b-gsq-rco-iq3_xxs-abliterated" or not head.is_file()
            or cfg["args"][cfg["args"].index("--native-head-gguf") + 1] != "/data/" + str(head.relative_to(DATA))):
        raise SystemExit("Unexpected staged model or adapter")
    live = DATA / "strata-qwen4.json"
    platform = load_yaml(gpu.ROOT / "configs/platform-policy.yaml")
    if not gpu.PLATFORM_STATE.is_file():
        raise SystemExit("Missing platform state")
    store = Store(gpu.PLATFORM_STATE, platform)
    runtime = BuiltinRuntime(platform, None, store, gpu, policy, project=config["name"], compose=config)

    def valid_until():
        with closing(store.connect()) as db:
            row = db.execute("""SELECT expires_at FROM leases WHERE id=? AND status='ready'
                AND NOT EXISTS (SELECT 1 FROM gpu_lease_events WHERE lease_id=leases.id AND event='release_requested')
                AND NOT EXISTS (SELECT 1 FROM gpu_admin_takedowns WHERE lease_id=leases.id AND finished_at IS NULL)""",
                             (lease_id,)).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def write_atomic(path, data):
        with tempfile.NamedTemporaryFile(dir=DATA, delete=False) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.fchown(f.fileno(), 65534, 65534)
        os.replace(f.name, path)

    def switch():
        write_atomic(DATA / "strata-qwen4.previous.json", live.read_bytes())
        write_atomic(live, candidate)
        print("Starting SC117 with multilingual head", flush=True)

    with runtime.exclusive():
        deadline = valid_until()
        if not deadline:
            raise SystemExit("No matching ready lease")

        def may_start(seconds):
            return valid_until() == deadline and deadline > utcnow() + timedelta(seconds=seconds)

        if not runtime.restart_bound_service("strata", lease_id, deadline, may_start, before_start=switch):
            raise SystemExit("Lease no longer active, stopped without switching")
        print("Ready, lease retained", lease_id, deadline)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["activate", "prepare", "start", "stop", "restart"])
    parser.add_argument("--lease", type=int)
    args = parser.parse_args()
    action = args.action
    if action in ("start", "restart", "activate") and "strata" in START_BLOCKS:
        raise SystemExit(START_BLOCKS["strata"])
    os.umask(0o077)
    policy = gpu.read_policy()
    config = gpu.compose_config()
    gpu.validate_compose(policy, config)
    project = config["name"]
    spec = service_spec("strata", policy["services"]["strata"])
    if action == "activate":
        if not args.lease:
            parser.error("activate requires --lease")
        with Path("/run/gnuvil-strata-prepare.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            activate(args.lease, policy, config)
        return
    if action == "prepare":
        with Path("/run/gnuvil-strata-prepare.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if gpu.active_containers(project, spec["targets"]):
                raise SystemExit("Stop Strata before preparing its files")
            provision()
            subprocess.run([*gpu.DOCKER, "compose", "-f", str(gpu.ROOT / "services/strata/prepare.yaml"),
                            "run", "--rm", "--no-deps", "-T", "prepare"], check=True)
        return
    if action in ("stop", "restart"):
        gpu.stop_registered_service(project, spec, policy, gpu_service=True,
                                    guard=lambda: gpu.refuse_lease_conflict(starting=False))
    if action in ("start", "restart"):
        provision()
        if not (DATA / "strata-qwen4.json").is_file():
            raise SystemExit("Run prepare first")
        with Path("/run/gnuvil-strata-prepare.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            gpu.transition(project, "strata", {**policy, "ready_timeout_seconds": 600}, config,
                           safe=True, guard=lambda: gpu.refuse_lease_conflict(starting=True))


if __name__ == "__main__":
    main()
