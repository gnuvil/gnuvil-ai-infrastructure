import io
import json
import re
import tempfile
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Form, HTTPException, Response, UploadFile
from PIL import Image
from pydantic import BaseModel

from app.api.admin import is_gpu_admin
from app.core.comfyui_client import comfyui_client
from app.core.config import OUTPUTS_DIR
from app.models.schemas import GenerateResponse, MAX_PROMPT_CHARS
from app.services import db, lifecycle, output_files, queue_service, video_extend
from app.services.generation_service import run_workflow_and_save
from app.services.request_logging import log_generation_request
from app.services.uploads import read_upload, save_upload
from app.services.workflow_service import (
    VIDEO_CONTROL_TYPES,
    apply_interpolation,
    build_interpolation_workflow,
    build_seedvr2_upscale_workflow,
    ANIMATE_STEPS,
    build_video_animate_workflow,
    SCAIL_STEPS,
    build_video_control_workflow,
    build_video_scail_workflow,
    build_video_hq_workflow,
    build_video_workflow,
)

router = APIRouter()

# Limits measured on an RTX 3060 12GB with Wan 2.2 TI2V 5B: 480x704 x 49 frames peaked at ~11.6GB,
# so the pixel area and frame count are capped to what has actually been run.
MAX_PIXELS = 480 * 704
MAX_FRAMES = 49
HQ_MAX_FRAMES = 81  # 14B path (5s at 16fps); the real limit is confirmed by measurement, see HQ_LIMITS_NOTE
HQ_FPS = 16.0
MAX_SEGMENTS = 3  # each extra segment costs a full ~9 min generation and adds drift risk
FAST_MAX_SEGMENTS = 5  # 5B segments are ~2-3 min each; the character drifts a little more with every one
SEGMENT_TIMEOUT_SECONDS = 1800
HQ_STAGE_NAMES = {"3": "샘플링 1/2 (고노이즈 모델)", "15": "샘플링 2/2 (저노이즈 모델)"}
MIN_FRAMES = 9
MIN_SIDE = 256
MAX_SIDE = 832
DEFAULT_NEGATIVE = (
    "blurry, low quality, static, distorted, deformed, extra fingers, worst quality, subtitles, watermark, "
    "cropped, cut off, out of frame, head out of frame, zoom in, close-up, body distortion, fast motion"
)
VIDEO_MODEL_HINT = "wan"
TEXT_ENCODER_HINT = "umt5"
FAST_GGUF_HINTS = ("wan", "5b")  # Wan 2.2 TI2V 5B GGUF (e.g. Wan2.2-TI2V-5B-Q8_0.gguf)
# Fine-tuned Wan variants (Fun Control/InP, VACE, camera, Animate) have "wan" and "5b"/"i2v" in their names too,
# but they need their own conditioning nodes: never use them as the plain fast or 14B model.
_WAN_VARIANT = re.compile(r"(^|[-_. /])(fun|vace|control|camera|animate|s2v|scail)([-_. ]|$)")
CONTROL_LABELS = {"pose": "포즈", "depth": "깊이", "canny": "윤곽선", "none": "그대로"}
CONTROL_MAX_BYTES = 200 * 1024 * 1024
# "고해상도" for the 14B motion models: 704x704 (or the same area in the image's shape). On the V100 a 3 s
# SCAIL-2 clip took ~510 s instead of ~300 s and came out clearly sharper (finer lines, cleaner hands).
MOTION_HD_PIXELS = 704 * 704
# 704x704 with 81 frames did not fit: ComfyUI moved the whole 10.5 GB SCAIL-2 model off the GPU for the
# activations and no sampling step finished in 10 minutes. So 고해상도 covers clips up to 49 frames (3 s).
MOTION_HD_MAX_FRAMES = 49


def motion_ref_path(generation_id: int) -> Path:
    """The trimmed reference clip a motion-reference video followed, kept for "🆚 원본과 나란히"."""
    return OUTPUTS_DIR / f"motionref_{generation_id}.mp4"

ANIMATE = "animate"  # control_type for Wan 2.2 Animate 14B (pose + face expression) instead of Fun 5B Control
SCAIL_REPLACE = "scail_replace"  # SCAIL-2 replacement mode: keep the clip's scene, swap its person for the character
SCAIL = "scail"  # control_type for SCAIL-2 (raw driving video, no skeleton; SAM 3 masks say who the performer is)
SCAIL_STAGE_NAMES = {
    "3": "샘플링", "14": "동작 조건 준비 중", "30": "참고 영상에서 인물 추적 중 (SAM 3)", "31": "캐릭터 이미지에서 인물 찾는 중",
}
ANIMATE_STAGE_NAMES = {
    "3": "샘플링", "14": "동작·표정 조건 준비 중", "22": "참고 영상에서 포즈 추출 중", "23": "참고 영상에서 얼굴 찾는 중",
}
CONTROL_STAGE_NAMES = {"3": "샘플링", "14": "동작 조건 준비 중 (참고 영상 인코딩)", "17": "참고 영상에서 동작 추출 중"}


def _is_gguf(name: str) -> bool:
    return name.lower().endswith(".gguf")


def is_wan_variant(name: str) -> bool:
    return bool(_WAN_VARIANT.search(name.lower()))


def pick_animate_models(gguf_unets: list[str], unets: list[str], loras: list[str], clip_visions: list[str]) -> dict:
    """Wan 2.2 Animate 14B (GGUF first), the lightx2v I2V distill LoRA that makes it a 6-step model, and CLIP
    vision H. Wan Animate 2 is another architecture with its own nodes, so "animate-2" names are skipped."""
    model = None
    for name in [n for n in gguf_unets if _is_gguf(n)] + list(unets):
        low = name.lower()
        if "wan" in low and "animate" in low and not re.search(r"animate[-_ ]?2", low):
            model = name
            break
    lora = next((n for n in loras if "lightx2v" in n.lower() and "i2v" in n.lower()), None)
    vision = next((n for n in clip_visions if "clip_vision_h" in n.lower()), None)
    return {"model": model, "lora": lora, "clip_vision": vision, "available": bool(model and lora and vision)}


def pick_scail_models(
    gguf_unets: list[str], unets: list[str], loras: list[str], clip_visions: list[str], checkpoints: list[str]
) -> dict:
    """SCAIL-2 (GGUF first), the lightx2v I2V distill LoRA, CLIP vision H and the SAM 3 checkpoint; its DPO
    quality LoRA is used when present. SCAIL v1 (no "2" in the name) wants rendered 3D poses, so it is skipped."""
    model = None
    for name in [n for n in gguf_unets if _is_gguf(n)] + list(unets):
        if re.search(r"scail[-_ ]?2", name.lower()):
            model = name
            break
    lora = next((n for n in loras if "lightx2v" in n.lower() and "i2v" in n.lower()), None)
    dpo = next((n for n in loras if "scail" in n.lower() and "dpo" in n.lower()), None)
    vision = next((n for n in clip_visions if "clip_vision_h" in n.lower()), None)
    sam = next((n for n in checkpoints if "sam3" in n.lower()), None)
    return {"model": model, "lora": lora, "dpo_lora": dpo, "clip_vision": vision, "sam": sam,
            "available": bool(model and lora and vision and sam)}


def pick_control_model(gguf_unets: list[str], unets: list[str]) -> Optional[str]:
    """Wan 2.2 Fun 5B Control (GGUF first), e.g. Wan2.2-Fun-5B-Control-Q8_0.gguf; not the Control-Camera one."""
    for name in [n for n in gguf_unets if _is_gguf(n)] + list(unets):
        low = name.lower()
        if all(w in low for w in ("wan", "fun", "5b", "control")) and "camera" not in low:
            return name
    return None


def wants_hq(quality: str, has_image: bool, hq_ready: bool) -> bool:
    """The 14B path only when asked for by name: on the AI VM (15 GB RAM) one clip took ~14 min and filled
    swap, so "auto" (the old default, still sent by API callers) now means the fast 5B path."""
    return has_image and hq_ready and quality == "high"


SEEDVR2_HINT = "seedvr2"
UPSCALE_MAX_SIDE = 1664  # 960x1408 (2x of 480x704) was run on the V100; larger outputs are refused
UPSCALE_COLOR_METHODS = ("lab", "wavelet", "adain", "none")


def pick_seedvr2(unets: list[str], vaes: list[str]) -> tuple[Optional[str], Optional[str]]:
    """SeedVR2 model (3B preferred: it fits the V100 next to its activations) and its VAE, or None."""
    models = [n for n in unets if SEEDVR2_HINT in n.lower()]
    models.sort(key=lambda n: (0 if "3b" in n.lower() else 1, n))
    vae = next((n for n in vaes if SEEDVR2_HINT in n.lower() or "ema_vae" in n.lower()), None)
    return (models[0] if models else None), vae


def parse_ffmpeg_fps(stderr: str) -> Optional[float]:
    """The frame rate from `ffmpeg -i` output (the Studio image has ffmpeg but no ffprobe)."""
    import re

    match = re.search(r"(\d+(?:\.\d+)?) fps", stderr)
    return float(match.group(1)) if match else None


async def _read_input_image(file: Optional[UploadFile], generation_id: Optional[int], role: str) -> tuple[bytes, str]:
    """Bytes and a file name of an uploaded image or of an image generation (not a video), checked by Pillow."""
    if file is not None:
        name, content = await read_upload(file, f"{role}.png")
    else:
        row = db.get_generation(generation_id)
        if row is None or not row["image_path"]:
            raise HTTPException(status_code=404, detail=f"{role} 이미지 생성 기록을 찾을 수 없습니다.")
        if row["media_type"] == "video":
            raise HTTPException(status_code=400, detail=f"영상은 {role} 이미지로 쓸 수 없습니다. 이미지를 선택하세요.")
        path = OUTPUTS_DIR / Path(row["image_path"]).name
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"{role} 이미지 파일을 찾을 수 없습니다.")
        content, name = path.read_bytes(), path.name
    try:
        with Image.open(io.BytesIO(content)) as im:
            im.verify()
    except Exception:
        raise HTTPException(status_code=400, detail=f"{role} 이미지를 읽을 수 없습니다.")
    return content, name


def max_segments(use_hq: bool) -> int:
    """How many clips may be chained, each starting from the previous clip's last frame."""
    return MAX_SEGMENTS if use_hq else FAST_MAX_SEGMENTS


def text_encoder_choices(gguf_encoders: list[str], encoders: list[str]) -> list[str]:
    """umt5 text-encoder candidates for both video paths, GGUF first (smaller in RAM when offloaded)."""
    return [n for n in gguf_encoders if _is_gguf(n) and TEXT_ENCODER_HINT in n.lower()] + list(encoders)


def fast_model_choices(
    gguf_unets: list[str], unets: list[str], gguf_encoders: list[str], encoders: list[str]
) -> tuple[list[str], list[str]]:
    """Fast-mode (5B) model and text-encoder candidates, GGUF first.

    On the AI VM (V100 16 GB, 15 GB RAM) the fp16 5B model plus the fp8 encoder pushed ComfyUI into swap
    while loading; a Q8 model and a Q5 encoder fit on the GPU together, so they are preferred when present.
    """
    gguf_models = [
        n for n in gguf_unets if _is_gguf(n) and all(h in n.lower() for h in FAST_GGUF_HINTS) and not is_wan_variant(n)
    ]
    return gguf_models + [n for n in unets if not is_wan_variant(n)], text_encoder_choices(gguf_encoders, encoders)


def pick_fast_models(
    gguf_unets: list[str],
    unets: list[str],
    gguf_encoders: list[str],
    encoders: list[str],
    wanted_model: Optional[str] = None,
    wanted_encoder: Optional[str] = None,
) -> tuple[str, str]:
    models, text = fast_model_choices(gguf_unets, unets, gguf_encoders, encoders)
    return (
        _pick(models, VIDEO_MODEL_HINT, wanted_model, "영상 모델", "models/diffusion_models"),
        _pick(text, TEXT_ENCODER_HINT, wanted_encoder, "텍스트 인코더", "models/text_encoders"),
    )


def _snap(value: int, step: int) -> int:
    return max(step, round(value / step) * step)


def normalize_length(frames: int, max_frames: int = MAX_FRAMES) -> int:
    """Wan needs 4n+1 frames."""
    frames = max(MIN_FRAMES, min(max_frames, frames))
    return ((frames - 1) // 4) * 4 + 1


def _hq_models(unets: list[str], loras: list[str]) -> dict:
    """14B GGUF experts + Lightning LoRAs, found by name so nothing is hard-coded."""
    def first(names, *words):
        for n in names:
            low = n.lower().replace("-", "").replace("_", "")
            if all(w in low for w in words):
                return n
        return None

    plain = [n for n in unets if not is_wan_variant(n)]
    high = first(plain, "i2v", "high")
    low = first(plain, "i2v", "low")
    high_lora = first(loras, "lightning", "high")
    low_lora = first(loras, "lightning", "low")
    return {
        "high": high,
        "low": low,
        "high_lora": high_lora,
        "low_lora": low_lora,
        "available": bool(high and low and high_lora and low_lora),
    }


def fit_size(
    width: Optional[int], height: Optional[int], source: Optional[tuple[int, int]], max_pixels: int = MAX_PIXELS
) -> tuple[int, int]:
    """Multiples of 32 within the measured pixel budget; follows the source image's aspect when no size is given."""
    max_side = max(MAX_SIDE, int(max_pixels ** 0.5) // 32 * 32)
    if source and not (width and height):
        ratio = source[0] / source[1]
        h = (max_pixels / ratio) ** 0.5
        w = h * ratio
    else:
        w, h = width or 704, height or 480
    w, h = _snap(int(w), 32), _snap(int(h), 32)
    w, h = max(MIN_SIDE, min(max_side, w)), max(MIN_SIDE, min(max_side, h))
    while w * h > max_pixels:
        # round down: rounding to the nearest 32 gave 16:9 and 9:16 sources (448x768) back unchanged forever,
        # which froze the whole Studio process (this loop runs on the event loop)
        scale = (max_pixels / (w * h)) ** 0.5
        nw, nh = max(MIN_SIDE, int(w * scale) // 32 * 32), max(MIN_SIDE, int(h * scale) // 32 * 32)
        if (nw, nh) == (w, h):
            break
        w, h = nw, nh
    return w, h


# Operator-only knobs for the motion-reference modes, to try settings without a new Studio image.
# name: (type, min, max) or a tuple of allowed strings
TUNING_LIMITS = {
    "steps": (int, 1, 40),
    "cfg": (float, 1.0, 10.0),
    "shift": (float, 0.5, 15.0),
    "lora": (float, 0.0, 1.5),
    "dpo": (float, 0.0, 1.5),
    "pose_strength": (float, 0.0, 3.0),
    "pose_end": (float, 0.0, 1.0),
    "face_scale": (float, 1.0, 3.0),
    "pose_res": (int, 256, 1024),
    "max_pixels": (int, 65536, 720896),
    "sampler": ("euler", "euler_ancestral", "uni_pc", "dpmpp_2m", "lcm", "res_multistep"),
    "scheduler": ("simple", "beta", "normal", "sgm_uniform", "karras"),
    "auto_character": (bool,),
    # SCAIL-2 reference mask: "sam" (as tracked), "grow" (dilated 24 px so holes close), "full" (whole picture)
    "ref_mask": ("sam", "grow", "full"),
}

# Tags that say nothing about how the character looks (quality, rating, count, framing words).
_NON_APPEARANCE_TAGS = {
    "masterpiece", "best quality", "newest", "absurdres", "highres", "safe", "1girl", "1boy", "solo", "adult",
    "very aesthetic", "aesthetic", "high quality", "amazing quality", "cowboy shot", "upper body", "full body",
    "standing", "looking at viewer", "simple background", "white background",
}


def character_tags(source_prompt: str, limit: int = 16) -> str:
    """The appearance part of an image prompt (hair, eyes, outfit, ...) for a video prompt."""
    seen, out = set(), []
    for raw in source_prompt.replace("\n", ",").split(","):
        tag = raw.strip().strip("()").split(":")[0].strip()
        low = tag.lower()
        if not tag or low in _NON_APPEARANCE_TAGS or low in seen or len(tag) > 40:
            continue
        seen.add(low)
        out.append(tag)
        if len(out) >= limit:
            break
    return ", ".join(out)


def parse_tuning(text: Optional[str]) -> dict:
    if not text or not text.strip():
        return {}
    try:
        raw = json.loads(text)
    except ValueError:
        raise HTTPException(status_code=400, detail="tuning은 JSON 객체여야 합니다.")
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="tuning은 JSON 객체여야 합니다.")
    out = {}
    for key, value in raw.items():
        rule = TUNING_LIMITS.get(key)
        if rule is None:
            raise HTTPException(status_code=400, detail=f"알 수 없는 tuning 항목: {key} (가능: {', '.join(TUNING_LIMITS)})")
        if rule == (bool,):
            if not isinstance(value, bool):
                raise HTTPException(status_code=400, detail=f"tuning {key}는 true 또는 false여야 합니다.")
            out[key] = value
            continue
        if isinstance(rule[0], str):
            if value not in rule:
                raise HTTPException(status_code=400, detail=f"tuning {key}는 {', '.join(rule)} 중 하나여야 합니다.")
            out[key] = value
            continue
        kind, low, high = rule
        try:
            number = kind(value)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"tuning {key}는 숫자여야 합니다.")
        if not low <= number <= high:
            raise HTTPException(status_code=400, detail=f"tuning {key}는 {low}~{high} 사이여야 합니다.")
        out[key] = number
    return out


def apply_scail_ref_mask(workflow: dict, mode: str) -> dict:
    """How the character picture is masked for SCAIL-2. In replacement mode the picture is cut out with this
    mask and put on black, so holes in SAM 3's mask (white clothes on a white background) became black blotches
    on the face and clothes. "grow" closes holes up to ~48 px; "full" treats the whole picture as the character."""
    if mode == "grow":
        workflow["33"] = {"class_type": "SAM3_TrackToMask", "inputs": {"track_data": ["31", 0], "object_indices": ""}}
        workflow["34"] = {"class_type": "GrowMask", "inputs": {"mask": ["33", 0], "expand": 24, "tapered_corners": True}}
        workflow["32"]["inputs"]["ref_track_data"] = ["34", 0]
    elif mode == "full":
        workflow["35"] = {"class_type": "SolidMask", "inputs": {"value": 1.0, "width": 512, "height": 512}}
        workflow["32"]["inputs"]["ref_track_data"] = ["35", 0]
        workflow.pop("31", None)
    return workflow


def apply_tuning(workflow: dict, tuning: dict) -> dict:
    """Patches the motion-reference graphs (Fun 5B control, Animate, SCAIL-2) by their fixed node ids."""
    def put(node: str, field: str, value) -> None:
        if node in workflow and field in workflow[node]["inputs"]:
            workflow[node]["inputs"][field] = value

    for key, field in (("steps", "steps"), ("cfg", "cfg"), ("sampler", "sampler_name"), ("scheduler", "scheduler")):
        if key in tuning:
            put("3", field, tuning[key])
    if "shift" in tuning:
        put("10", "shift", tuning["shift"])
    if "lora" in tuning:
        put("17", "strength_model", tuning["lora"])
    if "dpo" in tuning:
        put("27", "strength_model", tuning["dpo"])
    if "pose_strength" in tuning:
        put("14", "pose_strength", tuning["pose_strength"])
    if "pose_end" in tuning:
        put("14", "pose_end", tuning["pose_end"])
    if "face_scale" in tuning:
        put("24", "scale", tuning["face_scale"])
    if "ref_mask" in tuning and workflow.get("32", {}).get("class_type") == "SCAIL2ColoredMask":
        apply_scail_ref_mask(workflow, tuning["ref_mask"])
    if "pose_res" in tuning:
        for node in ("17", "22", "23"):
            if workflow.get(node, {}).get("class_type") in ("DWPreprocessor", "DepthAnythingV2Preprocessor"):
                put(node, "resolution", tuning["pose_res"])
    return workflow


def _pick(available: list[str], hint: str, wanted: Optional[str], label: str, folder: str) -> str:
    if wanted:
        if wanted not in available:
            raise HTTPException(status_code=400, detail=f"{label} '{wanted}'을(를) 찾을 수 없습니다. 사용 가능한 목록: {available}")
        return wanted
    for name in available:
        if hint in name.lower():
            return name
    raise HTTPException(
        status_code=400,
        detail=f"{label}이(가) 없습니다. {folder} 폴더에 파일을 넣고 ComfyUI를 재시작하세요. (현재 목록: {available})",
    )


def _pick_interpolation_model(available: list[str]) -> str:
    if not available:
        raise HTTPException(
            status_code=400,
            detail="프레임 보간 모델이 없습니다. models/frame_interpolation에 rife 또는 film 파일을 넣고 ComfyUI를 재시작하세요.",
        )
    for name in available:  # RIFE is about twice as fast as FILM at the same visible quality
        if "rife" in name.lower():
            return name
    return available[0]


@router.get("/video_models")
async def video_models():
    if not await comfyui_client.is_available():
        raise HTTPException(status_code=503, detail="ComfyUI가 꺼져 있습니다. 포털에서 ComfyUI를 켠 뒤 다시 시도하세요.")
    gguf_unets = await comfyui_client.get_gguf_unets()
    encoders = [n for n in await comfyui_client.get_text_encoders() if TEXT_ENCODER_HINT in n.lower()]
    models, text = fast_model_choices(
        gguf_unets,
        [n for n in await comfyui_client.get_unets() if VIDEO_MODEL_HINT in n.lower()],
        await comfyui_client.get_gguf_text_encoders(),
        encoders,
    )
    vaes = [n for n in await comfyui_client.get_vaes() if n.lower().startswith("wan")]
    hq = _hq_models(gguf_unets, await comfyui_client.get_loras())
    control = pick_control_model(gguf_unets, await comfyui_client.get_unets())
    animate = pick_animate_models(
        gguf_unets, await comfyui_client.get_unets(), await comfyui_client.get_loras(), await comfyui_client.get_clip_visions()
    )
    scail = pick_scail_models(
        gguf_unets, await comfyui_client.get_unets(), await comfyui_client.get_loras(),
        await comfyui_client.get_clip_visions(), await comfyui_client.get_checkpoints(),
    )
    return {
        "models": models,
        "text_encoders": text,
        "vaes": vaes,
        "available": bool(models and text and any("2.2" in v for v in vaes)),
        "hq_available": bool(hq["available"] and text and any("2.1" in v for v in vaes)),
        "interpolation_available": bool(await comfyui_client.get_interpolation_models()),
        "upscale_available": all(pick_seedvr2(await comfyui_client.get_unets(), await comfyui_client.get_vaes())),
        # motion from a reference video (Wan 2.2 Fun 5B Control): pose skeletons, depth maps or edges
        "control_available": bool(control and text and any("2.2" in v for v in vaes)),
        "control_model": control,
        "control_types": list(VIDEO_CONTROL_TYPES),
        # Wan 2.2 Animate 14B: the start image's character performs the reference clip, expression included
        "animate_available": bool(animate["available"] and text and any("2.1" in v for v in vaes)),
        "animate_model": animate["model"],
        # SCAIL-2: follows the clip's frames directly, so it also works where no skeleton can be found
        "scail_available": bool(scail["available"] and text and any("2.1" in v for v in vaes)),
        "scail_model": scail["model"],
        "limits": {
            "max_pixels": MAX_PIXELS,
            "max_frames": MAX_FRAMES,
            "hq_max_frames": HQ_MAX_FRAMES,
            "min_frames": MIN_FRAMES,
        },
    }


async def create_video_job(
    prompt: str,
    negative_prompt: str = DEFAULT_NEGATIVE,
    seed: Optional[int] = None,
    steps: int = 20,
    cfg: float = 5.0,
    width: Optional[int] = None,
    height: Optional[int] = None,
    length: int = 49,
    fps: Optional[float] = None,
    quality: str = "auto",
    segments: int = 1,
    interpolate: int = 1,
    video_model: Optional[str] = None,
    text_encoder: Optional[str] = None,
    video_vae: Optional[str] = None,
    parent_image_id: Optional[int] = None,
    source_generation_id: Optional[int] = None,
    file: Optional[UploadFile] = None,
    end_file: Optional[UploadFile] = None,
    end_generation_id: Optional[int] = None,
    control_file: Optional[UploadFile] = None,
    control_type: str = "pose",
    control_start: float = 0.0,
    tuning: Optional[str] = None,
    hd: bool = False,
) -> GenerateResponse:
    """Image-to-video when a file or source_generation_id is given, text-to-video otherwise.

    An end image (end_file or end_generation_id) pins the last frame too: first-last-frame on the 14B models.
    A reference video (control_file) makes the clip follow its motion with Wan 2.2 Fun 5B Control; the start
    image, if any, then is the character/scene reference.
    """
    if not await comfyui_client.is_available():
        raise HTTPException(
            status_code=503,
            detail="ComfyUI가 꺼져 있습니다. 포털에서 ComfyUI를 켠 뒤 다시 시도하세요.",
        )
    if not prompt.strip():
        raise HTTPException(status_code=400, detail="프롬프트가 비어 있습니다.")
    if not 1 <= steps <= 50:
        raise HTTPException(status_code=400, detail="steps는 1~50 사이여야 합니다.")
    if fps is not None and not 8 <= fps <= 30:
        raise HTTPException(status_code=400, detail="fps는 8~30 사이여야 합니다.")
    if quality not in ("auto", "fast", "high"):
        raise HTTPException(status_code=400, detail="quality는 auto, fast, high 중 하나여야 합니다.")

    has_image = file is not None or source_generation_id is not None
    hq = _hq_models(await comfyui_client.get_gguf_unets(), await comfyui_client.get_loras())
    if quality == "high" and not has_image:
        raise HTTPException(status_code=400, detail="고화질 모드는 시작 이미지가 필요합니다. 텍스트→영상은 빠른 모드만 지원합니다.")
    if quality == "high" and not hq["available"]:
        raise HTTPException(
            status_code=400,
            detail="고화질 모델(Wan 2.2 I2V 14B GGUF 고노이즈/저노이즈 + Lightning LoRA)이 없습니다. "
            "models/diffusion_models와 models/loras에 파일을 넣고 ComfyUI를 재시작하세요.",
        )
    has_end = end_file is not None or end_generation_id is not None
    if has_end and not has_image:
        raise HTTPException(status_code=400, detail="끝 이미지를 쓰려면 시작 이미지도 필요합니다.")
    if has_end and not hq["available"]:
        raise HTTPException(status_code=400, detail="끝 프레임 지정은 고화질(14B) 모델이 있어야 합니다.")
    if has_end and segments != 1:
        raise HTTPException(status_code=400, detail="끝 이미지를 지정하면 구간은 1개만 만들 수 있습니다.")
    tune = parse_tuning(tuning)
    if tune and not is_gpu_admin(lifecycle.CURRENT_ACTOR.get()):
        raise HTTPException(status_code=403, detail="tuning은 운영자만 쓸 수 있습니다.")
    if tune and control_file is None:
        raise HTTPException(status_code=400, detail="tuning은 동작 참고 영상 모드에서만 씁니다.")
    control_model = None
    animate = None
    scail = None
    if control_file is not None:
        if control_type not in (*VIDEO_CONTROL_TYPES, ANIMATE, SCAIL, SCAIL_REPLACE):
            raise HTTPException(
                status_code=400,
                detail=f"동작 추출 방식은 {', '.join((*VIDEO_CONTROL_TYPES, ANIMATE, SCAIL, SCAIL_REPLACE))} 중 하나여야 합니다.",
            )
        if not 0 <= control_start <= 3600:
            raise HTTPException(status_code=400, detail="참고 영상 시작 시각은 0~3600초 사이여야 합니다.")
        if quality == "high" or has_end or segments != 1:
            raise HTTPException(
                status_code=400,
                detail="동작 참고 영상은 빠른(5B) 모드의 1구간 영상에만 쓸 수 있고, 끝 이미지와 함께 쓸 수 없습니다.",
            )
        if control_type == ANIMATE:
            if not has_image:
                raise HTTPException(status_code=400, detail="동작 애니메이트는 움직일 캐릭터 이미지(시작 이미지)가 필요합니다.")
            animate = pick_animate_models(
                await comfyui_client.get_gguf_unets(), await comfyui_client.get_unets(),
                await comfyui_client.get_loras(), await comfyui_client.get_clip_visions(),
            )
            if not animate["available"]:
                raise HTTPException(
                    status_code=400,
                    detail="동작 애니메이트 모델(Wan2.2-Animate-14B, lightx2v I2V LoRA, clip_vision_h)이 없습니다. "
                    "services/studio/fetch-wan-video.sh --animate로 받으세요.",
                )
            control_model = animate["model"]
        elif control_type in (SCAIL, SCAIL_REPLACE):
            if not has_image:
                raise HTTPException(status_code=400, detail="동작 SCAIL-2는 움직일 캐릭터 이미지(시작 이미지)가 필요합니다.")
            scail = pick_scail_models(
                await comfyui_client.get_gguf_unets(), await comfyui_client.get_unets(), await comfyui_client.get_loras(),
                await comfyui_client.get_clip_visions(), await comfyui_client.get_checkpoints(),
            )
            if not scail["available"]:
                raise HTTPException(
                    status_code=400,
                    detail="동작 SCAIL-2 모델(SCAIL-2, lightx2v I2V LoRA, clip_vision_h, sam3.1)이 없습니다. "
                    "services/studio/fetch-wan-video.sh --scail로 받으세요.",
                )
            control_model = scail["model"]
        else:
            control_model = pick_control_model(await comfyui_client.get_gguf_unets(), await comfyui_client.get_unets())
        if control_model is None:
            raise HTTPException(
                status_code=400,
                detail="동작 제어 모델(Wan2.2-Fun-5B-Control)이 없습니다. services/studio/fetch-wan-video.sh --control로 받으세요.",
            )
        try:
            video_extend.require_ffmpeg()
        except video_extend.FfmpegMissingError as e:
            raise HTTPException(status_code=400, detail=str(e))
    use_hq = wants_hq(quality, has_image, hq["available"]) or has_end  # first-last-frame exists only for 14B
    if interpolate not in (1, 2, 3, 4):
        raise HTTPException(status_code=400, detail="보간 배수는 1(끄기), 2, 3, 4 중 하나여야 합니다.")
    interp_model = None
    if interpolate > 1:
        interp_model = _pick_interpolation_model(await comfyui_client.get_interpolation_models())
    limit = max_segments(use_hq)
    if not 1 <= segments <= limit:
        raise HTTPException(status_code=400, detail=f"구간 수는 1~{limit} 사이여야 합니다.")
    if segments > 1:
        try:
            video_extend.require_ffmpeg()
        except video_extend.FfmpegMissingError as e:
            raise HTTPException(status_code=400, detail=str(e))

    if use_hq:
        encoder = _pick(
            text_encoder_choices(await comfyui_client.get_gguf_text_encoders(), await comfyui_client.get_text_encoders()),
            TEXT_ENCODER_HINT, text_encoder, "텍스트 인코더", "models/text_encoders",
        )
        unet = hq["high"]
    elif control_model is not None:
        unet = control_model
        encoder = _pick(
            text_encoder_choices(await comfyui_client.get_gguf_text_encoders(), await comfyui_client.get_text_encoders()),
            TEXT_ENCODER_HINT, text_encoder, "텍스트 인코더", "models/text_encoders",
        )
    else:
        unet, encoder = pick_fast_models(
            await comfyui_client.get_gguf_unets(),
            await comfyui_client.get_unets(),
            await comfyui_client.get_gguf_text_encoders(),
            await comfyui_client.get_text_encoders(),
            video_model,
            text_encoder,
        )
    vae_names = [n for n in await comfyui_client.get_vaes() if n.lower().startswith("wan")]
    big = bool(animate or scail)  # 14B motion models: Wan 2.1 VAE, 16 fps, up to 81 frames, distill LoRA steps
    vae = _pick(vae_names, "2.1" if use_hq or big else "2.2", video_vae, "영상 VAE", "models/vae")

    content: Optional[bytes] = None
    filename = "video_source.png"
    if file is not None:
        filename, content = await read_upload(file, filename)
        save_upload(filename, content)
    elif source_generation_id is not None:
        source = db.get_generation(source_generation_id)
        if source is None or not source["image_path"]:
            raise HTTPException(status_code=404, detail="원본 생성 기록을 찾을 수 없습니다.")
        if source["media_type"] == "video":
            raise HTTPException(status_code=400, detail="영상은 시작 이미지로 쓸 수 없습니다. 이미지를 선택하세요.")
        source_path = OUTPUTS_DIR / Path(source["image_path"]).name
        if not source_path.exists():
            raise HTTPException(status_code=404, detail="원본 이미지 파일을 찾을 수 없습니다.")
        content = source_path.read_bytes()
        filename = source_path.name
        if parent_image_id is None:
            parent_image_id = source_generation_id
        if tune.get("auto_character") and source["prompt"]:
            appearance = character_tags(source["prompt"])
            if appearance:
                prompt = f"{prompt.rstrip(' .')}. Character appearance: {appearance}."

    source_size = None
    image_name = None
    if content is not None:
        try:
            with Image.open(io.BytesIO(content)) as im:
                source_size = im.size
        except Exception:
            raise HTTPException(status_code=400, detail="시작 이미지를 읽을 수 없습니다.")
        upload_result = await comfyui_client.upload_image(filename, content)
        image_name = upload_result["name"]

    end_image_name = None
    if has_end:
        end_content, end_filename = await _read_input_image(end_file, end_generation_id, "끝")
        end_image_name = (await comfyui_client.upload_image(f"end_{end_filename}", end_content))["name"]

    control_name = None
    control_bytes: Optional[bytes] = None
    with tempfile.TemporaryDirectory() as tmp:
        control_src = None
        if control_file is not None:
            data = await control_file.read(CONTROL_MAX_BYTES + 1)
            if len(data) > CONTROL_MAX_BYTES:
                raise HTTPException(status_code=400, detail="참고 영상이 너무 큽니다 (200 MB까지).")
            control_src = Path(tmp) / ("reference" + (Path(control_file.filename or "").suffix.lower()[:8] or ".mp4"))
            control_src.write_bytes(data)
            del data
            info = await video_extend.read_video_info(control_src)
            if info is None:
                raise HTTPException(status_code=400, detail="참고 영상을 읽을 수 없습니다. mp4, mov, webm 같은 영상 파일을 올려 주세요.")
            gif = info.get("codec") == "gif"
            if info["duration"] is not None and control_start >= info["duration"]:
                raise HTTPException(
                    status_code=400, detail=f"시작 시각({control_start:g}초)이 참고 영상 길이({info['duration']:.1f}초)보다 깁니다."
                )
            if source_size is None or control_type == SCAIL_REPLACE:
                # no character image, or the clip's own scene is kept: use the reference video's shape
                source_size = (info["width"], info["height"])

        hd_fits = normalize_length(length, HQ_MAX_FRAMES) <= MOTION_HD_MAX_FRAMES
        pixel_budget = MOTION_HD_PIXELS if hd and big and hd_fits else MAX_PIXELS
        w, h = fit_size(width, height, source_size, tune.get("max_pixels", pixel_budget))
        frames = normalize_length(length, HQ_MAX_FRAMES if use_hq or big else MAX_FRAMES)

        if control_src is not None:
            fps = fps or (HQ_FPS if big else 24.0)
            trimmed = Path(tmp) / "control.mp4"
            try:
                got = await video_extend.prepare_control_video(
                    control_src, trimmed, start=control_start, fps=fps, width=w, height=h,
                    max_frames=frames, gif=gif,
                )
            except RuntimeError:
                raise HTTPException(status_code=400, detail="참고 영상을 변환하지 못했습니다. 다른 영상 파일로 해 보세요.")
            if got < MIN_FRAMES:
                raise HTTPException(
                    status_code=400,
                    detail=f"시작 시각 뒤로 참고 영상이 너무 짧습니다 (최소 {MIN_FRAMES}프레임, {fps:g}fps 기준 {MIN_FRAMES / fps:.1f}초).",
                )
            frames = normalize_length(got, frames)  # a shorter clip makes a shorter video
            stem = Path(control_file.filename or "reference").stem[:40] or "reference"
            control_bytes = trimmed.read_bytes()
            control_name = (await comfyui_client.upload_image(f"control_{stem}.mp4", control_bytes))["name"]

    if control_name is not None and animate:
        steps, cfg = ANIMATE_STEPS, 1.0  # fixed by the distill LoRA
        workflow, seed_used = build_video_animate_workflow(
            prompt=prompt,
            negative_prompt=negative_prompt,
            unet=unet,
            lora=animate["lora"],
            clip_vision=animate["clip_vision"],
            text_encoder=encoder,
            vae=vae,
            width=w,
            height=h,
            length=frames,
            seed=seed,
            fps=fps,
            control_video_name=control_name,
            image_name=image_name,
        )
    elif control_name is not None and scail:
        steps, cfg = SCAIL_STEPS, 1.0  # fixed by the distill LoRA
        workflow, seed_used = build_video_scail_workflow(
            prompt=prompt,
            negative_prompt=negative_prompt,
            unet=unet,
            lora=scail["lora"],
            dpo_lora=scail["dpo_lora"],
            clip_vision=scail["clip_vision"],
            sam_checkpoint=scail["sam"],
            text_encoder=encoder,
            vae=vae,
            width=w,
            height=h,
            length=frames,
            seed=seed,
            fps=fps,
            control_video_name=control_name,
            image_name=image_name,
            replace=control_type == SCAIL_REPLACE,
        )
        if control_type == SCAIL_REPLACE and "ref_mask" not in tune:
            # A/B on 2026-12-18 (white-background picture, white blouse): the SAM mask left black blotches
            # (#2411), a grown mask a white sticker outline (#2414), the whole picture came out clean (#2415).
            apply_scail_ref_mask(workflow, "full")
    elif control_name is not None:
        workflow, seed_used = build_video_control_workflow(
            prompt=prompt,
            negative_prompt=negative_prompt,
            unet=unet,
            text_encoder=encoder,
            vae=vae,
            width=w,
            height=h,
            length=frames,
            steps=steps,
            cfg=cfg,
            seed=seed,
            fps=fps,
            control_video_name=control_name,
            control_type=control_type,
            image_name=image_name,
        )
    elif use_hq:
        fps = fps or HQ_FPS
        steps, cfg = 4, 1.0  # fixed by the 4-step Lightning LoRAs
        workflow, seed_used = build_video_hq_workflow(
            prompt=prompt,
            negative_prompt=negative_prompt,
            high_model=hq["high"],
            low_model=hq["low"],
            high_lora=hq["high_lora"],
            low_lora=hq["low_lora"],
            text_encoder=encoder,
            vae=vae,
            width=w,
            height=h,
            length=frames,
            seed=seed,
            fps=fps,
            image_name=image_name,
            end_image_name=end_image_name,
        )
    else:
        fps = fps or 24.0
        workflow, seed_used = build_video_workflow(
            prompt=prompt,
            negative_prompt=negative_prompt,
            unet=unet,
            text_encoder=encoder,
            vae=vae,
            width=w,
            height=h,
            length=frames,
            steps=steps,
            cfg=cfg,
            seed=seed,
            fps=fps,
            image_name=image_name,
        )

    if tune:
        workflow = apply_tuning(workflow, tune)
        steps = workflow.get("3", {}).get("inputs", {}).get("steps", steps)
        cfg = workflow.get("3", {}).get("inputs", {}).get("cfg", cfg)
    workflow = apply_interpolation(workflow, interpolate, interp_model)
    if interpolate > 1:
        frames = (frames - 1) * interpolate + 1
        fps = fps * interpolate
    post_process = None
    total_frames = frames
    if segments > 1:
        total_frames = frames * segments - (segments - 1)

        seg_length = normalize_length(length, HQ_MAX_FRAMES if use_hq else MAX_FRAMES)  # before interpolation
        seg_fps = fps / interpolate if interpolate > 1 else fps

        async def post_process(first_clip: Path, _seg=segments, _seed=seed_used):
            clips = [first_clip]
            # colour anchor for every later segment: the start image, or the first frame of text-to-video
            reference = content if content is not None else await video_extend.extract_first_frame(first_clip)
            for i in range(1, _seg):
                await queue_service.publish_stage(
                    generation_id, f"구간 {i + 1}/{_seg} 준비 중 (이전 구간 마지막 프레임 추출)", segment=[i + 1, _seg]
                )
                last = video_extend.match_colors(await video_extend.extract_last_frame(clips[-1]), reference)
                up = await comfyui_client.upload_image(f"seg{i}_{first_clip.stem}.png", last)
                if use_hq:
                    seg_workflow, _ = build_video_hq_workflow(
                        prompt=prompt,
                        negative_prompt=negative_prompt,
                        high_model=hq["high"],
                        low_model=hq["low"],
                        high_lora=hq["high_lora"],
                        low_lora=hq["low_lora"],
                        text_encoder=encoder,
                        vae=vae,
                        width=w,
                        height=h,
                        length=seg_length,
                        seed=(_seed + i) % (2**32),
                        fps=seg_fps,
                        image_name=up["name"],
                    )
                else:  # 5B image-to-video from the previous clip's last frame
                    seg_workflow, _ = build_video_workflow(
                        prompt=prompt,
                        negative_prompt=negative_prompt,
                        unet=unet,
                        text_encoder=encoder,
                        vae=vae,
                        width=w,
                        height=h,
                        length=seg_length,
                        steps=steps,
                        cfg=cfg,
                        seed=(_seed + i) % (2**32),
                        fps=seg_fps,
                        image_name=up["name"],
                    )
                seg_workflow = apply_interpolation(seg_workflow, interpolate, interp_model)
                seg_job = queue_service.GenerationJob(
                    generation_id,
                    seg_workflow,
                    timeout=queue_service.VIDEO_WAIT_TIMEOUT_SECONDS,
                    dimensions=(w, h),
                    progress_nodes=("15", "3") if use_hq else ("3",),
                    stage_names=HQ_STAGE_NAMES if use_hq else {"3": "샘플링"},
                    segment=(i + 1, _seg),
                )
                seg_path, _, _ = await queue_service.run_job(seg_job)
                clips.append(seg_path)
            await queue_service.publish_stage(generation_id, "구간을 하나로 합치는 중")
            return await video_extend.join_segments(clips, first_clip.stem)

    generation_id = db.create_generation(
        prompt=prompt,
        negative_prompt=negative_prompt,
        model=unet,
        loras=[],
        seed=seed_used,
        steps=steps,
        cfg=cfg,
        width=w,
        height=h,
        sampler=tune.get("sampler") or ("euler" if use_hq or big else "uni_pc"),
        parent_image_id=parent_image_id,
        status="queued",
        media_type="video",
        frames=total_frames,
    )
    if control_bytes:
        try:
            OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
            motion_ref_path(generation_id).write_bytes(control_bytes)
        except OSError:
            pass  # only the side-by-side download needs it

    await queue_service.enqueue(
        generation_id,
        workflow,
        post_process,
        timeout=queue_service.VIDEO_WAIT_TIMEOUT_SECONDS,
        dimensions=(w, h),
        free_before=True,
        progress_nodes=("15", "3") if use_hq else ("3",),
        stage_names=HQ_STAGE_NAMES if use_hq else ANIMATE_STAGE_NAMES if animate else SCAIL_STAGE_NAMES if scail
        else CONTROL_STAGE_NAMES if control_name else {"3": "샘플링"},
        segment=(1, segments) if segments > 1 else None,
    )
    return GenerateResponse(generation_id=generation_id, prompt_id="", status="queued")


@router.post("/video_generate", response_model=GenerateResponse)
async def video_generate(
    prompt: str = Form(..., max_length=MAX_PROMPT_CHARS),
    negative_prompt: str = Form(DEFAULT_NEGATIVE, max_length=MAX_PROMPT_CHARS),
    seed: Optional[int] = Form(None),
    steps: int = Form(20),
    cfg: float = Form(5.0),
    width: Optional[int] = Form(None),
    height: Optional[int] = Form(None),
    length: int = Form(49),
    fps: Optional[float] = Form(None),
    quality: str = Form("auto"),
    segments: int = Form(1),
    interpolate: int = Form(1),
    video_model: Optional[str] = Form(None),
    text_encoder: Optional[str] = Form(None),
    video_vae: Optional[str] = Form(None),
    parent_image_id: Optional[int] = Form(None),
    source_generation_id: Optional[int] = Form(None),
    file: Optional[UploadFile] = None,
    end_file: Optional[UploadFile] = None,
    end_generation_id: Optional[int] = Form(None),
    control_file: Optional[UploadFile] = None,
    control_type: str = Form("pose"),
    control_start: float = Form(0.0),
    tuning: Optional[str] = Form(None),
    hd: bool = Form(False),
):
    """Image-to-video when a file or source_generation_id is given, text-to-video otherwise; with control_file
    the clip follows the reference video's motion (pose, depth, canny or none = already a control video)."""
    log_generation_request(
        "/api/video_generate",
        {
            "prompt": prompt,
            "negative_prompt": negative_prompt,
            "seed": seed,
            "steps": steps,
            "cfg": cfg,
            "width": width,
            "height": height,
            "length": length,
            "fps": fps,
            "quality": quality,
            "segments": segments,
            "interpolate": interpolate,
            "video_model": video_model,
            "text_encoder": text_encoder,
            "video_vae": video_vae,
            "parent_image_id": parent_image_id,
            "source_generation_id": source_generation_id,
            "uploaded_file": file.filename if file else None,
            "end_generation_id": end_generation_id,
            "end_file": end_file.filename if end_file else None,
            "control_file": control_file.filename if control_file else None,
            "control_type": control_type if control_file else None,
            "control_start": control_start if control_file else None,
            "tuning": tuning or None,
            "hd": hd or None,
        },
    )
    return await create_video_job(
        prompt, negative_prompt, seed, steps, cfg, width, height, length, fps, quality, segments, interpolate,
        video_model, text_encoder, video_vae, parent_image_id, source_generation_id, file, end_file,
        end_generation_id, control_file, control_type, control_start, tuning, hd,
    )


GIF_MAX_FRAMES = 400  # the ping-pong reverse filter keeps every frame in memory


@router.get("/video_gif")
async def video_gif(generation_id: int, mode: str = "loop", width: int = 400, fps: float = 12.0):
    """A finished video as a looping GIF download ("pingpong" = forwards then backwards). Nothing is stored."""
    if mode not in video_extend.GIF_MODES:
        raise HTTPException(status_code=400, detail="mode는 loop 또는 pingpong이어야 합니다.")
    if not 160 <= width <= 832:
        raise HTTPException(status_code=400, detail="GIF 너비는 160~832px 사이여야 합니다.")
    if not 5 <= fps <= 30:
        raise HTTPException(status_code=400, detail="GIF fps는 5~30 사이여야 합니다.")
    row = db.get_generation(generation_id)
    if row is None or not row["image_path"] or row["media_type"] != "video":
        raise HTTPException(status_code=404, detail="GIF로 만들 영상 기록을 찾을 수 없습니다.")
    if (row["frames"] or 0) > GIF_MAX_FRAMES:
        raise HTTPException(status_code=400, detail=f"영상이 너무 깁니다 ({row['frames']}프레임). GIF는 {GIF_MAX_FRAMES}프레임까지 만듭니다.")
    src = output_files.find_result(row["image_path"])
    if src is None:
        raise HTTPException(status_code=404, detail="영상 파일을 찾을 수 없습니다.")
    try:
        data = await video_extend.make_gif(src, mode=mode, width=width, fps=fps)
    except video_extend.FfmpegMissingError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError:
        raise HTTPException(status_code=500, detail="GIF를 만들지 못했습니다.")
    name = f"studio_{generation_id}{'_pingpong' if mode == 'pingpong' else ''}.gif"
    return Response(content=data, media_type="image/gif", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/video_compare")
async def video_compare(generation_id: int, format: str = "gif", height: int = 360):
    """A motion-reference video next to the clip it followed (GIF or mp4 download; nothing stored)."""
    if format not in ("gif", "mp4"):
        raise HTTPException(status_code=400, detail="format은 gif 또는 mp4여야 합니다.")
    if not 160 <= height <= 720:
        raise HTTPException(status_code=400, detail="높이는 160~720px 사이여야 합니다.")
    row = db.get_generation(generation_id)
    if row is None or not row["image_path"] or row["media_type"] != "video":
        raise HTTPException(status_code=404, detail="영상 기록을 찾을 수 없습니다.")
    ref = motion_ref_path(generation_id)
    if not ref.is_file():
        raise HTTPException(status_code=404, detail="이 영상에는 참고 영상이 저장돼 있지 않습니다 (동작 참고 영상으로 만든 영상만 됩니다).")
    src = output_files.find_result(row["image_path"])
    if src is None:
        raise HTTPException(status_code=404, detail="영상 파일을 찾을 수 없습니다.")
    try:
        data = await video_extend.make_side_by_side(ref, src, height=height, fmt=format)
    except video_extend.FfmpegMissingError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError:
        raise HTTPException(status_code=500, detail="나란히 보기 파일을 만들지 못했습니다.")
    media = "image/gif" if format == "gif" else "video/mp4"
    return Response(content=data, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="studio_{generation_id}_vs_ref.{format}"'})


class InterpolateRequest(BaseModel):
    generation_id: int
    multiplier: int = 2


@router.post("/video_interpolate", response_model=GenerateResponse)
async def video_interpolate(req: InterpolateRequest):
    """Smooth an already generated video by inserting frames (RIFE/FILM)."""
    if not await comfyui_client.is_available():
        raise HTTPException(status_code=503, detail="ComfyUI가 꺼져 있습니다. 포털에서 ComfyUI를 켠 뒤 다시 시도하세요.")
    if req.multiplier not in (2, 3, 4):
        raise HTTPException(status_code=400, detail="배수는 2, 3, 4 중 하나여야 합니다.")
    row = db.get_generation(req.generation_id)
    if row is None or not row["image_path"] or row["media_type"] != "video":
        raise HTTPException(status_code=404, detail="보간할 영상 기록을 찾을 수 없습니다.")
    src = output_files.find_result(row["image_path"])
    if src is None:
        raise HTTPException(status_code=404, detail="영상 파일을 찾을 수 없습니다.")

    model = _pick_interpolation_model(await comfyui_client.get_interpolation_models())
    # the source clip's frame rate: frames / duration is not stored, so read it from the file
    fps = await _video_fps(src)
    upload = await comfyui_client.upload_image(f"interp_{src.name}", src.read_bytes())

    workflow = build_interpolation_workflow(upload["name"], model, req.multiplier, fps)
    frames = (row["frames"] - 1) * req.multiplier + 1 if row["frames"] else 0
    generation_id = db.create_generation(
        prompt=f"[보간 x{req.multiplier}] {row['prompt']}",
        negative_prompt=row["negative_prompt"],
        model=model,
        loras=[],
        seed=row["seed"],
        steps=0,
        cfg=0,
        width=row["width"],
        height=row["height"],
        sampler="interpolation",
        parent_image_id=req.generation_id,
        status="queued",
        media_type="video",
        frames=frames,
    )
    await queue_service.enqueue(
        generation_id,
        workflow,
        timeout=queue_service.VIDEO_WAIT_TIMEOUT_SECONDS,
        dimensions=(row["width"], row["height"]),
        free_before=True,
        progress_nodes=("4",),
    )
    return GenerateResponse(generation_id=generation_id, prompt_id="", status="queued")


async def _video_fps(path: Path) -> float:
    import asyncio
    import shutil

    ffprobe = shutil.which("ffprobe")
    if not ffprobe:  # the Studio image ships ffmpeg only; without this every clip was treated as 16 fps
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return 16.0
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-hide_banner", "-i", str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        _, err = await proc.communicate()
        return parse_ffmpeg_fps(err.decode(errors="ignore")) or 16.0
    proc = await asyncio.create_subprocess_exec(
        ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate", "-of", "default=nw=1:nk=1", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    try:
        num, den = out.decode().strip().split("/")
        return float(num) / float(den)
    except (ValueError, ZeroDivisionError):
        return 16.0


class UpscaleVideoRequest(BaseModel):
    generation_id: int
    scale: int = 2
    color_correction: str = "lab"


@router.post("/video_upscale", response_model=GenerateResponse)
async def video_upscale(req: UpscaleVideoRequest):
    """Upscale and restore an already generated video with SeedVR2 (a new gallery entry; the source stays)."""
    if not await comfyui_client.is_available():
        raise HTTPException(status_code=503, detail="ComfyUI가 꺼져 있습니다. 포털에서 ComfyUI를 켠 뒤 다시 시도하세요.")
    if req.scale != 2:
        raise HTTPException(status_code=400, detail="업스케일 배수는 2만 지원합니다.")
    if req.color_correction not in UPSCALE_COLOR_METHODS:
        raise HTTPException(status_code=400, detail=f"색 보정 방식은 {', '.join(UPSCALE_COLOR_METHODS)} 중 하나여야 합니다.")
    row = db.get_generation(req.generation_id)
    if row is None or not row["image_path"] or row["media_type"] != "video":
        raise HTTPException(status_code=404, detail="업스케일할 영상 기록을 찾을 수 없습니다.")
    width, height = (row["width"] or 0) * req.scale, (row["height"] or 0) * req.scale
    if max(width, height) > UPSCALE_MAX_SIDE:
        raise HTTPException(status_code=400, detail=f"결과가 너무 큽니다 ({width}x{height}). 긴 변 {UPSCALE_MAX_SIDE}px까지만 업스케일합니다.")
    src = output_files.find_result(row["image_path"])
    if src is None:
        raise HTTPException(status_code=404, detail="영상 파일을 찾을 수 없습니다.")
    unet, vae = pick_seedvr2(await comfyui_client.get_unets(), await comfyui_client.get_vaes())
    if not (unet and vae):
        raise HTTPException(status_code=400, detail="SeedVR2 모델이 없습니다. services/studio/fetch-seedvr2.sh로 받으세요.")

    upload = await comfyui_client.upload_image(f"upscale_{src.name}", src.read_bytes())
    seed = row["seed"] if row["seed"] is not None else 0
    workflow = build_seedvr2_upscale_workflow(upload["name"], unet, vae, req.scale, req.color_correction, seed)
    generation_id = db.create_generation(
        prompt=f"[업스케일 x{req.scale}] {row['prompt']}",
        negative_prompt=row["negative_prompt"],
        model=unet,
        loras=[],
        seed=seed,
        steps=1,
        cfg=1.0,
        width=width,
        height=height,
        sampler="seedvr2",
        parent_image_id=req.generation_id,
        status="queued",
        media_type="video",
        frames=row["frames"] or 0,
    )
    await queue_service.enqueue(
        generation_id,
        workflow,
        timeout=queue_service.VIDEO_WAIT_TIMEOUT_SECONDS,
        dimensions=(width, height),
        free_before=True,
        progress_nodes=("10",),
        stage_names={"10": "업스케일 (SeedVR2)"},
    )
    return GenerateResponse(generation_id=generation_id, prompt_id="", status="queued")
