"""Image upscaling with an ESRGAN-style model (models/upscale_models in ComfyUI)."""

import io
import re
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Form, HTTPException, UploadFile
from PIL import Image

from app.core.comfyui_client import COMFYUI_OFF_MESSAGE, ComfyUIUnavailableError, comfyui_client
from app.models.schemas import GenerateResponse
from app.services import db, output_files, queue_service
from app.services.request_logging import log_generation_request
from app.services.workflow_service import build_upscale_workflow

router = APIRouter()

FACTORS = (2, 4)
# Keeps the result a size the browser, the VM's memory and the gallery handle comfortably
# (a 4x of a full 832x1216 render would be 3328x4864).
MAX_OUTPUT_SIDE = 4096
MAX_UPLOAD_BYTES = 25 * 1024 * 1024


def native_scale(model_name: str) -> int:
    """The fixed factor of an upscale model, read from names like RealESRGAN_x4plus or 2x-foo."""
    match = re.search(r"(?:^|[^0-9])x([1-8])(?![0-9])|(?:^|[^0-9a-z])([1-8])x(?![0-9])", model_name.lower())
    if match:
        return int(match.group(1) or match.group(2))
    return 4


def pick_model(models: list[str], wanted: str | None) -> str:
    if wanted:
        if wanted not in models:
            raise HTTPException(status_code=400, detail=f"업스케일 모델을 찾을 수 없습니다: {wanted} (사용 가능: {models})")
        return wanted
    if not models:
        raise HTTPException(status_code=400, detail="업스케일 모델이 없습니다. 운영자가 models/upscale_models에 모델을 넣어야 합니다.")
    # Studio's images are mostly anime-style (NoobAI), so prefer an anime model when there is one.
    return next((m for m in models if "anime" in m.lower()), models[0])


async def checkpoint_to_keep(source_model: str | None) -> str | None:
    """The image model to keep loaded while upscaling: the one used last (most likely the one in VRAM),
    else the source image's. None when neither is a checkpoint ComfyUI has."""
    try:
        checkpoints = set(await comfyui_client.get_checkpoints())
    except Exception:
        return None
    for model in [*db.recent_image_models(), source_model]:
        if model and model in checkpoints:
            return model
    return None


@router.get("/upscale_models")
async def upscale_models():
    if not await comfyui_client.is_available():
        raise HTTPException(status_code=503, detail=COMFYUI_OFF_MESSAGE)
    models = await comfyui_client.get_upscale_models()
    return {
        "models": models,
        "default": next((m for m in models if "anime" in m.lower()), models[0]) if models else None,
        "factors": list(FACTORS),
        "max_output_side": MAX_OUTPUT_SIDE,
    }


@router.post("/upscale", response_model=GenerateResponse)
async def upscale(
    scale: int = Form(2),
    model: Optional[str] = Form(None),
    source_generation_id: Optional[int] = Form(None),
    file: Optional[UploadFile] = None,
):
    if not await comfyui_client.is_available():
        raise HTTPException(status_code=503, detail=COMFYUI_OFF_MESSAGE)
    if scale not in FACTORS:
        raise HTTPException(status_code=400, detail=f"배율은 {', '.join(map(str, FACTORS))} 중 하나여야 합니다.")
    if (file is None) == (source_generation_id is None):
        raise HTTPException(status_code=400, detail="업로드 파일과 source_generation_id 중 하나만 보내야 합니다.")

    source_prompt = ""
    source_model = None
    parent_id = None
    if file is not None:
        content = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(content) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="이미지가 너무 큽니다 (최대 25MB).")
        filename = Path(file.filename or "upload.png").name
        source_prompt = "업로드한 이미지"
    else:
        row = db.get_generation(source_generation_id)
        if row is None or not row["image_path"] or row["media_type"] == "video":
            raise HTTPException(status_code=404, detail="업스케일할 이미지 기록을 찾을 수 없습니다.")
        path = output_files.find_result(row["image_path"])
        if path is None:
            raise HTTPException(status_code=404, detail="원본 이미지 파일을 찾을 수 없습니다.")
        content = path.read_bytes()
        filename = path.name
        source_prompt = row["prompt"] or ""
        source_model = row["model"]
        parent_id = source_generation_id

    try:
        with Image.open(io.BytesIO(content)) as img:
            width, height = img.size
    except Exception:
        raise HTTPException(status_code=400, detail="이미지 파일을 읽을 수 없습니다.") from None
    out_w, out_h = width * scale, height * scale
    if max(out_w, out_h) > MAX_OUTPUT_SIDE:
        hint = " 2배를 써 보세요." if scale > 2 and max(width, height) * 2 <= MAX_OUTPUT_SIDE else ""
        raise HTTPException(
            status_code=400,
            detail=f"{scale}배로 키우면 {out_w}×{out_h}px로 최대 {MAX_OUTPUT_SIDE}px를 넘습니다.{hint}",
        )

    model_name = pick_model(await comfyui_client.get_upscale_models(), model)
    try:
        upload = await comfyui_client.upload_image(f"upscale_{filename}", content)
    except ComfyUIUnavailableError as error:
        raise HTTPException(status_code=502, detail=f"ComfyUI에 이미지를 올리지 못했습니다: {error}") from None
    workflow = build_upscale_workflow(upload["name"], model_name, scale / native_scale(model_name),
                                      keep_checkpoint=await checkpoint_to_keep(source_model))

    log_generation_request(
        "/api/upscale",
        {"scale": scale, "model": model_name},
        source_generation_id=source_generation_id,
        uploaded_file=file.filename if file else None,
    )
    generation_id = db.create_generation(
        prompt=f"[업스케일 x{scale}] {source_prompt}".strip(),
        negative_prompt="",
        model=model_name,
        loras=[],
        seed=0,
        steps=0,
        cfg=0,
        width=out_w,
        height=out_h,
        sampler="upscale",
        parent_image_id=parent_id,
        status="queued",
    )
    await queue_service.enqueue(generation_id, workflow, progress_nodes=("3",))
    return GenerateResponse(generation_id=generation_id, prompt_id="", status="queued")
