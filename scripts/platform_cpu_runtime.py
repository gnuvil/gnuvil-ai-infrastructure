"""Opt-in CPU-only Docker runtime; no registry pulls or forced shutdowns."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import stat
import subprocess
import time

import yaml

from platform_compose import preview_cpu_job
from platform_cpu_jobs import CONTAINER_ID
from platform_image import assess_image, inspect_local

DOCKER = ("/usr/bin/docker", "--host=unix:///var/run/docker.sock")
LABEL = "org.gnuvil.cpu.run"
STORAGE_LABEL = "org.gnuvil.cpu.storage-service"
MAX_OUTPUT = 262144
WORKDIR = "/run/gnuvil-ai"


class RuntimeRefused(Exception):
    """The runtime cannot prove that the next action is safe."""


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


class CpuDockerRuntime:
    def __init__(self, policy, membership, *, command=docker_command, inspector=inspect_local,
                 meminfo=Path("/proc/meminfo"), cpuinfo=Path("/proc/cpuinfo"), lock_path=Path("/run/gnuvil-ai/cpu-jobs.lock"),
                 storage=None):
        self.policy, self.membership = policy, membership
        self.command, self.inspector = command, inspector
        self.storage = storage
        self.meminfo, self.cpuinfo, self.lock_path = Path(meminfo), Path(cpuinfo), Path(lock_path)

    @contextmanager
    def exclusive(self):
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                raise RuntimeRefused("invalid CPU lock")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def is_current_member(self, uid):
        return self.membership.is_current_member(uid)

    def _info(self):
        value = json.loads(self.command(("info", "--format={{json .}}"), timeout=3))
        if not isinstance(value, dict): raise RuntimeRefused("invalid Docker info")
        options = value.get("SecurityOptions")
        if (not isinstance(options, list) or "name=seccomp,profile=default" not in options
                or any(value.get(field) is not True for field in ("MemoryLimit", "SwapLimit", "CPUCfsQuota", "PidsLimit"))):
            raise RuntimeRefused("required Docker isolation unavailable")
        root = value.get("DockerRootDir")
        if not isinstance(root, str) or not root.startswith("/") or "\x00" in root:
            raise RuntimeRefused("invalid Docker storage root")
        return root

    def _cpu_storage_source(self, service_id):
        source = self.storage.source(service_id) if self.storage else None
        if source and self.command(("ps", "--quiet", "--no-trunc", "--filter",
                                    "label=" + STORAGE_LABEL + "=" + service_id), timeout=3).strip():
            raise RuntimeRefused("another CPU job is using the service storage")
        return source

    def preflight(self, run):
        spec = run["spec"]
        image = self.inspector(spec["image"])
        preview_cpu_job(spec, self.policy, image)  # Reject image-declared volumes.
        self._cpu_storage_source(spec["id"])
        flags = [line.split(":", 1)[1].split() for line in self.cpuinfo.read_text().splitlines()
                 if line.split(":", 1)[0].strip() == "flags" and ":" in line]
        if not flags or any("avx" not in processor for processor in flags):
            return False
        values = {}
        for line in self.meminfo.read_text().splitlines():
            fields = line.split()
            if fields and fields[0] == "MemAvailable:" and len(fields) == 3 and fields[2] == "kB":
                values["available"] = int(fields[1]) // 1024
        if values.get("available", 0) < spec["memory_mib"] + self.policy["cpu_jobs"]["min_free_memory_mib"]:
            return False
        root = self._info()
        if shutil.disk_usage(root).free // (1024 * 1024) < self.policy["cpu_jobs"]["min_free_disk_mib"]:
            return False
        ids = self.command(("ps", "--all", "--quiet", "--no-trunc", "--filter", "label=" + LABEL), timeout=3).splitlines()
        if any(not CONTAINER_ID.fullmatch(item) for item in ids): return False
        return len(ids) < self.policy["cpu_jobs"]["max_retained_containers"]

    def _inspect(self, container_id):
        if not isinstance(container_id, str) or not CONTAINER_ID.fullmatch(container_id):
            raise RuntimeRefused("invalid container ID")
        result = json.loads(self.command(("container", "inspect", "--format={{json .}}", "--", container_id), timeout=3))
        if not isinstance(result, dict) or result.get("Id") != container_id:
            raise RuntimeRefused("container identity mismatch")
        return result

    def _validate_created(self, obj, run, image_id):
        spec, limits = run["spec"], self.policy["execution_preview"]
        cfg, host, state = obj.get("Config"), obj.get("HostConfig"), obj.get("State")
        if not all(isinstance(item, dict) for item in (cfg, host, state)):
            raise RuntimeRefused("container details unavailable")
        labels = cfg.get("Labels") or {}
        if (not isinstance(labels, dict) or labels.get(LABEL) != str(run["id"]) or obj.get("Image") != image_id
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

    def start(self, run):
        if not self.preflight(run):
            raise RuntimeRefused("host resources are no longer available")
        spec = run["spec"]
        image = self.inspector(spec["image"])
        assessment = assess_image(spec, self.policy, image)
        preview = preview_cpu_job(spec, self.policy, image)
        project = "gnuvil-cpu-run-" + str(run["id"])
        existing = self.command(("ps", "--all", "--quiet", "--no-trunc", "--filter", "label=com.docker.compose.project=" + project), timeout=3).splitlines()
        if existing: raise RuntimeRefused("project already exists")
        compose = yaml.safe_load(preview["compose"])
        compose.pop("x-gnuvil-preview-only", None)
        compose["name"] = project
        service = compose["services"][spec["id"]]
        service["image"] = assessment["image_id"]
        service["runtime"] = "runc"
        service["security_opt"].append("seccomp=builtin")
        service["labels"] = {LABEL: str(run["id"])}
        source = self._cpu_storage_source(spec["id"])
        if source:
            from platform_member_storage import MemberStorage
            service["volumes"] = [MemberStorage.compose_bind(source)]
            service["labels"][STORAGE_LABEL] = spec["id"]
        document = yaml.safe_dump(compose, sort_keys=True)
        self.command(("compose", "--project-directory", "/run/gnuvil-ai", "--project-name", project,
                      "--file", "-", "--profile", "member-" + spec["id"], "create", "--no-build",
                      "--pull", "never", "--no-recreate", spec["id"]), input_text=document, timeout=15)
        ids = self.command(("ps", "--all", "--quiet", "--no-trunc", "--filter", "label=" + LABEL + "=" + str(run["id"]),
                            "--filter", "label=com.docker.compose.project=" + project), timeout=3).splitlines()
        if len(ids) != 1 or not CONTAINER_ID.fullmatch(ids[0]): raise RuntimeRefused("container not uniquely identified")
        obj = self._inspect(ids[0])
        if source:
            from platform_member_storage import MemberStorage
            if (obj["Config"]["Labels"].get(STORAGE_LABEL) != spec["id"]
                    or self._cpu_storage_source(spec["id"]) != source):
                raise RuntimeRefused("service storage label or source changed")
            MemberStorage.isolate_for_validation(obj, source)
        self._validate_created(obj, run, assessment["image_id"])
        started = self.command(("start", "--", ids[0]), timeout=5).strip()
        if started != ids[0]: raise RuntimeRefused("container start not confirmed")
        return ids[0]

    def _owned(self, run):
        obj = self._inspect(run["container_id"])
        cfg = obj.get("Config") or {}
        labels = cfg.get("Labels") or {}
        if not isinstance(labels, dict) or labels.get(LABEL) != str(run["id"]):
            raise RuntimeRefused("container ownership mismatch")
        return obj

    def find_lost_container(self, run):
        """Identify one container when a crash happened before its ID was saved.

        Both the job label and the deterministic Compose project must identify
        exactly the same single container; never infer safety from no result.
        """
        run_id = run.get("id")
        if type(run_id) is not int or run_id < 1 or run.get("container_id"):
            raise RuntimeRefused("invalid recovery request")
        project = "gnuvil-cpu-run-" + str(run_id)
        def find(label):
            return self.command(("ps", "--all", "--quiet", "--no-trunc", "--filter", "label=" + label), timeout=3).splitlines()
        by_run = find(LABEL + "=" + str(run_id))
        by_project = find("com.docker.compose.project=" + project)
        if len(by_run) != 1 or len(by_project) != 1 or by_run != by_project or not CONTAINER_ID.fullmatch(by_run[0]):
            return None
        obj = self._inspect(by_run[0])
        labels = (obj.get("Config") or {}).get("Labels") or {}
        if (not isinstance(labels, dict) or labels.get(LABEL) != str(run_id)
                or labels.get("com.docker.compose.project") != project):
            return None
        return by_run[0]

    def observe(self, run):
        obj = self._owned(run)
        state = obj.get("State") or {}
        status = state.get("Status")
        if status == "running": return {"id": run["container_id"], "state": "running"}
        if status == "exited" and type(state.get("ExitCode")) is int:
            return {"id": run["container_id"], "state": "exited", "exit_code": state["ExitCode"]}
        raise RuntimeRefused("container state is unknown")

    def cleanup_present(self, run):
        container_id = run["container_id"]
        if not isinstance(container_id, str) or not CONTAINER_ID.fullmatch(container_id):
            raise RuntimeRefused("recorded container identity missing")
        project = "gnuvil-cpu-run-" + str(run["id"])
        filters = ("id=" + container_id, "label=" + LABEL + "=" + str(run["id"]),
                   "label=com.docker.compose.project=" + project)
        candidates = [self.command(("ps", "--all", "--quiet", "--no-trunc", "--filter", selector), timeout=1.5).splitlines()
                      for selector in filters]
        if not any(candidates):
            return False
        if any(ids != [container_id] for ids in candidates):
            raise RuntimeRefused("recorded job does not match current resources")
        obj = self._owned(run)
        state = obj["State"]
        if ((obj["Config"]["Labels"] or {}).get("com.docker.compose.project") != project
                or state.get("Status") != "exited" or state.get("ExitCode") != run["exit_code"]):
            raise RuntimeRefused("job exit must match its recorded result")
        return True

    def remove_exited(self, run):
        if self.cleanup_present(run):
            container_id = run["container_id"]
            if self.command(("container", "rm", "--", container_id), timeout=3).strip() != container_id:
                raise RuntimeRefused("container removal not confirmed")

    def logs(self, run):
        self._owned(run)
        text = self.command(("logs", "--tail", "200", "--", run["container_id"]), timeout=3, max_output=65536, combine_stderr=True)
        return "".join(c for c in text if c in "\n\t" or ord(c) >= 32 and ord(c) != 127)
