"""Closed Compose definition for one member GPU workload.

This module only builds data: it never writes files, calls Docker or admits a
workload. The GPU runtime adds the verified device and lease labels, then checks
the created container against the same limits before starting it.
"""

from platform_image import assess_image
from platform_state import validate_policy, validate_spec


class SandboxUnavailable(Exception):
    """The service cannot be represented by the supported isolation policy."""


def sandbox_compose(spec, policy, metadata):
    policy = validate_policy(policy)
    spec = validate_spec(spec, policy)
    if not spec["gpu"]:
        raise SandboxUnavailable("GPU 서비스만 실행할 수 있습니다.")
    inspection = assess_image(spec, policy, metadata)
    if inspection["declared_volume_count"]:
        raise SandboxUnavailable("볼륨이 선언된 이미지는 저장소 정책을 확인하기 전까지 실행할 수 없습니다.")
    limits = policy["execution_preview"]
    service = spec["id"]
    # Compose interpolates '$' even in quoted YAML; '$$' preserves the literal.
    environment = {name: value.replace("$", "$$") for name, value in spec["environment"].items()}
    definition = {
        "platform": "linux/amd64", "image": inspection["image_id"], "profiles": ["member-" + service],
        "pull_policy": "never", "restart": "no", "stop_signal": "SIGTERM", "user": f"{limits['uid']}:{limits['gid']}",
        "read_only": True, "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"],
        "pids_limit": spec["pids"], "cpus": str(spec["cpus"]), "mem_limit": f"{spec['memory_mib']}m",
        "memswap_limit": f"{spec['memory_mib']}m",
        "tmpfs": [f"/tmp:size={limits['tmpfs_mib']}m,noexec,nosuid,nodev"],
        "logging": {"driver": "json-file", "options": {"max-size": f"{limits['log_max_mib']}m",
                                                       "max-file": str(limits['log_max_files'])}},
        "healthcheck": {"disable": True},
    }
    if environment:
        definition["environment"] = environment
    compose = {"name": "gnuvil-member-" + service, "services": {service: definition}}
    if spec["mode"] == "service":
        # Reachable only through the authenticated gateway; never published.
        definition["networks"] = ["isolated"]
        definition["expose"] = [str(spec["port"])]
        compose["networks"] = {"isolated": {"internal": True}}
    else:
        definition["network_mode"] = "none"
    return compose
