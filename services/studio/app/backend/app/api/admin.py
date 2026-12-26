"""Operator tools for the shared GPU.

Only Authentik users listed in STUDIO_GPU_ADMINS (comma-separated usernames) may use them. The user
comes from lifecycle.CURRENT_ACTOR, which the admission middleware fills only from a trusted proxy;
with no trusted identity, or an empty list, every request is refused.
"""

import asyncio
import logging
import os

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.core.comfyui_client import COMFYUI_OFF_MESSAGE, comfyui_client
from app.services import lifecycle, queue_service, vram_manager

router = APIRouter()
logger = logging.getLogger(__name__)

GPU_ADMINS = frozenset(name.strip() for name in os.environ.get("STUDIO_GPU_ADMINS", "").split(",") if name.strip())

# ComfyUI unloads on its worker loop: at once when idle, otherwise after the running prompt.
UNLOAD_WAIT_SECONDS = 20
# What an empty ComfyUI process still holds (CUDA context and allocator), on the V100 ~300-600 MB.
IDLE_VRAM_MB = 1024


def _actor() -> dict | None:
    return lifecycle.CURRENT_ACTOR.get()


def is_gpu_admin(actor: dict | None) -> bool:
    return bool(actor) and actor.get("username") in GPU_ADMINS


def may_manage(owner_uid: str, actor: dict | None) -> bool:
    """A stored row belongs to whoever sent it, and operator accounts may manage any of them.

    A row with no recorded owner was created without a trusted identity, so only an operator may
    manage it — the same fail-closed rule the GPU admin list uses when it is empty.
    """
    if is_gpu_admin(actor):
        return True
    return bool(owner_uid) and bool(actor) and actor["uid"] == owner_uid


def _mb(status) -> float | None:
    return round(status.used_mb, 1) if status is not None else None


@router.get("/me")
async def me():
    actor = _actor()
    return {
        "user": {"name": actor["name"], "username": actor["username"]} if actor else None,
        "can_unload_gpu": is_gpu_admin(actor),
        "is_operator": is_gpu_admin(actor),
    }


class UnloadRequest(BaseModel):
    # False: let running and queued jobs finish; ComfyUI unloads after the current one.
    # True: cancel every Studio job, clear ComfyUI's own queue and interrupt it, then unload now.
    stop_jobs: bool = False


@router.post("/gpu/unload")
async def unload_gpu(req: UnloadRequest):
    actor = _actor()
    if not is_gpu_admin(actor):
        raise HTTPException(status_code=403, detail="GPU 메모리 비우기는 허용된 계정만 쓸 수 있습니다.")
    if not await comfyui_client.is_available():
        raise HTTPException(status_code=503, detail=COMFYUI_OFF_MESSAGE)

    before = await vram_manager.read_vram()
    snapshot = queue_service.get_queue_snapshot()
    # The running job stays in the queue order until it finishes, so dedupe.
    pending_ids = list(dict.fromkeys(([snapshot["current"]] if snapshot["current"] is not None else []) + list(snapshot["queued"])))

    cancelled: list[int] = []
    if req.stop_jobs:
        for generation_id in pending_ids:
            if await queue_service.request_cancel(generation_id):
                cancelled.append(generation_id)
        await comfyui_client.stop_all()

    if not await comfyui_client.free_memory():
        raise HTTPException(status_code=502, detail="ComfyUI에 메모리 비우기를 요청하지 못했습니다.")

    logger.warning(
        "GPU unload by %s (stop_jobs=%s, cancelled=%s, vram_before=%s MB)",
        actor["username"], req.stop_jobs, cancelled, _mb(before),
    )

    waiting = bool(pending_ids) and not req.stop_jobs
    after = before
    if not waiting:
        for _ in range(UNLOAD_WAIT_SECONDS):
            await asyncio.sleep(1)
            after = await vram_manager.read_vram()
            if after is not None and after.used_mb <= IDLE_VRAM_MB:
                break

    return {
        "status": "scheduled" if waiting else "unloaded",
        "waiting_jobs": len(pending_ids) if waiting else 0,
        "cancelled": cancelled,
        "vram_before_mb": _mb(before),
        "vram_after_mb": _mb(after),
        "vram_total_mb": round(before.total_mb, 1) if before is not None else None,
    }
