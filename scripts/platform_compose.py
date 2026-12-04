"""Generate isolated CPU job Compose previews, without starting workloads.

This module intentionally does not write files, call Docker, or admit jobs.
The output is a review artifact and is not an authorization to run a workload.
"""

import hashlib

import yaml

from platform_image import assess_image
from platform_state import validate_policy, validate_spec


class PreviewUnavailable(Exception):
    """The service cannot be represented by the supported preview policy."""


def preview_cpu_job(spec, policy, metadata):
    policy = validate_policy(policy)
    spec = validate_spec(spec, policy)
    if spec["gpu"] or spec["mode"] != "job":
        raise PreviewUnavailable("CPU 일회성 작업만 격리 구성 미리보기를 지원합니다.")
    inspection = assess_image(spec, policy, metadata)
    if inspection["declared_volume_count"]:
        raise PreviewUnavailable("볼륨이 선언된 이미지는 저장소 정책을 확인하기 전까지 미리볼 수 없습니다.")
    limits = policy["execution_preview"]
    service = spec["id"]
    # Compose interpolates '$' even in quoted YAML; '$$' preserves the literal.
    environment = {name: value.replace("$", "$$") for name, value in spec["environment"].items()}
    definition = {
        "platform": "linux/amd64", "image": spec["image"], "profiles": ["member-" + service],
        "pull_policy": "never", "restart": "no", "stop_signal": "SIGTERM", "user": f"{limits['uid']}:{limits['gid']}",
        "read_only": True, "network_mode": "none", "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"], "pids_limit": spec["pids"],
        "cpus": str(spec["cpus"]), "mem_limit": f"{spec['memory_mib']}m",
        "memswap_limit": f"{spec['memory_mib']}m",
        "tmpfs": [f"/tmp:size={limits['tmpfs_mib']}m,noexec,nosuid,nodev"],
        "logging": {"driver": "json-file", "options": {"max-size": f"{limits['log_max_mib']}m", "max-file": str(limits['log_max_files'])}},
        "healthcheck": {"disable": True},
    }
    if environment:
        definition["environment"] = environment
    compose = {"name": "gnuvil-member-" + service,
               "x-gnuvil-preview-only": "Review only; no workload execution is enabled",
               "services": {service: definition}}
    document = yaml.safe_dump(compose, allow_unicode=True, sort_keys=True)
    fingerprint = hashlib.sha256(document.encode("utf-8")).hexdigest()
    return {"compose": document,
            "compose_sha256": fingerprint, "image_id": inspection["image_id"],
            "executable": False,
            "blockers": ["컨테이너 실행 및 총 메모리·디스크 사용량 관리가 아직 구현되지 않았습니다.",
                         "Ivy Bridge CPU 명령어 호환성은 실제 대상 환경에서 확인해야 합니다.",
                         "일회성 작업의 최대 실행 시간 및 정상 종료 관리가 아직 구현되지 않았습니다."]}
