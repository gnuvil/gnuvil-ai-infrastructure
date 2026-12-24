"""Bind a service-specific filesystem with a verified capacity to /data."""
import os
from pathlib import Path
import stat

from platform_sandbox import RuntimeRefused
from platform_state import SERVICE_ID


class MemberStorage:
    def __init__(self, root, limits, uid, gid, *, mountinfo=Path("/proc/self/mountinfo")):
        self.root, self.mountinfo = Path(root), mountinfo
        if (not self.root.is_absolute() or not isinstance(limits, dict)
                or any(not isinstance(key, str) or not SERVICE_ID.fullmatch(key)
                       or type(size) is not int or not 64 <= size <= 1048576 for key, size in limits.items())):
            raise ValueError("invalid member storage policy")
        self.limits, self.uid, self.gid = dict(limits), uid, gid

    @staticmethod
    def compose_bind(source):
        return {"type": "bind", "source": source, "target": "/data",
                "bind": {"create_host_path": False, "propagation": "rprivate"}}

    def source(self, service_id):
        volume = self._verified_volume(service_id)
        return volume[0] if volume else None

    def pending(self, service_id):
        """A fixed, empty marker in a verified per-service volume. Never read its contents."""
        directory = self.source(service_id)
        if not directory:
            raise RuntimeRefused("service storage unavailable")
        try:
            entry = (Path(directory) / ".gnuvil-ready").lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(entry.st_mode):
            raise RuntimeRefused("invalid pending marker")
        return True

    def usage(self, service_id):
        volume = self._verified_volume(service_id)
        if volume is None:
            return None
        _, fs = volume
        if not 0 <= fs.f_bavail <= fs.f_bfree <= fs.f_blocks:
            raise RuntimeRefused("storage usage not verified")
        return {"limit_mib": self.limits[service_id], "capacity_bytes": fs.f_blocks * fs.f_frsize,
                "used_bytes": (fs.f_blocks - fs.f_bfree) * fs.f_frsize,
                "available_bytes": fs.f_bavail * fs.f_frsize}

    def _verified_volume(self, service_id):
        if service_id not in self.limits:
            return None
        mount = self.root / service_id
        data = mount / "data"
        if data.resolve() != data:
            raise RuntimeRefused("unexpected storage path")
        for path in (self.root, mount):
            entry = path.lstat()
            if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != 0 or entry.st_mode & 0o022:
                raise RuntimeRefused("storage directory must be protected")
        # Linux mountinfo escapes spaces and backslashes in mount paths.
        target = str(mount).replace("\\", r"\134").replace(" ", r"\040").replace("\t", r"\011").replace("\n", r"\012")
        mounts = [line.split(" - ", 1)[0].split() for line in self.mountinfo.read_text().splitlines()]
        matching = [row for row in mounts if len(row) >= 6 and row[4] == target]
        if (len(matching) != 1 or matching[0][3] != "/"
                or not {"rw", "nosuid", "nodev", "noexec"}.issubset(matching[0][5].split(","))):
            raise RuntimeRefused("dedicated storage mount not verified")
        device = matching[0][2]
        if any(len(row) >= 6 and (row[4].startswith(target + "/") or
                                   (row[2] == device and row[4] != target)) for row in mounts):
            raise RuntimeRefused("storage mount is shared or has nested mounts")
        entry = data.lstat()
        if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid != self.uid
                or entry.st_gid != self.gid or entry.st_mode & 0o077
                or f"{os.major(entry.st_dev)}:{os.minor(entry.st_dev)}" != device):
            raise RuntimeRefused("service data ownership or device mismatch")
        fs = os.statvfs(data)
        capacity = fs.f_blocks * fs.f_frsize
        if not 0 < capacity <= self.limits[service_id] * 1048576:
            raise RuntimeRefused("storage exceeds approved capacity")
        return str(data), fs

    @staticmethod
    def isolate_for_validation(obj, source):
        """Remove only the exact approved mount from the inspection copy."""
        if source is None:
            return
        host = obj["HostConfig"]
        mounts = host.get("Mounts") or []
        matching = [item for item in mounts if item.get("Target") == "/data"]
        if (len(matching) != 1 or matching[0].get("Type") != "bind"
                or matching[0].get("Source") != source or matching[0].get("ReadOnly", False)
                or (matching[0].get("BindOptions") or {}).get("Propagation") != "rprivate"):
            raise RuntimeRefused("service storage bind configuration mismatch")
        runtime_mounts = obj.get("Mounts") or []
        matching_runtime = [item for item in runtime_mounts if item.get("Destination") == "/data"]
        if (len(matching_runtime) != 1 or matching_runtime[0].get("Type") != "bind"
                or matching_runtime[0].get("Source") != source or matching_runtime[0].get("RW") is not True
                or matching_runtime[0].get("Propagation") != "rprivate"):
            raise RuntimeRefused("service storage mount mismatch")
        host["Mounts"] = [item for item in mounts if item is not matching[0]]
        obj["Mounts"] = [item for item in runtime_mounts if item is not matching_runtime[0]]


def configured_member_storage(policy):
    """Load the shared optional policy once per runtime initialization."""
    if os.environ.get("PLATFORM_MEMBER_STORAGE") != "1":
        return None
    import yaml
    from platform_identity_lookup import read_api_token
    from service_config import UniqueKeyLoader

    try:
        limits = yaml.load(read_api_token(Path("/etc/gnuvil-ai/member-storage.yaml")), Loader=UniqueKeyLoader)
    except yaml.YAMLError as exc:
        raise ValueError("invalid member storage policy") from exc
    data_root = Path(os.environ.get("GNUVIL_DATA_ROOT", "/srv/ai-data"))
    execution = policy["execution_preview"]
    return MemberStorage(data_root / "member-services", limits, execution["uid"], execution["gid"])
