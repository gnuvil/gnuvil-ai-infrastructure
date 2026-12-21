#!/usr/bin/env python3
"""Operator commands for the staged backend. Never switch away from another service."""
import argparse
import fcntl
import importlib
import os
from pathlib import Path
import secrets
import subprocess

from service_config import START_BLOCKS, service_spec

gpu = importlib.import_module("gpu-switch")
DATA = Path("/srv/ai-data/state/strata-q4lp")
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "start", "stop", "restart"])
    args = parser.parse_args()
    action = args.action
    if action in ("start", "restart") and "strata" in START_BLOCKS:
        raise SystemExit(START_BLOCKS["strata"])
    os.umask(0o077)
    policy = gpu.read_policy()
    config = gpu.compose_config()
    gpu.validate_compose(policy, config)
    project = config["name"]
    spec = service_spec("strata", policy["services"]["strata"])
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
