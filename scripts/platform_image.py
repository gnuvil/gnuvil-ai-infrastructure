"""Read-only local image inspection and a non-executable deployment plan.

Image metadata is untrusted. The Docker CLI is invoked with an argument vector;
no pull, build, container operation, shell, or registry credentials are used.
"""

import json
import os
import re
import selectors
import subprocess
import time

from platform_state import LOCAL_IMAGE, validate_spec

DOCKER = ("/usr/bin/docker", "--host=unix:///var/run/docker.sock")
MAX_BYTES = 262144
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}\Z")
PORT = re.compile(r"([0-9]{1,5})/(tcp|udp)\Z")


class ImageUnavailable(Exception):
    """The image is missing or the local engine cannot be inspected safely."""


class ImageMismatch(Exception):
    """Local engine metadata failed an explicit image identity check."""


def inspect_local(image, *, timeout=2):
    """Return bounded image metadata; never include stderr in an API response."""
    try:
        process = subprocess.Popen((*DOCKER, "image", "inspect", "--format={{json .}}", "--", image),
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   stdin=subprocess.DEVNULL, close_fds=True,
                                   env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/nonexistent", "DOCKER_CONFIG": "/nonexistent"})
    except OSError as exc:
        raise ImageUnavailable from exc
    output = bytearray()
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ImageUnavailable("inspection timeout")
                if not selector.select(remaining):
                    raise ImageUnavailable("inspection timeout")
                chunk = os.read(process.stdout.fileno(), min(65536, MAX_BYTES + 1 - len(output)))
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > MAX_BYTES:
                    raise ImageUnavailable("inspection output too large")
        remaining = deadline - time.monotonic()
        if remaining <= 0 or process.wait(timeout=remaining) != 0:
            raise ImageUnavailable("image not available")
        try:
            metadata = json.loads(output)
        except (ValueError, UnicodeError) as exc:
            raise ImageUnavailable("invalid image metadata") from exc
        if not isinstance(metadata, dict):
            raise ImageUnavailable("invalid image metadata")
        return metadata
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ImageUnavailable from exc
    finally:
        if process.poll() is None:
            try:
                process.kill()  # Only the inspection CLI process; never a container.
            except ProcessLookupError:
                pass
        try:
            process.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            pass
        process.stdout.close()


def canonical_repo_digest(reference):
    """Normalize Docker Hub short names while keeping other registries distinct."""
    repo, sep, digest = reference.partition("@")
    if not sep or not IMAGE_ID.fullmatch(digest):
        return None
    first, slash, path = repo.partition("/")
    explicit_host = slash and ("." in first or ":" in first or first == "localhost")
    host, path = (first, path) if explicit_host else ("docker.io", repo)
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?", host):
        return None
    if not all(re.fullmatch(r"[a-z0-9][a-z0-9._-]*", part) for part in path.split("/")):
        return None
    if host in {"docker.io", "index.docker.io"}:
        host = "docker.io"
        if "/" not in path:
            path = "library/" + path
    return host, path, digest


def assess_image(spec, policy, metadata):
    """Compare locally reported digest/platform; never infer CPU or CUDA support."""
    spec = validate_spec(spec, policy)
    return _assess_metadata(spec["image"], metadata)


def inspect_registration_image(image, policy, inspector):
    """Expose only safe metadata for an immutable local image ID."""
    if not policy["images"]["allow_local"] or not isinstance(image, str) or not LOCAL_IMAGE.fullmatch(image):
        raise ValueError("서버에 준비된 전체 sha256 이미지 ID를 입력하세요.")
    return _assess_metadata(image, inspector(image))


def _assess_metadata(image, metadata):
    if not isinstance(metadata, dict):
        raise ImageMismatch("이미지 메타데이터를 확인할 수 없습니다.")
    image_id = metadata.get("Id")
    if not isinstance(image_id, str) or not IMAGE_ID.fullmatch(image_id):
        raise ImageMismatch("이미지 다이제스트를 확인할 수 없습니다.")
    if LOCAL_IMAGE.fullmatch(image):
        if image_id != image:
            raise ImageMismatch("로컬 이미지 ID가 등록된 명세와 일치하지 않습니다.")
    else:
        ref, digest = image.rsplit("@", 1)
        repo = ref.rsplit(":", 1)[0]
        reported = metadata.get("RepoDigests")
        if not isinstance(reported, list) or not all(isinstance(item, str) for item in reported):
            raise ImageMismatch("이미지 다이제스트를 확인할 수 없습니다.")
        expected = canonical_repo_digest(f"{repo}@{digest}")
        if expected is None or not any(canonical_repo_digest(item) == expected for item in reported):
            raise ImageMismatch("로컬 이미지의 저장소 다이제스트가 등록된 명세와 일치하지 않습니다.")
    if metadata.get("Os") != "linux" or metadata.get("Architecture") != "amd64":
        raise ImageMismatch("이미지가 linux/amd64가 아닙니다.")
    variant = metadata.get("Variant")
    if variant not in (None, "", "v1", "v2"):
        raise ImageMismatch("지원하지 않는 amd64 이미지 변형입니다.")
    size = metadata.get("Size")
    if type(size) is not int or size < 0:
        raise ImageMismatch("이미지 크기를 확인할 수 없습니다.")
    config = metadata.get("Config")
    if not isinstance(config, dict):
        raise ImageMismatch("이미지 설정을 확인할 수 없습니다.")
    exposed = config.get("ExposedPorts") or {}
    volumes = config.get("Volumes") or {}
    if not isinstance(exposed, dict) or not isinstance(volumes, dict) or len(exposed) > 128:
        raise ImageMismatch("이미지의 포트 또는 볼륨 정보를 확인할 수 없습니다.")
    ports = []
    for value in exposed:
        match = PORT.fullmatch(value) if isinstance(value, str) else None
        if not match or not 1 <= int(match.group(1)) <= 65535:
            raise ImageMismatch("이미지의 포트 정보를 확인할 수 없습니다.")
        ports.append(value)
    # Image-declared paths are untrusted; return only their count.
    return {"image": image, "image_id": image_id, "os": "linux", "architecture": "amd64",
            "variant": variant or None, "size_bytes": size, "exposed_ports": sorted(ports),
            "declared_volume_count": len(volumes), "image_healthcheck_declared": bool(config.get("Healthcheck")),
            "cpu_instruction_compatibility": "unknown", "cuda_sm70_compatibility": "unknown"}


def list_local_image_ids(*, command=None):
    """List bounded immutable IDs without exposing tags or image metadata."""
    from platform_cpu_runtime import RuntimeRefused, docker_command
    try:
        output = (command or docker_command)(("image", "ls", "--all", "--no-trunc", "--format={{.ID}}"), timeout=2, max_output=262144)
    except RuntimeRefused as exc:
        raise ImageUnavailable("image list unavailable") from exc
    if not isinstance(output, str):
        raise ImageUnavailable("invalid image list")
    identifiers = output.splitlines()
    if any(not IMAGE_ID.fullmatch(item) for item in identifiers):
        raise ImageUnavailable("invalid image list")
    unique = sorted(set(identifiers))
    return {"ids": unique[:100], "truncated": len(unique) > 100}


def deployment_plan(spec, policy, inspection):
    """Describe boundaries and unresolved gates; this is not a Compose file."""
    spec = validate_spec(spec, policy)
    if not isinstance(inspection, dict) or inspection.get("image") != spec["image"]:
        raise ValueError("현재 이미지에 대한 검사 결과가 필요합니다.")
    blockers = ["이미지 검사만으로 CPU 작업 실행 권한이나 호스트 자원이 보장되지 않습니다.",
                "이미지의 Ivy Bridge 명령어 호환성은 실제 환경에서 확인해야 합니다."]
    if spec["mode"] == "service":
        blockers.append("웹 접속에는 게이트웨이 구성과 실제 서비스 준비 상태 확인이 필요합니다.")
    if spec["gpu"]:
        blockers.append("GPU 작업 실행에는 승인 버전의 V100 sm_70 호환성 확인이 필요합니다.")
    if inspection["declared_volume_count"]:
        blockers.append("이미지가 볼륨을 선언했습니다. 안전한 저장소 정책 검토가 필요합니다.")
    return {"executable": False, "image": spec["image"], "mode": spec["mode"], "gpu": spec["gpu"],
            "cpus": spec["cpus"], "memory_mib": spec["memory_mib"], "pids": spec["pids"],
            "internal_port": spec["port"], "restart": "no", "blockers": blockers}
