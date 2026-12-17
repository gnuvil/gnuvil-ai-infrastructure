"""Docker CLI access and the closed container profile for member GPU workloads.

Everything here is fail-closed: an answer that cannot be verified raises
RuntimeRefused. Nothing pulls from a registry or force-stops a container.
"""

import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import time

from platform_image import inspect_local

DOCKER = ("/usr/bin/docker", "--host=unix:///var/run/docker.sock")
CONTAINER_ID = re.compile(r"[a-f0-9]{64}\Z")
# Read-only Docker and nvidia-smi checks. While a service loads a model the host can be
# slow enough that a 3 s limit failed live leases ("Docker CLI timeout", 2026-12-06).
CHECK_TIMEOUT = 10
MAX_OUTPUT = 262144
WORKDIR = "/run/gnuvil-ai"
# Labels written by the removed CPU-only features. They are only read, so that a
# registration whose old container is still running cannot be archived.
LEGACY_JOB_LABEL = "org.gnuvil.cpu.run"
LEGACY_WEB_LABEL = "org.gnuvil.member-web"


class RuntimeRefused(Exception):
    """The runtime cannot prove that the next action is safe."""


class StartDeferred(RuntimeRefused):
    """A temporary resource shortage detected before any launch side effects."""


class WorkloadChanged(RuntimeRefused):
    """The lease's recorded workload is positively not the one running: never a transient failure."""


def docker_command(args, *, input_text=None, timeout=10, max_output=MAX_OUTPUT, combine_stderr=False, monitor=None):
    """Run the fixed Docker CLI with bounded pipes, timeout, and a scrubbed env."""
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/nonexistent",
           "DOCKER_CONFIG": "/nonexistent", "COMPOSE_DISABLE_ENV_FILE": "1"}
    data = input_text.encode("utf-8") if input_text is not None else b""
    if len(data) > 65536:
        raise RuntimeRefused("configuration too large")
    try:
        proc = subprocess.Popen((*DOCKER, *args), stdin=subprocess.PIPE if data else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT if combine_stderr else subprocess.DEVNULL,
                                env=env, cwd=WORKDIR, close_fds=True)
    except OSError as exc:
        raise RuntimeRefused("Docker CLI unavailable") from exc
    out, sent, end = bytearray(), 0, time.monotonic() + timeout
    def budget():
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise RuntimeRefused("Docker CLI timeout")
        return remaining

    next_check = 0.0

    def wait_interval():
        nonlocal next_check
        remaining = budget()
        if monitor is None:
            return remaining
        now = time.monotonic()
        if now >= next_check:
            monitor()
            next_check = now + 1.0
        return min(remaining, max(0.0, next_check - time.monotonic()))

    try:
        with selectors.DefaultSelector() as sel:
            os.set_blocking(proc.stdout.fileno(), False)
            sel.register(proc.stdout, selectors.EVENT_READ)
            if data:
                os.set_blocking(proc.stdin.fileno(), False)
                sel.register(proc.stdin, selectors.EVENT_WRITE)
            while sel.get_map():
                events = sel.select(wait_interval())
                if not events:
                    continue
                for key, _ in events:
                    if key.fileobj is proc.stdin:
                        sent += os.write(proc.stdin.fileno(), data[sent:sent + 16384])
                        if sent == len(data):
                            sel.unregister(proc.stdin)
                            proc.stdin.close()
                    else:
                        chunk = os.read(proc.stdout.fileno(), min(65536, max_output + 1 - len(out)))
                        if not chunk:
                            sel.unregister(proc.stdout)
                        else:
                            out.extend(chunk)
                            if len(out) > max_output:
                                raise RuntimeRefused("Docker output too large")
        while True:
            try:
                code = proc.wait(timeout=wait_interval())
                break
            except subprocess.TimeoutExpired:
                budget()
        if code != 0:
            raise RuntimeRefused("Docker operation failed")
        return out.decode("utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeRefused("Docker operation failed") from exc
    finally:
        if proc.poll() is None:
            try: proc.kill()  # Only the local CLI process.
            except ProcessLookupError: pass
        try: proc.wait(timeout=0.25)
        except subprocess.TimeoutExpired: pass
        if proc.stdin and not proc.stdin.closed: proc.stdin.close()
        proc.stdout.close()


def private_network(command, obj, project):
    network = project + "_isolated"
    networks = obj["NetworkSettings"]["Networks"]
    net = json.loads(command(("network", "inspect", "--format={{json .}}", "--", network), timeout=2))
    if (set(networks) != {network} or not net.get("Id") or networks[network].get("NetworkID") not in ("", net["Id"])
        or obj["HostConfig"]["NetworkMode"] != network
        or net.get("Internal") is not True or net.get("Driver") != "bridge"
        or (net.get("Labels") or {}).get("com.docker.compose.project") != project):
        raise RuntimeRefused("private service network not verified")
    if obj["State"]["Status"] == "running" and networks[network].get("NetworkID") != net["Id"]:
        raise RuntimeRefused("running service network ID mismatch")
    return network, net


def legacy_cpu_stopped(service_id, run_ids, *, command=docker_command):
    """Prove no container left behind by the removed CPU features is still running."""
    labels = [f"{LEGACY_WEB_LABEL}={service_id}", *(f"{LEGACY_JOB_LABEL}={run_id}" for run_id in run_ids)]
    return not any(command(("ps", "--quiet", "--no-trunc", "--filter", "label=" + label), timeout=1.5).strip()
                   for label in labels)


def docker_isolation_available(value):
    """Accept Docker's old and current names while requiring every isolation feature."""
    if not isinstance(value, dict):
        return False
    options = value.get("SecurityOptions")
    if not isinstance(options, list) or not any(
            item in options for item in ("name=seccomp,profile=default", "name=seccomp,profile=builtin")):
        return False
    if any(value.get(field) is not True for field in ("MemoryLimit", "SwapLimit", "PidsLimit")):
        return False
    quotas = [value[key] for key in ("CpuCfsQuota", "CPUCfsQuota") if key in value]
    return bool(quotas) and all(quota is True for quota in quotas)


class SandboxRuntime:
    """Host facts and container checks that a GPU lease runtime builds on."""

    def __init__(self, policy, membership, *, command=docker_command, inspector=inspect_local,
                 meminfo=Path("/proc/meminfo"), cpuinfo=Path("/proc/cpuinfo"), storage=None):
        self.policy, self.membership = policy, membership
        self.command, self.inspector = command, inspector
        self.storage = storage
        self.meminfo, self.cpuinfo = Path(meminfo), Path(cpuinfo)

    def is_current_member(self, uid):
        return self.membership.is_current_member(uid)

    def _info(self):
        value = json.loads(self.command(("info", "--format={{json .}}"), timeout=CHECK_TIMEOUT))
        if not isinstance(value, dict): raise RuntimeRefused("invalid Docker info")
        if not docker_isolation_available(value):
            raise RuntimeRefused("required Docker isolation unavailable")
        root = value.get("DockerRootDir")
        if not isinstance(root, str) or not root.startswith("/") or "\x00" in root:
            raise RuntimeRefused("invalid Docker storage root")
        return root

    def _inspect(self, container_id):
        if not isinstance(container_id, str) or not CONTAINER_ID.fullmatch(container_id):
            raise RuntimeRefused("invalid container ID")
        result = json.loads(self.command(("container", "inspect", "--format={{json .}}", "--", container_id), timeout=CHECK_TIMEOUT))
        if not isinstance(result, dict) or result.get("Id") != container_id:
            raise RuntimeRefused("container identity mismatch")
        return result

    def _validate_created(self, obj, lease, image_id, label):
        spec, limits = lease["spec"], self.policy["execution_preview"]
        cfg, host, state = obj.get("Config"), obj.get("HostConfig"), obj.get("State")
        if not all(isinstance(item, dict) for item in (cfg, host, state)):
            raise RuntimeRefused("container details unavailable")
        labels = cfg.get("Labels") or {}
        if (not isinstance(labels, dict) or labels.get(label) != str(lease["id"]) or obj.get("Image") != image_id
                or state.get("Status") != "created" or cfg.get("User") != f"{limits['uid']}:{limits['gid']}"
                or host.get("Runtime") != "runc" or host.get("NetworkMode") != "none"
                or host.get("ReadonlyRootfs") is not True or host.get("Privileged") is not False
                or host.get("Memory") != spec["memory_mib"] * 1048576
                or host.get("MemorySwap") != spec["memory_mib"] * 1048576
                or host.get("NanoCpus") != spec["cpus"] * 1000000000
                or host.get("PidsLimit") != spec["pids"]
                or host.get("PidMode") == "host" or host.get("IpcMode") == "host" or host.get("UTSMode") == "host"
                or host.get("Binds") or host.get("Mounts") or host.get("VolumesFrom") or host.get("Devices")
                or host.get("DeviceRequests") or host.get("DeviceCgroupRules") or host.get("CapAdd") or host.get("GroupAdd")
                or host.get("PortBindings") or host.get("PublishAllPorts") or host.get("Sysctls")
                or "ALL" not in (host.get("CapDrop") or [])
                or not any(item in {"no-new-privileges", "no-new-privileges:true"} for item in (host.get("SecurityOpt") or []))
                or "seccomp=builtin" not in (host.get("SecurityOpt") or [])
                or any(item not in {"no-new-privileges", "no-new-privileges:true", "seccomp=builtin"} for item in (host.get("SecurityOpt") or []))
                or (host.get("RestartPolicy") or {}).get("Name") not in {"", "no"}):
            raise RuntimeRefused("container isolation mismatch")
        mounts = obj.get("Mounts")
        if (not isinstance(mounts, list) or len(mounts) > 1 or any(
                not isinstance(item, dict) or item.get("Type") != "tmpfs" or item.get("Destination") != "/tmp"
                or item.get("Source") not in ("", None) for item in mounts)):
            raise RuntimeRefused("unexpected container mounts")
        log = host.get("LogConfig") or {}
        options = log.get("Config") or {}
        if (log.get("Type") != "json-file" or options.get("max-size") != f"{limits['log_max_mib']}m"
                or options.get("max-file") != str(limits["log_max_files"])):
            raise RuntimeRefused("log policy mismatch")
        tmpfs = host.get("Tmpfs") or {}
        if set(tmpfs) != {"/tmp"} or any(item not in tmpfs["/tmp"].split(",") for item in ("noexec", "nosuid", "nodev", f"size={limits['tmpfs_mib']}m")):
            raise RuntimeRefused("tmpfs policy mismatch")
