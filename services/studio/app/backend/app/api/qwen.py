import io
import json
import re
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from PIL import Image

from app.api.admin import is_gpu_admin
from app.core.comfyui_client import comfyui_client
from app.core.config import OUTPUTS_DIR, UPLOADS_DIR
from app.models.schemas import GenerateResponse, LoRAConfig, QwenEditParams, QwenGenerateParams
from app.services import db, lifecycle, queue_service
from app.services.workflow_service import build_qwen_edit_workflow, build_qwen_txt2img_workflow
from app.services.request_logging import log_generation_request

router = APIRouter()

# First load of the 20B GGUF model (dequantizing ~13GB on a 12GB card) can take a while before any
# ComfyUI progress message arrives; this is "seconds without a message", not total job time.
WAIT_TIMEOUT_SECONDS = 900

# Lightning LoRAs are distilled to run without classifier-free guidance.
FAST_EDIT_CFG = 1.0
# TextEncodeQwenImageEditPlus takes three pictures: the one being edited plus two references.
MAX_EDIT_REFS = 2

# Community merges of Qwen-Image-Edit with Lightning and NSFW LoRAs baked in (Phr00t's "Qwen-Rapid-AIO"),
# recognised by file name. They are for operators only, like the abliterated encoder, and never picked as the
# regular text-to-image or edit model even though their names have "qwen" and no "edit".
MERGE_HINTS = ("rapid-aio", "nsfw")
# The merge author's settings: 4 steps, cfg 1, euler_ancestral/beta, and the model's own shift (ComfyUI's
# Qwen-Image default) instead of the 3.1 the regular workflow sets.
MERGE_STEPS = 4
MERGE_SAMPLER = "euler_ancestral"
MERGE_SCHEDULER = "beta"
MERGE_SHIFT = 1.15


def _pick(available: list[str], hint: str, label: str, folder: str) -> str:
    candidates = [n for n in available if hint in n.lower()]
    if not candidates:
        raise HTTPException(
            status_code=400,
            detail=f"{label}이(가) 없습니다. {folder} 폴더에 파일을 넣고 ComfyUI를 재시작하세요. (현재 목록: {available})",
        )
    return candidates[0]


def _fit_edit_size(source: tuple[int, int]) -> tuple[int, int]:
    """Keeps the source image's aspect ratio at ~1024x1024 pixels, snapped to multiples of 16."""
    w0, h0 = source
    ratio = w0 / h0
    h = (1024 * 1024 / ratio) ** 0.5
    w = h * ratio
    return max(512, min(1536, round(w / 16) * 16)), max(512, min(1536, round(h / 16) * 16))


def pick_text_encoder(encoders: list[str], uncensored: bool) -> Optional[str]:
    """The Qwen2.5-VL encoder for one request.

    An abliterated encoder ("ablit" in the file name) is for operators only (STUDIO_GPU_ADMINS). Edit derives
    its conditioning from this same VL model, so with it a photo of a real person is easier to turn into a
    sexual image, and on a club server that is the operator's liability. Everyone else gets a regular encoder,
    and none at all (an error) when only abliterated ones are installed.
    """
    regular = [n for n in encoders if "ablit" not in n.lower()]
    if uncensored:
        return next((n for n in encoders if "ablit" in n.lower()), regular[0] if regular else None)
    return regular[0] if regular else None


def is_edit_merge(name: str) -> bool:
    return any(hint in name.lower() for hint in MERGE_HINTS)


def qwen_unets(unets: list[str], kind: str) -> list[str]:
    """Qwen GGUF models of one kind: "t2i", "edit" (the official Edit model) or "merge" (operator-only merges)."""
    qwen = [n for n in unets if "qwen" in n.lower()]
    if kind == "merge":
        return [n for n in qwen if is_edit_merge(n)]
    return [n for n in qwen if not is_edit_merge(n) and ("edit" in n.lower()) == (kind == "edit")]


async def _pick_models(kind: str) -> tuple[str, str, str]:
    unets = qwen_unets(await comfyui_client.get_gguf_unets(), kind)
    label = {"t2i": "Qwen-Image 모델", "edit": "Qwen-Image-Edit 모델", "merge": "Qwen-Image-Edit 병합 모델"}[kind]
    unet = _pick(unets, "qwen", label, "models/diffusion_models")
    encoders = [n for n in await comfyui_client.get_text_encoders() if "qwen" in n.lower()]
    encoder = pick_text_encoder(encoders, uncensored=is_gpu_admin(lifecycle.CURRENT_ACTOR.get()))
    if encoder is None:
        raise HTTPException(
            status_code=400,
            detail="Qwen 텍스트 인코더가 없습니다. models/text_encoders 폴더에 qwen_2.5_vl_7b*.safetensors를 넣고 ComfyUI를 재시작하세요.",
        )
    vae = _pick(await comfyui_client.get_vaes(), "qwen", "VAE", "models/vae")
    return unet, encoder, vae


async def _qwen_loras() -> list[str]:
    return [n for n in await comfyui_client.get_loras() if "qwen" in n.lower()]


def fast_edit_lora(available: list[str]) -> Optional[tuple[str, int]]:
    """The installed Lightning LoRA for Qwen-Image-Edit and the step count it was distilled for.

    The step count comes from the file name (Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16 -> 4);
    a 4-step file is preferred over an 8-step one. None when no such LoRA is installed.
    """
    found = sorted(
        (n for n in available if "edit" in n.lower() and "lightning" in n.lower()),
        key=lambda n: ("4step" not in n.lower(), n),
    )
    if not found:
        return None
    match = re.search(r"(\d+)-?steps?", found[0].lower())
    steps = int(match.group(1)) if match else 4
    return found[0], max(1, min(16, steps))


def apply_fast_edit(
    loras: list[LoRAConfig], steps: int, cfg: float, available: list[str], fast: bool
) -> tuple[list[LoRAConfig], int, float]:
    """With `fast`, an edit runs on the Lightning LoRA: its step count, cfg 1, the LoRA at weight 1.

    On the V100 a 20-step, cfg 4 edit takes over 10 minutes; Lightning takes about 2. Without the
    LoRA installed, or with `fast` off, the request's own steps, cfg and LoRAs are used unchanged.
    """
    picked = fast_edit_lora(available) if fast else None
    if picked is None:
        return loras, steps, cfg
    name, fast_steps = picked
    if not any(l.name == name for l in loras):
        loras = [*loras, LoRAConfig(name=name, weight=1.0)]
    return loras, fast_steps, FAST_EDIT_CFG


def apply_merge(loras: list[LoRAConfig]) -> tuple[list[LoRAConfig], int, float]:
    """A merge already carries Lightning: drop any Lightning LoRA from the request and use its 4 steps at cfg 1."""
    return [l for l in loras if "lightning" not in l.name.lower()], MERGE_STEPS, FAST_EDIT_CFG


def parse_generation_ids(text: str) -> list[int]:
    """'12, 34' -> [12, 34]; anything that is not a list of positive whole numbers is a 400."""
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if not all(p.isdigit() and int(p) > 0 for p in parts):
        raise HTTPException(status_code=400, detail="ref_generation_ids는 쉼표로 구분한 생성 번호여야 합니다.")
    return [int(p) for p in parts]


def _generation_image(generation_id: int) -> tuple[str, bytes]:
    source = db.get_generation(generation_id)
    if source is None or not source["image_path"]:
        raise HTTPException(status_code=404, detail=f"생성 기록 {generation_id}을(를) 찾을 수 없습니다.")
    path = OUTPUTS_DIR / Path(source["image_path"]).name
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"생성 기록 {generation_id}의 이미지 파일을 찾을 수 없습니다.")
    return path.name, path.read_bytes()


async def _edit_refs(files: Optional[list[UploadFile]], generation_ids: str) -> list[tuple[str, bytes]]:
    """Picture 2 and 3 of an edit, from uploads first, then gallery generations; each must be a readable image."""
    refs = [(f.filename or "ref.png", await f.read()) for f in files or []]
    refs += [_generation_image(gid) for gid in parse_generation_ids(generation_ids)]
    if len(refs) > MAX_EDIT_REFS:
        raise HTTPException(status_code=400, detail=f"추가 그림은 {MAX_EDIT_REFS}장까지 넣을 수 있습니다 (편집할 그림 포함 3장).")
    for slot, (_, content) in enumerate(refs, start=2):
        try:
            with Image.open(io.BytesIO(content)) as im:
                im.verify()
        except Exception:
            raise HTTPException(status_code=400, detail=f"{slot}번 그림을 읽을 수 없습니다.")
    return refs


def _validate_loras(loras: list[LoRAConfig], available: list[str]) -> None:
    missing = [l.name for l in loras if l.name not in available]
    if missing:
        raise HTTPException(status_code=400, detail=f"Qwen-Image LoRA를 찾을 수 없습니다: {missing} (사용 가능: {available})")


@router.get("/qwen_models")
async def qwen_models():
    if not await comfyui_client.is_available():
        raise HTTPException(status_code=503, detail="ComfyUI가 꺼져 있습니다. 포털에서 ComfyUI를 켠 뒤 다시 시도하세요.")
    unets = await comfyui_client.get_gguf_unets()
    t2i_models = qwen_unets(unets, "t2i")
    edit_models = qwen_unets(unets, "edit")
    merges = qwen_unets(unets, "merge") if is_gpu_admin(lifecycle.CURRENT_ACTOR.get()) else []
    encoders = [n for n in await comfyui_client.get_text_encoders() if "qwen" in n.lower()]
    vaes = [n for n in await comfyui_client.get_vaes() if "qwen" in n.lower()]
    loras = await _qwen_loras()
    fast = fast_edit_lora(loras)
    return {
        "t2i_available": bool(t2i_models and encoders and vaes),
        "edit_available": bool(edit_models and encoders and vaes),
        # operators only; None for everyone else
        "edit_merge": merges[0] if merges and encoders and vaes else None,
        "loras": loras,
        "edit_fast_lora": fast[0] if fast else None,
        "edit_fast_steps": fast[1] if fast else None,
    }


@router.post("/qwen_generate", response_model=GenerateResponse)
async def qwen_generate(req: QwenGenerateParams):
    if not await comfyui_client.is_available():
        raise HTTPException(
            status_code=503,
            detail="ComfyUI가 꺼져 있습니다. 포털에서 ComfyUI를 켠 뒤 다시 시도하세요.",
        )

    _validate_loras(req.loras, await _qwen_loras())
    unet, encoder, vae = await _pick_models("t2i")
    log_generation_request(
        "/api/qwen_generate",
        req,
        model=unet,
        text_encoder=encoder,
        vae=vae,
    )
    workflow, seed = build_qwen_txt2img_workflow(req, unet, encoder, vae)

    generation_id = db.create_generation(
        prompt=req.prompt,
        negative_prompt=req.negative_prompt,
        model=unet,
        loras=[l.model_dump() for l in req.loras],
        seed=seed,
        steps=req.steps,
        cfg=req.cfg,
        width=req.width,
        height=req.height,
        sampler="euler",
        parent_image_id=req.parent_image_id,
        status="queued",
    )

    await queue_service.enqueue(generation_id, workflow, timeout=WAIT_TIMEOUT_SECONDS, free_before=True)

    return GenerateResponse(generation_id=generation_id, prompt_id="", status="queued")


@router.post("/qwen_edit", response_model=GenerateResponse)
async def qwen_edit(
    prompt: str = Form(...),
    seed: Optional[int] = Form(None),
    steps: int = Form(20),
    cfg: float = Form(4.0),
    loras: str = Form("[]"),
    parent_image_id: Optional[int] = Form(None),
    source_generation_id: Optional[int] = Form(None),
    fast: bool = Form(True),
    merge: bool = Form(False),
    ref_generation_ids: str = Form(""),
    file: Optional[UploadFile] = None,
    refs: Optional[list[UploadFile]] = File(None),
):
    """Edits Picture 1 (`file` or `source_generation_id`). Up to two more pictures (`refs` uploads, then
    `ref_generation_ids`) become Picture 2 and 3, e.g. "put the outfit from Picture 2 on the character in Picture 1".
    `merge` (operators only) edits with the installed NSFW merge instead of the official Edit model."""
    if merge and not is_gpu_admin(lifecycle.CURRENT_ACTOR.get()):
        raise HTTPException(status_code=403, detail="병합(NSFW) 편집 모델은 운영자만 쓸 수 있습니다.")
    if not await comfyui_client.is_available():
        raise HTTPException(
            status_code=503,
            detail="ComfyUI가 꺼져 있습니다. 포털에서 ComfyUI를 켠 뒤 다시 시도하세요.",
        )
    if file is None and source_generation_id is None:
        raise HTTPException(status_code=400, detail="파일 업로드 또는 source_generation_id 중 하나가 필요합니다.")
    ref_images = await _edit_refs(refs, ref_generation_ids)

    if file is not None:
        content = await file.read()
        filename = file.filename or "upload.png"
        UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        (UPLOADS_DIR / filename).write_bytes(content)
    else:
        source = db.get_generation(source_generation_id)
        if source is None or not source["image_path"]:
            raise HTTPException(status_code=404, detail="원본 생성 기록을 찾을 수 없습니다.")
        source_path = OUTPUTS_DIR / Path(source["image_path"]).name
        if not source_path.exists():
            raise HTTPException(status_code=404, detail="원본 이미지 파일을 찾을 수 없습니다.")
        content = source_path.read_bytes()
        filename = source_path.name
        if parent_image_id is None:
            parent_image_id = source_generation_id

    try:
        with Image.open(io.BytesIO(content)) as im:
            source_size = im.size
    except Exception:
        raise HTTPException(status_code=400, detail="이미지를 읽을 수 없습니다.")

    try:
        lora_list = [LoRAConfig(**l) for l in json.loads(loras)]
    except (json.JSONDecodeError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="loras 필드는 [{name, weight}] 형식의 JSON이어야 합니다.")

    available_loras = await _qwen_loras()
    if merge:
        lora_list, steps, cfg = apply_merge(lora_list)
    else:
        lora_list, steps, cfg = apply_fast_edit(lora_list, steps, cfg, available_loras, fast)
    params = QwenEditParams(prompt=prompt, seed=seed, steps=steps, cfg=cfg, loras=lora_list, parent_image_id=parent_image_id)
    _validate_loras(params.loras, available_loras)
    unet, encoder, vae = await _pick_models("merge" if merge else "edit")

    upload_result = await comfyui_client.upload_image(filename, content)
    # ComfyUI's upload overwrites by name, and pasted pictures are often all "image.png": give each reference its own
    ref_names = []
    for slot, (name, ref_content) in enumerate(ref_images, start=2):
        stored = f"qwen_ref{slot}_{uuid.uuid4().hex[:12]}{Path(name).suffix.lower() or '.png'}"
        ref_names.append((await comfyui_client.upload_image(stored, ref_content))["name"])
    width, height = _fit_edit_size(source_size)
    log_generation_request(
        "/api/qwen_edit",
        params,
        model=unet,
        text_encoder=encoder,
        vae=vae,
        source_generation_id=source_generation_id,
        uploaded_file=filename if file is not None else None,
        reference_pictures=len(ref_names),
        width=width,
        height=height,
    )

    workflow, seed_used = build_qwen_edit_workflow(
        params, unet, encoder, vae, upload_result["name"], width, height, ref_names=ref_names,
        **({"sampler": (MERGE_SAMPLER, MERGE_SCHEDULER), "shift": MERGE_SHIFT} if merge else {}),
    )

    generation_id = db.create_generation(
        prompt=params.prompt,
        negative_prompt="",
        model=unet,
        loras=[l.model_dump() for l in params.loras],
        seed=seed_used,
        steps=params.steps,
        cfg=params.cfg,
        width=width,
        height=height,
        sampler=MERGE_SAMPLER if merge else "euler",
        parent_image_id=params.parent_image_id,
        status="queued",
    )

    await queue_service.enqueue(generation_id, workflow, timeout=WAIT_TIMEOUT_SECONDS, free_before=True)

    return GenerateResponse(generation_id=generation_id, prompt_id="", status="queued")
