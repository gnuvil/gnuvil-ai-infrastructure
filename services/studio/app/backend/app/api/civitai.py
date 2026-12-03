"""Find LoRAs on Civitai and install them into the shared LoRA folder.

Searching is open to everyone. Installing writes to the server (shared by every user, counted in the
backups), so only operator accounts (STUDIO_GPU_ADMINS) may do it. Only .safetensors files are taken,
each checked against the SHA-256 Civitai publishes. NSFW models and models Civitai marks as depicting
minors or real people are left out. Many creators allow downloads only to signed-in users: put a
Civitai API key in CIVITAI_TOKEN_FILE (read on every request, so no restart is needed).
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import time
import uuid
from pathlib import Path

import aiohttp
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.api.admin import is_gpu_admin
from app.services import lifecycle

router = APIRouter()
logger = logging.getLogger(__name__)

API_BASE = os.environ.get("CIVITAI_API_BASE", "https://civitai.com").rstrip("/")
INSTALL_DIR = Path(os.environ.get("CIVITAI_LORA_DIR", "/models/loras-civitai"))
TOKEN_FILE = Path(os.environ.get("CIVITAI_TOKEN_FILE", "/run/gnuvil-civitai/token"))
SUBFOLDER = "civitai"  # ComfyUI lists the files as civitai/<file>
MAX_FILE_BYTES = 1024 ** 3
MIN_FREE_BYTES = 5 * 1024 ** 3
BASES = {"noobai": ["Illustrious", "NoobAI"], "sdxl": ["SDXL 1.0"], "all": []}
SORTS = {"downloads": "Most Downloaded", "rating": "Highest Rated", "newest": "Newest"}
LOGIN_REQUIRED = "이 LoRA는 Civitai 로그인이 필요합니다. 운영자가 서버에 Civitai API 키를 넣으면 받을 수 있습니다."

_installs: dict[str, dict] = {}
_install_lock = asyncio.Lock()


def _token() -> str:
    try:
        return TOKEN_FILE.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def _auth_headers() -> dict:
    token = _token()
    return {"Authorization": f"Bearer {token}"} if token else {}


def install_name(file_name: str, version_id: int) -> str:
    """A safe, unique file name: the original stem plus the Civitai version id."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(file_name).stem).strip("._-")[:60] or "lora"
    return f"{stem}-{version_id}.safetensors"


def blocked(model: dict) -> bool:
    return bool(model.get("nsfw") or model.get("minor") or model.get("poi"))

def too_big_message(size: int) -> str: 
    """Say how big the file is, not only that it is too big."""
    return f"파일이 너무 큽니다 ({size / 1024 ** 3:.1f}GB, 최대 {MAX_FILE_BYTES / 1024 ** 3:.0f}GB)."

def pick_file(version: dict) -> dict | None:
    for f in version.get("files", []):
        if (f.get("type") == "Model" and (f.get("metadata") or {}).get("format") == "SafeTensor"
                and (f.get("hashes") or {}).get("SHA256")):
            return f
    return None


def pick_version(model: dict, bases: list[str]) -> tuple[dict | None, dict | None]:
    for version in model.get("modelVersions", []):  # newest first
        if bases and version.get("baseModel") not in bases:
            continue
        file = pick_file(version)
        if file is not None:
            return version, file
    return None, None


def thumbnail(version: dict) -> str | None:
    for image in version.get("images", []):
        if image.get("type", "image") == "image" and image.get("nsfwLevel", 99) <= 1 and image.get("url"):
            return image["url"].replace("/original=true/", "/width=320/")
    return None


async def _get_json(url: str, params=None) -> dict:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.get(url, params=params, headers=_auth_headers()) as resp:
                if resp.status == 404:
                    raise HTTPException(status_code=404, detail="Civitai에서 찾을 수 없습니다.")
                if resp.status != 200:
                    raise HTTPException(status_code=502, detail=f"Civitai가 오류를 돌려줬습니다 ({resp.status}).")
                return await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise HTTPException(status_code=502, detail="Civitai에 연결하지 못했습니다.") from None


@router.get("/civitai/search")
async def search(q: str = "", base: str = "noobai", sort: str = "downloads", cursor: str | None = None):
    bases = BASES.get(base, BASES["noobai"])
    params = [("types", "LORA"), ("limit", "24"), ("nsfw", "false"), ("sort", SORTS.get(sort, SORTS["downloads"]))]
    if q.strip():
        params.append(("query", q.strip()[:100]))
    params += [("baseModels", b) for b in bases]
    if cursor:
        params.append(("cursor", cursor[:200]))
    data = await _get_json(f"{API_BASE}/api/v1/models", params)

    items = []
    for model in data.get("items", []):
        if blocked(model):
            continue
        version, file = pick_version(model, bases)
        if version is None:
            continue
        name = install_name(file["name"], version["id"])
        items.append({
            "model_id": model["id"],
            "name": model.get("name", ""),
            "creator": (model.get("creator") or {}).get("username"),
            "downloads": (model.get("stats") or {}).get("downloadCount", 0),
            "url": f"https://civitai.com/models/{model['id']}?modelVersionId={version['id']}",
            "version_id": version["id"],
            "version_name": version.get("name", ""),
            "base_model": version.get("baseModel", ""),
            "trained_words": [w for w in version.get("trainedWords", []) if isinstance(w, str)][:10],
            "size_mb": round((file.get("sizeKB") or 0) / 1024, 1),
            "thumbnail": thumbnail(version),
            "commercial_use": model.get("allowCommercialUse") or [],
            "installed_as": f"{SUBFOLDER}/{name}" if (INSTALL_DIR / name).is_file() else None,
        })
    actor = lifecycle.CURRENT_ACTOR.get()
    return {
        "items": items,
        "next_cursor": (data.get("metadata") or {}).get("nextCursor"),
        "can_install": is_gpu_admin(actor),
        "has_token": bool(_token()),
    }


class InstallRequest(BaseModel):
    version_id: int


@router.post("/civitai/install")
async def install(req: InstallRequest):
    actor = lifecycle.CURRENT_ACTOR.get()
    if not is_gpu_admin(actor):
        raise HTTPException(status_code=403, detail="LoRA 설치는 운영자 계정만 할 수 있습니다.")
    version = await _get_json(f"{API_BASE}/api/v1/model-versions/{req.version_id}")
    # the version only carries part of the model's flags (no "minor"), so read the model itself
    model = version.get("model") or {}
    if version.get("modelId"):
        model = {**model, **await _get_json(f"{API_BASE}/api/v1/models/{version['modelId']}")}
    if model.get("type") not in (None, "LORA"):
        raise HTTPException(status_code=400, detail="LoRA가 아닙니다.")
    if blocked(model):
        raise HTTPException(status_code=400, detail="NSFW·미성년·실존 인물로 표시된 모델은 설치하지 않습니다.")
    file = pick_file(version)
    if file is None:
        raise HTTPException(status_code=400, detail="설치할 수 있는 .safetensors 파일이 없습니다.")
    size = int((file.get("sizeKB") or 0) * 1024)
    if size > MAX_FILE_BYTES:
        raise HTTPException(status_code=400, detail=too_big_message(size))
    name = install_name(file["name"], req.version_id)
    installed_as = f"{SUBFOLDER}/{name}"
    if (INSTALL_DIR / name).is_file():
        return {"install_id": None, "state": "done", "installed_as": installed_as}
    try:
        free = shutil.disk_usage(INSTALL_DIR).free
    except OSError:
        raise HTTPException(status_code=500, detail="LoRA 설치 폴더가 없습니다. 운영자가 setup-data.sh를 실행해야 합니다.") from None
    if free - size < MIN_FREE_BYTES:
        raise HTTPException(status_code=507, detail="서버 디스크 공간이 부족합니다.")

    install_id = uuid.uuid4().hex[:12]
    _installs[install_id] = {
        "install_id": install_id, "state": "queued", "bytes": 0, "total": size, "error": None,
        "installed_as": installed_as, "trained_words": [w for w in version.get("trainedWords", []) if isinstance(w, str)][:10],
    }
    meta = {
        "model_id": version.get("modelId"), "model_name": model.get("name"), "version_id": req.version_id,
        "version_name": version.get("name"), "base_model": version.get("baseModel"),
        "trained_words": version.get("trainedWords", []), "sha256": file["hashes"]["SHA256"],
        "source": f"https://civitai.com/models/{version.get('modelId')}?modelVersionId={req.version_id}",
        "installed_by": actor["username"], "installed_at": int(time.time()),
    }
    asyncio.create_task(_download(install_id, file["downloadUrl"], file["hashes"]["SHA256"], name, meta))
    logger.warning("Civitai install %s by %s: version %s -> %s", install_id, actor["username"], req.version_id, installed_as)
    return {"install_id": install_id, "state": "queued", "installed_as": installed_as}


@router.get("/civitai/installs/{install_id}")
async def install_status(install_id: str):
    status = _installs.get(install_id)
    if status is None:
        raise HTTPException(status_code=404, detail="설치 기록이 없습니다.")
    return status


async def _download(install_id: str, url: str, sha256: str, name: str, meta: dict) -> None:
    status = _installs[install_id]
    part = INSTALL_DIR / f".{name}.part"
    async with _install_lock:  # one download at a time
        status["state"] = "downloading"
        digest = hashlib.sha256()
        try:
            timeout = aiohttp.ClientTimeout(total=3600, sock_read=120)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=_auth_headers()) as resp:
                    if resp.status in (401, 403):
                        raise RuntimeError(LOGIN_REQUIRED)
                    if resp.status != 200:
                        raise RuntimeError(f"다운로드에 실패했습니다 ({resp.status}).")
                    with part.open("wb") as out:
                        async for chunk in resp.content.iter_chunked(1024 * 1024):
                            status["bytes"] += len(chunk)
                            if status["bytes"] > MAX_FILE_BYTES:
                                raise RuntimeError("파일이 너무 큽니다 (최대 1GB).")
                            digest.update(chunk)
                            out.write(chunk)
            status["state"] = "verifying"
            if digest.hexdigest().lower() != sha256.lower():
                raise RuntimeError("받은 파일의 SHA-256이 Civitai에 공개된 값과 다릅니다.")
            os.replace(part, INSTALL_DIR / name)
            (INSTALL_DIR / f"{name}.civitai.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
            status["state"] = "done"
        except (aiohttp.ClientError, asyncio.TimeoutError):
            status.update(state="error", error="Civitai에서 받는 중 연결이 끊겼습니다.")
        except RuntimeError as error:
            status.update(state="error", error=str(error))
        except OSError as error:
            status.update(state="error", error=f"파일을 쓰지 못했습니다: {error.strerror}")
        finally:
            part.unlink(missing_ok=True)
            if status["state"] != "done":
                logger.warning("Civitai install %s failed: %s", install_id, status["error"])
