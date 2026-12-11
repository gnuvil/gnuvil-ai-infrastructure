#!/usr/bin/env python3
"""Read-only checks for the AI VM before enabling platform features."""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys

import yaml

from platform_sandbox import LEGACY_JOB_LABEL, LEGACY_WEB_LABEL, RuntimeRefused, docker_isolation_available
from platform_identity_lookup import read_api_token
from platform_member_storage import MemberStorage
from platform_state import validate_policy
from service_config import UniqueKeyLoader, load_yaml

ROOT = Path(__file__).resolve().parents[1]


class Checks:
    def __init__(self):
        self.failed = 0

    def run(self, label, check):
        try:
            passed = check() is True
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, RuntimeRefused, subprocess.SubprocessError, yaml.YAMLError):
            passed = False
        self.failed += not passed
        print(f"{'PASS' if passed else 'FAIL'}: {label}")


def output(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=6, check=True).stdout


def hardware():
    cpus = [line.split(":", 1)[1].split() for line in Path("/proc/cpuinfo").read_text().splitlines()
            if line.split(":", 1)[0].strip() == "flags" and ":" in line]
    return platform.system() == "Linux" and platform.machine() == "x86_64" and bool(cpus) and all("avx" in cpu for cpu in cpus)


def gpu_baseline():
    gpu = shutil.which("nvidia-smi", path="/usr/sbin:/usr/bin")
    if not gpu:
        return False
    data = output(gpu, "--query-gpu=name,compute_cap,memory.total,driver_version", "--format=csv,noheader,nounits").strip().splitlines()
    if len(data) != 1:
        return False
    name, capability, memory, driver = (field.strip() for field in data[0].split(","))
    return "V100" in name and capability == "7.0" and 15000 <= int(memory) <= 17000 and driver.startswith("580.")


def private_directory(path):
    mode = path.lstat()
    return stat.S_ISDIR(mode.st_mode) and mode.st_uid == 0 and mode.st_mode & 0o077 == 0


def docker_baseline(image_downloads, containerd_root):
    cli = ("/usr/bin/docker", "--host=unix:///var/run/docker.sock")
    value = json.loads(output(*cli, "info", "--format={{json .}}"))
    if not docker_isolation_available(value) or not output(*cli, "compose", "version").strip():
        return False
    if not image_downloads:
        return True
    root = Path(value["DockerRootDir"])
    roots = [root]
    if containerd_root or Path("/var/lib/containerd").is_dir():
        roots.append(containerd_root or Path("/var/lib/containerd"))
    return all(path.is_absolute() and path.is_dir() and shutil.disk_usage(path).free >= 10 * 1024**3 for path in roots)


def no_removed_cpu_workloads():
    """CPU-only features are gone: nothing may still be running from them."""
    cli = ("/usr/bin/docker", "--host=unix:///var/run/docker.sock")
    return not any(output(*cli, "ps", "--quiet", "--filter", "label=" + label).strip()
                   for label in (LEGACY_JOB_LABEL, LEGACY_WEB_LABEL))


def storage_ready(root, policy):
    path = Path("/etc/gnuvil-ai/member-storage.yaml")
    limits = yaml.load(read_api_token(path), Loader=UniqueKeyLoader)
    execution = policy["execution_preview"]
    storage = MemberStorage(root / "member-services", limits, execution["uid"], execution["gid"])
    return bool(storage.limits) and all(storage.source(service) for service in storage.limits)


def nginx_auth_module():
    nginx = ("/usr/sbin/nginx", "-V")
    result = subprocess.run(nginx, capture_output=True, text=True, timeout=6, check=True)
    return "--with-http_auth_request_module" in result.stdout + result.stderr


def protected_include(name):
    return bool(read_api_token(Path("/etc/gnuvil-ai") / name).strip())


def strong_token(name):
    token = read_api_token(Path("/etc/gnuvil-ai") / name)
    return len(token) >= 32 and token.isascii() and all(33 <= ord(char) <= 126 for char in token)



def persistent_root_layout(root, root_uuid, models_uuid):
    """Explicit opt-in for a persistent root disk with a separate models mount."""
    if (not root.is_absolute() or root.resolve() != root or not root_uuid or not models_uuid
            or root_uuid == models_uuid or not all(re.fullmatch(r"[0-9a-fA-F-]{8,64}", x) for x in (root_uuid, models_uuid))):
        return False
    info = root.lstat()
    model = (root / "models").lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
            or not stat.S_ISDIR(model.st_mode) or model.st_uid != 0 or model.st_mode & 0o002):
        return False
    expected = ((str(root), "/", root_uuid), (str(root / "models"), str(root / "models"), models_uuid))
    for path, target, uuid in expected:
        data = json.loads(output("/usr/bin/findmnt", "-J", "-o", "TARGET,UUID,FSTYPE", "--target", path))
        entries = data.get("filesystems", [])
        if len(entries) != 1 or entries[0] != {"target": target, "uuid": uuid, "fstype": "ext4"}:
            return False
    fstab = output("/usr/bin/findmnt", "--fstab", "--noheadings", "--output", "TARGET,SOURCE")
    return all(any(len(parts := line.split()) == 2 and parts[0] == target
                   and parts[1] in ("UUID=" + uuid, "/dev/disk/by-uuid/" + uuid)
                   for line in fstab.splitlines()) for _, target, uuid in expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=Path("/srv/ai-data"))
    parser.add_argument("--containerd-root", type=Path)
    parser.add_argument("--root-data-uuid", help="Explicitly accept a persistent root filesystem UUID for the data directory")
    parser.add_argument("--models-uuid", help="Required separate models mount UUID when using --root-data-uuid")
    parser.add_argument("--feature", action="append", default=[],
                        choices=("gpu", "downloads", "storage", "gateway", "builtin-gateway", "discord", "discord-buttons"))
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("run on the AI VM with sudo from the protected checkout")
    selected = set(args.feature)
    checks = Checks()
    checks.run("protected controller checkout", lambda: output(sys.executable, "-I", str(ROOT / "scripts/check-controller-files.py"), str(ROOT)) == "")
    checks.run("Linux amd64 with AVX on all CPUs", hardware)
    checks.run("Docker, Compose, seccomp, resource limits and optional disk reserve",
               lambda: docker_baseline("downloads" in selected, args.containerd_root))
    checks.run("no running containers from the removed CPU-only features", no_removed_cpu_workloads)
    checks.run("persistent data mount", lambda: (
        persistent_root_layout(args.data_root, args.root_data_uuid, args.models_uuid)
        if args.root_data_uuid or args.models_uuid else args.data_root.is_absolute() and args.data_root.is_mount()))
    checks.run("root-only platform state directory", lambda: private_directory(args.data_root / "state/platform"))
    if selected.intersection({"gpu", "downloads", "discord-buttons"}):
        checks.run("private Authentik API token", lambda: strong_token("authentik-api-token"))
    if "gpu" in selected:
        checks.run("single V100 16 GiB, sm_70 and NVIDIA R580", gpu_baseline)
    if "storage" in selected:
        checks.run("configured member storage mounts and capacity",
                   lambda: storage_ready(args.data_root, validate_policy(load_yaml(ROOT / "configs/platform-policy.yaml"))))
    if selected.intersection({"gateway", "builtin-gateway"}):
        checks.run("Nginx auth_request module", nginx_auth_module)
        checks.run("private gateway authentication include", lambda: protected_include("member-gateway-headers.conf"))
    if "builtin-gateway" in selected:
        checks.run("private built-in service token map", lambda: protected_include("builtin-gpu-identity-map.conf"))
    if selected.intersection({"discord", "discord-buttons"}):
        checks.run("private Discord Bot token", lambda: bool(re.fullmatch(r"[!-~]{20,256}", read_api_token(Path("/etc/gnuvil-ai/discord-bot-token")))))
    if "discord-buttons" in selected:
        checks.run("private Discord button signing secret", lambda: strong_token("discord-button-secret"))
        checks.run("Ed25519 signature support", lambda: output(sys.executable, "-I", "-c",
                   "from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey; Ed25519PrivateKey.generate()") == "")
    return int(checks.failed > 0)


if __name__ == "__main__":
    raise SystemExit(main())
