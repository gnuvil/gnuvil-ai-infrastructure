#!/usr/bin/env python3
"""Operator commands for the staged backend. Never switch away from another service."""
import argparse
import fcntl
import importlib
import json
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
    preset = json.loads((gpu.ROOT / "services/strata/preset.json").read_text())
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "start", "stop", "restart"])
    parser.add_argument("--model", choices=preset["models"], default="standard", help="Model to prepare")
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
            models_ssd = Path("/srv/ai-data/models")
            if not models_ssd.is_mount():
                raise SystemExit("Mount the model SSD before preparing Strata")
            for model in preset["models"].values():
                if model.get("prepared_on_ssd"):
                    path = models_ssd / "strata-q4lp" / "prepared" / model["sha256"]
                    path.mkdir(mode=0o700, parents=True, exist_ok=True)
                    os.chown(path, 65534, 65534)
            source = preset["models"][args.model]["source"]
            subprocess.run([*gpu.DOCKER, "compose", "-f", str(gpu.ROOT / "services/strata/prepare.yaml"),
                            "run", "--rm", "--no-deps", "-T", "prepare", args.model],
                           env={**os.environ, "STRATA_MODEL_FILE": source}, check=True)
        return
    if action in ("stop", "restart"):
        gpu.stop_registered_service(project, spec, policy, gpu_service=True,
                                    guard=lambda: gpu.refuse_lease_conflict(starting=False))
    if action in ("start", "restart"):
        provision()
        missing = [model for model in preset["models"] if not (DATA / "model-configs" / f"{model}.json").is_file()]
        if missing:
            raise SystemExit(f"Prepare Strata models first: {', '.join(missing)}")
        with Path("/run/gnuvil-strata-prepare.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            gpu.transition(project, "strata", {**policy, "ready_timeout_seconds": 600}, config,
                           safe=True, guard=lambda: gpu.refuse_lease_conflict(starting=True))


if __name__ == "__main__":
    main()
