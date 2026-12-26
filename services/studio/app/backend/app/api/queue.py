import logging

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect

from app.api.admin import is_gpu_admin, may_manage
from app.core.comfyui_client import comfyui_client
from app.services import lifecycle, queue_service, db

router = APIRouter()
logger = logging.getLogger(__name__)

TERMINAL_STATUSES = {"completed", "failed", "cancelled"}


@router.get("/queue")
async def get_queue():
    return queue_service.get_queue_snapshot()


def may_cancel(owner: dict | None, actor: dict | None) -> bool:
    """A job can be cancelled by whoever sent it or by an operator account. A job whose sender is
    unknown (for example sent from inside the VM) stays open to everyone, as before."""
    if owner is None:
        return True
    if actor is None:
        return False
    return actor["uid"] == owner["uid"] or is_gpu_admin(actor)


@router.get("/queue/detail")
async def queue_detail():
    actor = lifecycle.CURRENT_ACTOR.get()
    jobs = []
    for job in queue_service.get_queue_detail():
        owner = job.pop("owner")
        jobs.append({
            **job,
            "owner_name": owner["name"] if owner else None,
            "mine": bool(owner and actor and owner["uid"] == actor["uid"]),
            "can_cancel": may_cancel(owner, actor),
        })
    return {
        "jobs": jobs,
        "comfy": await comfyui_client.get_queue_counts(),
        "viewer": {"name": actor["name"] if actor else None, "is_admin": is_gpu_admin(actor)},
    }


@router.post("/cancel/{generation_id}")
async def cancel(generation_id: int):
    row = db.get_generation(generation_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Generation not found")
    if row["status"] not in ("queued", "running"):
        raise HTTPException(status_code=400, detail=f"취소할 수 없는 상태입니다: {row['status']}")
    owner = queue_service.job_owner(generation_id)
    actor = lifecycle.CURRENT_ACTOR.get()
    if not may_cancel(owner, actor):
        raise HTTPException(status_code=403, detail="다른 사람의 요청은 취소할 수 없습니다.")
    if owner is not None and actor is not None and owner["uid"] != actor["uid"]:
        logger.warning("cancel of #%s (sent by %s) by operator %s", generation_id, owner["name"], actor["username"])

    ok = await queue_service.request_cancel(generation_id)
    if not ok:
        raise HTTPException(status_code=409, detail="이미 종료된 작업입니다.")
    return {"generation_id": generation_id, "status": "cancelling"}


@router.websocket("/ws/progress/{generation_id}")
async def ws_progress(websocket: WebSocket, generation_id: int):
    # The admission middleware skips non-HTTP scopes, so the handshake carries the identity here.
    actor = lifecycle.actor_from_headers(websocket.headers)
    await websocket.accept()

    row = db.get_generation(generation_id)
    if row is None:
        await websocket.send_json({"type": "error", "message": "Generation not found"})
        await websocket.close()
        return

    if not may_manage(row["owner_uid"], actor):
        await websocket.send_json({"type": "error", "message": "다른 사람의 작업 상태는 볼 수 없습니다."})
        await websocket.close()
        return

    if row["status"] in TERMINAL_STATUSES:
        await websocket.send_json({"type": row["status"], "image_path": row["image_path"]})
        await websocket.close()
        return

    q = queue_service.subscribe(generation_id)
    try:
        await websocket.send_json({"type": "status", "status": row["status"]})
        pos = queue_service.queue_position(generation_id)
        if row["status"] == "queued" and pos is not None:
            await websocket.send_json({"type": "queue", "ahead": pos})
        while True:
            message = await q.get()
            await websocket.send_json(message)
            if message.get("type") in TERMINAL_STATUSES:
                break
    except WebSocketDisconnect:
        pass
    finally:
        queue_service.unsubscribe(generation_id, q)
        await websocket.close()
