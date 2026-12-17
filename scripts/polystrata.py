#!/usr/bin/env python3
"""Provision and prepare PolyStrata under the shared GPU lock (operator only)."""
import argparse
import importlib
import os
from pathlib import Path
import secrets
import subprocess

gpu = importlib.import_module("gpu-switch")
DATA = Path("/srv/ai-data/state/polystrata")
RUN = Path("/run/gnuvil-polystrata")
KEY = Path("/etc/gnuvil-ai/polystrata/api-key")


def main():
    if os.geteuid() != 0:
        raise SystemExit("Run on the AI VM with sudo")
    parser = argparse.ArgumentParser()
    parser.add_argument("--context", choices=["32768", "131072", "262144"])
    args = parser.parse_args()
    override = ["-e", "PREPARE_CONTEXT=" + args.context] if args.context else []
    os.umask(0o077)
    with gpu.gpu_lock():
        cfg = gpu.compose_config()
        if gpu.active_containers(cfg["name"], ["polystrata"]):
            raise SystemExit("Stop PolyStrata and return its lease before preparing")
        gpu.refuse_lease_conflict(starting=True)
        for folder in (DATA, RUN):
            if not folder.exists():
                folder.mkdir(mode=0o700)
                os.chown(folder, 65534, 65534)
        KEY.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not KEY.exists():
            with KEY.open("x") as stream:
                stream.write(secrets.token_hex(32) + "\n")
                os.fchown(stream.fileno(), 0, 65534)
                os.fchmod(stream.fileno(), 0o440)
        subprocess.run([*gpu.DOCKER, "compose", "-f",
                        str(gpu.ROOT / "services/polystrata/prepare.yaml"),
                        "run", "--rm", "--no-deps", "-T", *override, "prepare"], check=True)


if __name__ == "__main__":
    main()
