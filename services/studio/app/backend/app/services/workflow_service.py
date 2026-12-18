import json
import random
import copy

from app.core.config import WORKFLOWS_DIR
from app.models.schemas import (
    GenerateRequest,
    Img2ImgParams,
    InpaintParams,
    ControlNetGenerateParams,
    IPAdapterGenerateParams,
    LoRAConfig,
    QwenGenerateParams,
    QwenEditParams,
)


def load_workflow(name: str) -> dict:
    path = WORKFLOWS_DIR / f"{name}.json"
    if not path.exists():
        raise FileNotFoundError(f"Workflow template not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def apply_loras_and_vae(workflow: dict, loras: list[LoRAConfig], vae: str | None) -> dict:
    """Chains LoraLoader nodes after the checkpoint and optionally overrides the VAE.

    Rewrites every node input that still points at the checkpoint's raw
    MODEL/CLIP/VAE outputs (node "4") to point at the last injected node instead,
    so this works unmodified across the txt2img/img2img/inpaint templates.
    """
    model_ref = ["4", 0]
    clip_ref = ["4", 1]
    vae_ref = ["4", 2]

    original_node_ids = list(workflow.keys())
    next_id = max(int(k) for k in workflow.keys()) + 1

    for lora in loras:
        node_id = str(next_id)
        next_id += 1
        workflow[node_id] = {
            "class_type": "LoraLoader",
            "inputs": {
                "model": model_ref,
                "clip": clip_ref,
                "lora_name": lora.name,
                "strength_model": lora.weight,
                "strength_clip": lora.weight,
            },
        }
        model_ref = [node_id, 0]
        clip_ref = [node_id, 1]

    if vae:
        node_id = str(next_id)
        next_id += 1
        workflow[node_id] = {"class_type": "VAELoader", "inputs": {"vae_name": vae}}
        vae_ref = [node_id, 0]

    for node_id in original_node_ids:
        inputs = workflow[node_id].get("inputs", {})
        if inputs.get("model") == ["4", 0]:
            inputs["model"] = model_ref
        if inputs.get("clip") == ["4", 1]:
            inputs["clip"] = clip_ref
        if inputs.get("vae") == ["4", 2]:
            inputs["vae"] = vae_ref

    return workflow


def apply_cfg_rescale(workflow: dict, multiplier: float) -> dict:
    """Inserts a RescaleCFG node in front of the KSampler (node "3") when `multiplier` > 0.

    Wraps whatever MODEL ref node "3" currently uses, so it must run after
    apply_loras_and_vae and before apply_hires_fix / apply_face_detailer, which copy
    node "3"'s model ref and so also get the rescaled model.
    """
    if multiplier <= 0:
        return workflow

    node_id = str(max(int(k) for k in workflow.keys()) + 1)
    workflow[node_id] = {
        "class_type": "RescaleCFG",
        "inputs": {"model": workflow["3"]["inputs"]["model"], "multiplier": multiplier},
    }
    workflow["3"]["inputs"]["model"] = [node_id, 0]
    return workflow


def apply_hires_fix(workflow: dict, enabled: bool, scale: float, denoise: float) -> dict:
    """Appends a second, higher-resolution KSampler pass fed by a latent upscale of the
    first pass's result (classic "hires fix"). No extra model file is required.

    Reads node "3" (KSampler) for its current model/positive/negative refs, so this must
    run after apply_loras_and_vae so it picks up the final (possibly LoRA-routed) refs.
    Node "8" (VAEDecode) is repointed at the new pass's output.
    """
    if not enabled:
        return workflow

    base_inputs = workflow["3"]["inputs"]
    next_id = max(int(k) for k in workflow.keys()) + 1
    upscale_id = str(next_id)
    resample_id = str(next_id + 1)

    workflow[upscale_id] = {
        "class_type": "LatentUpscaleBy",
        "inputs": {"samples": ["3", 0], "upscale_method": "nearest-exact", "scale_by": scale},
    }
    workflow[resample_id] = {
        "class_type": "KSampler",
        "inputs": {
            "seed": base_inputs["seed"],
            "steps": base_inputs["steps"],
            "cfg": base_inputs["cfg"],
            "sampler_name": base_inputs["sampler_name"],
            "scheduler": base_inputs["scheduler"],
            "denoise": denoise,
            "model": base_inputs["model"],
            "positive": base_inputs["positive"],
            "negative": base_inputs["negative"],
            "latent_image": [upscale_id, 0],
        },
    }
    workflow["8"]["inputs"]["samples"] = [resample_id, 0]

    return workflow


def apply_ipadapter(
    workflow: dict,
    enabled: bool,
    reference_image_name: str,
    ipadapter_model: str,
    clip_vision_model: str,
    weight: float,
    weight_type: str,
    start_at: float,
    end_at: float,
) -> dict:
    """Inserts an IPAdapterAdvanced node between the LoRA chain and ModelSamplingDiscrete
    (node "10"), so the reference image's style/subject conditions the whole generation.

    Must run after apply_loras_and_vae so it picks up the final MODEL ref.
    """
    if not enabled:
        return workflow

    next_id = max(int(k) for k in workflow.keys()) + 1
    image_id = str(next_id)
    clip_vision_id = str(next_id + 1)
    loader_id = str(next_id + 2)
    apply_id = str(next_id + 3)

    current_model_ref = workflow["10"]["inputs"]["model"]

    workflow[image_id] = {"class_type": "LoadImage", "inputs": {"image": reference_image_name}}
    workflow[clip_vision_id] = {"class_type": "CLIPVisionLoader", "inputs": {"clip_name": clip_vision_model}}
    workflow[loader_id] = {"class_type": "IPAdapterModelLoader", "inputs": {"ipadapter_file": ipadapter_model}}
    workflow[apply_id] = {
        "class_type": "IPAdapterAdvanced",
        "inputs": {
            "model": current_model_ref,
            "ipadapter": [loader_id, 0],
            "image": [image_id, 0],
            "weight": weight,
            "weight_type": weight_type,
            "combine_embeds": "concat",
            "start_at": start_at,
            "end_at": end_at,
            "embeds_scaling": "V only",
            "clip_vision": [clip_vision_id, 0],
        },
    }
    workflow["10"]["inputs"]["model"] = [apply_id, 0]

    return workflow


def apply_face_detailer(workflow: dict, enabled: bool, bbox_model: str | None, denoise: float) -> dict:
    """Chains one UltralyticsDetectorProvider + FaceDetailer pass per detector model.

    `bbox_model` may hold several comma-separated model names (e.g. face then hand); each
    pass re-samples only the regions its detector finds and feeds the next pass. The last
    pass is wired into SaveImage (node "9").

    Reads node "3" (KSampler) for model/seed/steps/cfg/sampler/scheduler, node "6" for
    clip/positive, node "7" for negative, and node "8" for vae, so this must run after
    apply_loras_and_vae / apply_ipadapter. The first pass reads node "8" (VAEDecode)'s
    output, so it also picks up whatever apply_hires_fix already produced there.
    """
    models = [m.strip() for m in (bbox_model or "").split(",") if m.strip()]
    if not enabled or not models:
        return workflow

    base = workflow["3"]["inputs"]
    image_ref = ["8", 0]

    for model_name in models:
        next_id = max(int(k) for k in workflow.keys()) + 1
        detector_id = str(next_id)
        detailer_id = str(next_id + 1)

        workflow[detector_id] = {"class_type": "UltralyticsDetectorProvider", "inputs": {"model_name": model_name}}
        workflow[detailer_id] = {
            "class_type": "FaceDetailer",
            "inputs": {
                "image": image_ref,
                "model": base["model"],
                "clip": workflow["6"]["inputs"]["clip"],
                "vae": workflow["8"]["inputs"]["vae"],
                "guide_size": 512,
                "guide_size_for": True,
                "max_size": 1024,
                "seed": base["seed"],
                "steps": base["steps"],
                "cfg": base["cfg"],
                "sampler_name": base["sampler_name"],
                "scheduler": base["scheduler"],
                "positive": ["6", 0],
                "negative": ["7", 0],
                "denoise": denoise,
                "feather": 5,
                "noise_mask": True,
                "force_inpaint": True,
                "bbox_threshold": 0.5,
                "bbox_dilation": 10,
                "bbox_crop_factor": 3.0,
                "sam_detection_hint": "center-1",
                "sam_dilation": 0,
                "sam_threshold": 0.93,
                "sam_bbox_expansion": 0,
                "sam_mask_hint_threshold": 0.7,
                "sam_mask_hint_use_negative": "False",
                "drop_size": 10,
                "bbox_detector": [detector_id, 0],
                "wildcard": "",
                "cycle": 1,
            },
        }
        image_ref = [detailer_id, 0]

    workflow["9"]["inputs"]["images"] = image_ref
    return workflow


CUTOUT_NODE = "GnuvilToonOutCutout"


def apply_transparent_background(workflow: dict, cutout_model: str | None) -> dict:
    """Cuts the character out of the final image (ComfyUI's gnuvil_toonout node, ToonOut on the GPU)
    so SaveImage (node "9") writes an RGBA PNG. Must run after every step that changes the image."""
    if not cutout_model:
        return workflow
    cutout_id = str(max(int(k) for k in workflow.keys()) + 1)
    workflow[cutout_id] = {
        "class_type": CUTOUT_NODE,
        "inputs": {"image": workflow["9"]["inputs"]["images"], "model_name": cutout_model},
    }
    workflow["9"]["inputs"]["images"] = [cutout_id, 0]
    return workflow


def build_txt2img_workflow(req: GenerateRequest, cutout_model: str | None = None) -> tuple[dict, int]:
    workflow = copy.deepcopy(load_workflow("txt2img"))
    seed = req.seed if req.seed is not None else random.randint(0, 2**32 - 1)

    workflow["4"]["inputs"]["ckpt_name"] = req.checkpoint
    workflow["10"]["inputs"]["sampling"] = req.sampling
    workflow["10"]["inputs"]["zsnr"] = bool(req.rescale_betas_zero_snr)
    workflow["5"]["inputs"]["width"] = req.width
    workflow["5"]["inputs"]["height"] = req.height
    workflow["6"]["inputs"]["text"] = req.prompt
    workflow["7"]["inputs"]["text"] = req.negative_prompt
    workflow["3"]["inputs"]["seed"] = seed
    workflow["3"]["inputs"]["steps"] = req.steps
    workflow["3"]["inputs"]["cfg"] = req.cfg
    workflow["3"]["inputs"]["sampler_name"] = req.sampler

    apply_loras_and_vae(workflow, req.loras, req.vae)
    apply_cfg_rescale(workflow, req.cfg_rescale)
    apply_hires_fix(workflow, req.hires_fix, req.hires_scale, req.hires_denoise)
    apply_face_detailer(workflow, req.face_detailer, req.face_detailer_model, req.face_detailer_denoise)
    if req.transparent_background:
        apply_transparent_background(workflow, cutout_model)

    return workflow, seed


def build_img2img_workflow(params: Img2ImgParams, comfyui_image_name: str) -> tuple[dict, int]:
    workflow = copy.deepcopy(load_workflow("img2img"))
    seed = params.seed if params.seed is not None else random.randint(0, 2**32 - 1)

    workflow["4"]["inputs"]["ckpt_name"] = params.checkpoint
    workflow["10"]["inputs"]["sampling"] = params.sampling
    workflow["12"]["inputs"]["image"] = comfyui_image_name
    workflow["6"]["inputs"]["text"] = params.prompt
    workflow["7"]["inputs"]["text"] = params.negative_prompt
    workflow["3"]["inputs"]["seed"] = seed
    workflow["3"]["inputs"]["steps"] = params.steps
    workflow["3"]["inputs"]["cfg"] = params.cfg
    workflow["3"]["inputs"]["sampler_name"] = params.sampler
    workflow["3"]["inputs"]["denoise"] = params.denoise

    apply_loras_and_vae(workflow, params.loras, params.vae)
    apply_hires_fix(workflow, params.hires_fix, params.hires_scale, params.hires_denoise)
    apply_face_detailer(workflow, params.face_detailer, params.face_detailer_model, params.face_detailer_denoise)

    return workflow, seed


def build_inpaint_workflow(
    params: InpaintParams, comfyui_image_name: str, comfyui_mask_name: str
) -> tuple[dict, int]:
    workflow = copy.deepcopy(load_workflow("inpaint"))
    seed = params.seed if params.seed is not None else random.randint(0, 2**32 - 1)

    workflow["4"]["inputs"]["ckpt_name"] = params.checkpoint
    workflow["10"]["inputs"]["sampling"] = params.sampling
    workflow["12"]["inputs"]["image"] = comfyui_image_name
    workflow["13"]["inputs"]["image"] = comfyui_mask_name
    workflow["15"]["inputs"]["expand"] = params.grow_mask_by
    if params.inpaint_mode == "fill":
        workflow["14"] = {
            "class_type": "VAEEncodeForInpaint",
            "inputs": {"pixels": ["12", 0], "vae": ["4", 2], "mask": ["20", 0], "grow_mask_by": 0},
        }
        del workflow["11"]
    blur = max(1, min(31, params.mask_blur))
    workflow["19"]["inputs"]["blur_radius"] = blur
    workflow["19"]["inputs"]["sigma"] = max(0.1, min(10.0, blur / 2))
    workflow["6"]["inputs"]["text"] = params.prompt
    workflow["7"]["inputs"]["text"] = params.negative_prompt
    workflow["3"]["inputs"]["seed"] = seed
    workflow["3"]["inputs"]["steps"] = params.steps
    workflow["3"]["inputs"]["cfg"] = params.cfg
    workflow["3"]["inputs"]["sampler_name"] = params.sampler
    # "fill" starts from a blank (grey) latent; anything below 1.0 leaves that grey/green cast behind
    workflow["3"]["inputs"]["denoise"] = 1.0 if params.inpaint_mode == "fill" else params.denoise

    apply_loras_and_vae(workflow, params.loras, params.vae)
    apply_hires_fix(workflow, params.hires_fix, params.hires_scale, params.hires_denoise)
    apply_face_detailer(workflow, params.face_detailer, params.face_detailer_model, params.face_detailer_denoise)

    return workflow, seed


def apply_interpolation(workflow: dict, multiplier: int, model_name: str | None) -> dict:
    """Doubles (or more) the frame rate of a video graph: decoded frames -> RIFE/FILM -> CreateVideo.

    Expects the standard video layout: VAEDecode "8" feeding CreateVideo "11".
    """
    if multiplier <= 1 or not model_name:
        return workflow
    workflow["20"] = {"class_type": "FrameInterpolationModelLoader", "inputs": {"model_name": model_name}}
    workflow["21"] = {
        "class_type": "FrameInterpolate",
        "inputs": {"interp_model": ["20", 0], "images": ["8", 0], "multiplier": multiplier},
    }
    workflow["11"]["inputs"]["images"] = ["21", 0]
    workflow["11"]["inputs"]["fps"] = float(workflow["11"]["inputs"]["fps"]) * multiplier
    return workflow


def build_upscale_workflow(image_name: str, model_name: str, scale_by: float, keep_checkpoint: str | None = None) -> dict:
    """Enlarges an image in ComfyUI's input folder with an ESRGAN-style model, then resizes the
    model's fixed output (usually 4x) to the requested factor with Lanczos.

    `keep_checkpoint` adds an unconnected checkpoint loader. It never runs, but ComfyUI marks every node
    of a prompt as in use, so its RAM-pressure cache keeps that image model (and it stays in VRAM)
    instead of dropping it while the upscale runs. The upscale model itself is dropped by the next
    prompt that does not contain it."""
    workflow = {
        "1": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "2": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": model_name}},
        "3": {"class_type": "ImageUpscaleWithModel", "inputs": {"upscale_model": ["2", 0], "image": ["1", 0]}},
    }
    last = "3"
    if abs(scale_by - 1.0) > 1e-6:
        workflow["4"] = {"class_type": "ImageScaleBy", "inputs": {"image": ["3", 0], "upscale_method": "lanczos", "scale_by": scale_by}}
        last = "4"
    workflow["9"] = {"class_type": "SaveImage", "inputs": {"images": [last, 0], "filename_prefix": "local_image_ai_upscale"}}
    if keep_checkpoint:
        workflow["90"] = {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": keep_checkpoint}}
    return workflow


# The blueprint's 512 px x 64-frame VAE tiles ran out of the V100's 16 GB while decoding 960x1408 frames
# (the 3B model stays loaded at fp16, 6.5 GB), so decoding uses small tiles. Encoding fit at the blueprint's
# size, and small encode tiles had made it take ~4.4 of 6.6 minutes, so encoding keeps the large ones.
SEEDVR2_ENCODE_TILES = {"tile_size": 512, "overlap": 128, "temporal_size": 64, "temporal_overlap": 8}
SEEDVR2_DECODE_TILES = {"tile_size": 256, "overlap": 64, "temporal_size": 16, "temporal_overlap": 4}


def build_seedvr2_upscale_workflow(
    video_name: str, unet: str, vae: str, scale: int, color_correction: str, seed: int
) -> dict:
    """SeedVR2 video upscale/restoration of a file in ComfyUI's input folder (ComfyUI's built-in nodes).

    Mirrors ComfyUI's "Upscale Video (SeedVR2 3B Int8)" blueprint: lanczos resize, one sampling step per
    temporal chunk (chunk size chosen automatically to fit free VRAM), colour matched back to the resized
    input. The source frame rate is taken from the video itself.
    """
    return {
        "1": {"class_type": "LoadVideo", "inputs": {"file": video_name}},
        "2": {"class_type": "GetVideoComponents", "inputs": {"video": ["1", 0]}},
        "3": {"class_type": "ResizeImageMaskNode", "inputs": {
            "input": ["2", 0], "resize_type": "scale by multiplier", "resize_type.multiplier": scale,
            "scale_method": "lanczos"}},
        "4": {"class_type": "SeedVR2Preprocess", "inputs": {"resized_images": ["3", 0]}},
        "5": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
        "6": {"class_type": "VAEEncodeTiled", "inputs": {"pixels": ["4", 0], "vae": ["5", 0], **SEEDVR2_ENCODE_TILES}},
        "7": {"class_type": "SeedVR2TemporalChunk", "inputs": {"latent": ["6", 0], "temporal_overlap": 0, "chunking_mode": "auto"}},
        "8": {"class_type": "UNETLoader", "inputs": {"unet_name": unet, "weight_dtype": "default"}},
        "9": {"class_type": "SeedVR2Conditioning", "inputs": {"model": ["8", 0], "vae_conditioning": ["7", 0]}},
        "10": {"class_type": "KSampler", "inputs": {
            "model": ["8", 0], "positive": ["9", 0], "negative": ["9", 1], "latent_image": ["7", 0],
            "seed": seed, "steps": 1, "cfg": 1.0, "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}},
        "11": {"class_type": "SeedVR2TemporalMerge", "inputs": {"latents": ["10", 0], "temporal_overlap": ["7", 1]}},
        "12": {"class_type": "VAEDecodeTiled", "inputs": {"samples": ["11", 0], "vae": ["5", 0], **SEEDVR2_DECODE_TILES}},
        "13": {"class_type": "SeedVR2PostProcessing", "inputs": {
            "images": ["12", 0], "original_resized_images": ["3", 0], "color_correction_method": color_correction}},
        "14": {"class_type": "CreateVideo", "inputs": {"images": ["13", 0], "fps": ["2", 2]}},
        "15": {"class_type": "SaveVideo", "inputs": {
            "video": ["14", 0], "filename_prefix": "video/local_image_ai_upscaled", "format": "auto", "codec": "auto"}},
    }


def build_interpolation_workflow(video_name: str, model_name: str, multiplier: int, fps: float) -> dict:
    """Interpolates an existing video file that sits in ComfyUI's input folder."""
    return {
        "1": {"class_type": "LoadVideo", "inputs": {"file": video_name}},
        "2": {"class_type": "GetVideoComponents", "inputs": {"video": ["1", 0]}},
        "3": {"class_type": "FrameInterpolationModelLoader", "inputs": {"model_name": model_name}},
        "4": {"class_type": "FrameInterpolate", "inputs": {"interp_model": ["3", 0], "images": ["2", 0], "multiplier": multiplier}},
        "5": {"class_type": "CreateVideo", "inputs": {"images": ["4", 0], "fps": fps * multiplier}},
        "6": {"class_type": "SaveVideo", "inputs": {"video": ["5", 0], "filename_prefix": "video/local_image_ai_smooth", "format": "auto", "codec": "auto"}},
    }


def build_video_workflow(
    *,
    prompt: str,
    negative_prompt: str,
    unet: str,
    text_encoder: str,
    vae: str,
    width: int,
    height: int,
    length: int,
    steps: int,
    cfg: float,
    seed: int | None,
    fps: float,
    image_name: str | None,
) -> tuple[dict, int]:
    """Wan 2.2 TI2V graph: image-to-video when `image_name` is given, text-to-video otherwise."""
    workflow = copy.deepcopy(load_workflow("wan_video"))
    seed = seed if seed is not None else random.randint(0, 2**32 - 1)

    workflow["4"]["inputs"]["unet_name"] = unet
    workflow["5"]["inputs"]["clip_name"] = text_encoder
    if unet.lower().endswith(".gguf"):  # ComfyUI-GGUF loaders take the same file names without dtype/device options
        workflow["4"].update(class_type="UnetLoaderGGUF", inputs={"unet_name": unet})
    if text_encoder.lower().endswith(".gguf"):
        workflow["5"].update(class_type="CLIPLoaderGGUF", inputs={"clip_name": text_encoder, "type": "wan"})
    workflow["13"]["inputs"]["vae_name"] = vae
    workflow["6"]["inputs"]["text"] = prompt
    workflow["7"]["inputs"]["text"] = negative_prompt
    workflow["3"]["inputs"]["seed"] = seed
    workflow["3"]["inputs"]["steps"] = steps
    workflow["3"]["inputs"]["cfg"] = cfg
    workflow["11"]["inputs"]["fps"] = fps
    workflow["14"]["inputs"].update({"width": width, "height": height, "length": length})
    if image_name:
        workflow["12"]["inputs"]["image"] = image_name
    else:
        del workflow["12"]
        del workflow["14"]["inputs"]["start_image"]
    return workflow, seed


def build_video_hq_workflow(
    *,
    prompt: str,
    negative_prompt: str,
    high_model: str,
    low_model: str,
    high_lora: str,
    low_lora: str,
    text_encoder: str,
    vae: str,
    width: int,
    height: int,
    length: int,
    seed: int | None,
    fps: float,
    image_name: str,
    end_image_name: str | None = None,
) -> tuple[dict, int]:
    """Wan 2.2 I2V A14B (GGUF) with the 4-step Lightning LoRAs: high-noise expert for the first half of
    the steps, low-noise expert for the rest. Image-to-video only; with `end_image_name` the clip is pinned
    to that last frame too (ComfyUI's WanFirstLastFrameToVideo, which takes the same inputs plus end_image)."""
    workflow = copy.deepcopy(load_workflow("wan14b_i2v"))
    seed = seed if seed is not None else random.randint(0, 2**32 - 1)

    workflow["4"]["inputs"]["unet_name"] = high_model
    workflow["16"]["inputs"]["unet_name"] = low_model
    workflow["17"]["inputs"]["lora_name"] = high_lora
    workflow["18"]["inputs"]["lora_name"] = low_lora
    workflow["5"]["inputs"]["clip_name"] = text_encoder
    if text_encoder.lower().endswith(".gguf"):
        workflow["5"].update(class_type="CLIPLoaderGGUF", inputs={"clip_name": text_encoder, "type": "wan"})
    workflow["13"]["inputs"]["vae_name"] = vae
    workflow["6"]["inputs"]["text"] = prompt
    workflow["7"]["inputs"]["text"] = negative_prompt
    workflow["12"]["inputs"]["image"] = image_name
    workflow["14"]["inputs"].update({"width": width, "height": height, "length": length})
    if end_image_name:
        workflow["20"] = {"class_type": "LoadImage", "inputs": {"image": end_image_name}}
        workflow["14"]["class_type"] = "WanFirstLastFrameToVideo"
        workflow["14"]["inputs"]["end_image"] = ["20", 0]
    workflow["3"]["inputs"]["noise_seed"] = seed
    workflow["15"]["inputs"]["noise_seed"] = seed
    workflow["11"]["inputs"]["fps"] = fps
    return workflow, seed


VIDEO_CONTROL_TYPES = ("pose", "depth", "canny", "none")
VIDEO_CONTROL_RESOLUTION = 512  # per-frame detection size; the frames themselves are at most 832 px
VIDEO_CANNY = (0.1, 0.6)  # ComfyUI's Wan 2.2 5B Fun Control template


def build_video_control_workflow(
    *,
    prompt: str,
    negative_prompt: str,
    unet: str,
    text_encoder: str,
    vae: str,
    width: int,
    height: int,
    length: int,
    steps: int,
    cfg: float,
    seed: int | None,
    fps: float,
    control_video_name: str,
    control_type: str,
    image_name: str | None = None,
) -> tuple[dict, int]:
    """Wan 2.2 Fun 5B Control: the clip follows the motion of a reference video (already trimmed, resampled
    and cropped to width x height by Studio) turned into pose skeletons, depth maps or edges, or used as it is
    when it already is such a video. `image_name` is the character/scene reference (ref_image).

    Same loaders, sampler and shift as the fast 5B graph; only the latent node becomes Wan22FunControlToVideo.
    """
    if control_type not in VIDEO_CONTROL_TYPES:
        raise ValueError(f"unknown control type: {control_type}")
    workflow, seed = build_video_workflow(
        prompt=prompt, negative_prompt=negative_prompt, unet=unet, text_encoder=text_encoder, vae=vae,
        width=width, height=height, length=length, steps=steps, cfg=cfg, seed=seed, fps=fps, image_name=image_name,
    )
    workflow["15"] = {"class_type": "LoadVideo", "inputs": {"file": control_video_name}}
    workflow["16"] = {"class_type": "GetVideoComponents", "inputs": {"video": ["15", 0]}}
    frames = ["16", 0]
    if control_type == "pose":
        workflow["17"] = build_pose_preprocess_node(frames, VIDEO_CONTROL_RESOLUTION, thick_sticks=False)
    elif control_type == "depth":
        workflow["17"] = build_depth_preprocess_node(frames, VIDEO_CONTROL_RESOLUTION)
    elif control_type == "canny":
        low, high = VIDEO_CANNY
        workflow["17"] = {"class_type": "Canny", "inputs": {"image": frames, "low_threshold": low, "high_threshold": high}}
    control = ["17", 0] if "17" in workflow else frames

    latent = {
        "positive": ["6", 0],
        "negative": ["7", 0],
        "vae": ["13", 0],
        "width": width,
        "height": height,
        "length": length,
        "batch_size": 1,
        "control_video": control,
    }
    if image_name:
        latent["ref_image"] = ["12", 0]
    workflow["14"] = {"class_type": "Wan22FunControlToVideo", "inputs": latent}
    workflow["3"]["inputs"].update(positive=["14", 0], negative=["14", 1], latent_image=["14", 2])
    return workflow, seed


ANIMATE_STEPS = 6  # with the lightx2v I2V distill LoRA: 6 steps, cfg 1, euler/simple, shift 8
ANIMATE_POSE_RESOLUTION = 768


def build_video_animate_workflow(
    *,
    prompt: str,
    negative_prompt: str,
    unet: str,
    lora: str,
    clip_vision: str,
    text_encoder: str,
    vae: str,
    width: int,
    height: int,
    length: int,
    seed: int | None,
    fps: float,
    control_video_name: str,
    image_name: str,
) -> tuple[dict, int]:
    """Wan 2.2 Animate 14B: the character in `image_name` performs the driving clip (already trimmed,
    resampled and cropped to width x height by Studio). Two things are read from every frame of the clip:
    a body-and-hands skeleton (pose_video) and a square crop around the face (face_video), which carries the
    expression: mouth, eyes, head turn. The face box comes from DWPose's face landmarks through ComfyUI's own
    SDPoseFaceBBoxes and CropByBBoxes nodes. WanAnimateToVideo puts the reference image in front of the
    latent, so its trim_latent output is cut off again before decoding."""
    seed = seed if seed is not None else random.randint(0, 2**32 - 1)
    gguf = unet.lower().endswith(".gguf")
    workflow = {
        "4": {"class_type": "UnetLoaderGGUF", "inputs": {"unet_name": unet}} if gguf
        else {"class_type": "UNETLoader", "inputs": {"unet_name": unet, "weight_dtype": "default"}},
        "5": {"class_type": "CLIPLoader", "inputs": {"clip_name": text_encoder, "type": "wan", "device": "default"}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["5", 0]}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": negative_prompt, "clip": ["5", 0]}},
        "13": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
        "12": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "17": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["4", 0], "lora_name": lora, "strength_model": 1.0}},
        "10": {"class_type": "ModelSamplingSD3", "inputs": {"shift": 8.0, "model": ["17", 0]}},
        "18": {"class_type": "CLIPVisionLoader", "inputs": {"clip_name": clip_vision}},
        "19": {"class_type": "CLIPVisionEncode", "inputs": {"clip_vision": ["18", 0], "image": ["12", 0], "crop": "none"}},
        "15": {"class_type": "LoadVideo", "inputs": {"file": control_video_name}},
        "16": {"class_type": "GetVideoComponents", "inputs": {"video": ["15", 0]}},
        # skeleton the body follows: no face dots, the face has its own input
        "22": build_pose_preprocess_node(["16", 0], ANIMATE_POSE_RESOLUTION, thick_sticks=False),
        # the same detector again with face landmarks on, only for its keypoints (output 1)
        "23": build_pose_preprocess_node(["16", 0], ANIMATE_POSE_RESOLUTION, thick_sticks=False),
        "24": {"class_type": "SDPoseFaceBBoxes", "inputs": {"keypoints": ["23", 1], "scale": 1.5, "force_square": True}},
        "25": {
            "class_type": "CropByBBoxes",
            "inputs": {"image": ["16", 0], "bboxes": ["24", 0], "output_width": 512, "output_height": 512,
                       "padding": 0, "keep_aspect": "stretch"},
        },
        "14": {
            "class_type": "WanAnimateToVideo",
            "inputs": {
                "positive": ["6", 0], "negative": ["7", 0], "vae": ["13", 0],
                "width": width, "height": height, "length": length, "batch_size": 1,
                "clip_vision_output": ["19", 0], "reference_image": ["12", 0],
                "face_video": ["25", 0], "pose_video": ["22", 0],
                "continue_motion_max_frames": 5, "video_frame_offset": 0,
            },
        },
        "3": {
            "class_type": "KSampler",
            "inputs": {"seed": seed, "steps": ANIMATE_STEPS, "cfg": 1.0, "sampler_name": "euler", "scheduler": "simple",
                       "denoise": 1.0, "model": ["10", 0], "positive": ["14", 0], "negative": ["14", 1],
                       "latent_image": ["14", 2]},
        },
        "26": {"class_type": "TrimVideoLatent", "inputs": {"samples": ["3", 0], "trim_amount": ["14", 3]}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["26", 0], "vae": ["13", 0]}},
        "11": {"class_type": "CreateVideo", "inputs": {"images": ["8", 0], "fps": fps}},
        "9": {"class_type": "SaveVideo", "inputs": {"video": ["11", 0], "filename_prefix": "video/local_image_ai",
                                                    "format": "auto", "codec": "auto"}},
    }
    if text_encoder.lower().endswith(".gguf"):
        workflow["5"] = {"class_type": "CLIPLoaderGGUF", "inputs": {"clip_name": text_encoder, "type": "wan"}}
    workflow["22"]["inputs"]["detect_face"] = "disable"
    workflow["23"]["inputs"]["detect_hand"] = "disable"
    return workflow, seed


SCAIL_STEPS = 6  # ComfyUI's SCAIL-2 template with the lightx2v LoRA at 0.8: 6 steps, cfg 1, euler/simple, shift 5
SCAIL_SAM_PROMPT = "human"  # what SAM 3 looks for in the clip and in the character image


def build_video_scail_workflow(
    *,
    prompt: str,
    negative_prompt: str,
    unet: str,
    lora: str,
    dpo_lora: str | None,
    clip_vision: str,
    sam_checkpoint: str,
    text_encoder: str,
    vae: str,
    width: int,
    height: int,
    length: int,
    seed: int | None,
    fps: float,
    control_video_name: str,
    image_name: str,
    replace: bool = False,
) -> tuple[dict, int]:
    """SCAIL-2 (Wan 2.1 14B) in animation mode: the character in `image_name` performs the driving clip.
    With `replace` (replacement mode) the clip's own scene is kept and only the tracked person in it is
    swapped for the character, the mode ComfyUI's SCAIL-2 template is built around.
    The model reads the clip's frames directly, so there is no skeleton step that can fail on drawn or
    oddly proportioned characters. What it needs instead is to know which pixels are the performer: SAM 3
    tracks "human" through the clip and finds it in the character image, and SCAIL2ColoredMask paints both
    (black background for the clip, white for the image, as animation mode expects)."""
    seed = seed if seed is not None else random.randint(0, 2**32 - 1)
    gguf = unet.lower().endswith(".gguf")
    workflow = {
        "4": {"class_type": "UnetLoaderGGUF", "inputs": {"unet_name": unet}} if gguf
        else {"class_type": "UNETLoader", "inputs": {"unet_name": unet, "weight_dtype": "default"}},
        "5": {"class_type": "CLIPLoader", "inputs": {"clip_name": text_encoder, "type": "wan", "device": "default"}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["5", 0]}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": negative_prompt, "clip": ["5", 0]}},
        "13": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
        "12": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "17": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["4", 0], "lora_name": lora, "strength_model": 0.8}},
        "10": {"class_type": "ModelSamplingSD3", "inputs": {"shift": 5.0, "model": ["17", 0]}},
        "18": {"class_type": "CLIPVisionLoader", "inputs": {"clip_name": clip_vision}},
        "19": {"class_type": "CLIPVisionEncode", "inputs": {"clip_vision": ["18", 0], "image": ["12", 0], "crop": "none"}},
        "15": {"class_type": "LoadVideo", "inputs": {"file": control_video_name}},
        "16": {"class_type": "GetVideoComponents", "inputs": {"video": ["15", 0]}},
        "28": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": sam_checkpoint}},
        "29": {"class_type": "CLIPTextEncode", "inputs": {"text": SCAIL_SAM_PROMPT, "clip": ["28", 1]}},
        "30": {
            "class_type": "SAM3_VideoTrack",
            "inputs": {"images": ["16", 0], "model": ["28", 0], "conditioning": ["29", 0],
                       "detection_threshold": 0.5, "max_objects": 4, "detect_interval": 1},
        },
        "31": {
            "class_type": "SAM3_VideoTrack",
            "inputs": {"images": ["12", 0], "model": ["28", 0], "conditioning": ["29", 0],
                       "detection_threshold": 0.5, "max_objects": 4, "detect_interval": 1},
        },
        "32": {
            "class_type": "SCAIL2ColoredMask",
            "inputs": {"driving_track_data": ["30", 0], "ref_track_data": ["31", 0], "object_indices": "",
                       "sort_by": "left_to_right", "replacement_mode": replace},
        },
        "14": {
            "class_type": "WanSCAILToVideo",
            "inputs": {
                "positive": ["6", 0], "negative": ["7", 0], "vae": ["13", 0],
                "width": width, "height": height, "length": length, "batch_size": 1,
                "pose_video": ["16", 0], "pose_video_mask": ["32", 0], "replacement_mode": replace,
                "pose_strength": 1.0, "pose_start": 0.0, "pose_end": 1.0,
                "reference_image": ["12", 0], "reference_image_mask": ["32", 1], "clip_vision_output": ["19", 0],
                "video_frame_offset": 0, "previous_frame_count": 5,
            },
        },
        "3": {
            "class_type": "KSampler",
            "inputs": {"seed": seed, "steps": SCAIL_STEPS, "cfg": 1.0, "sampler_name": "euler", "scheduler": "simple",
                       "denoise": 1.0, "model": ["10", 0], "positive": ["14", 0], "negative": ["14", 1],
                       "latent_image": ["14", 2]},
        },
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["3", 0], "vae": ["13", 0]}},
        "11": {"class_type": "CreateVideo", "inputs": {"images": ["8", 0], "fps": fps}},
        "9": {"class_type": "SaveVideo", "inputs": {"video": ["11", 0], "filename_prefix": "video/local_image_ai",
                                                    "format": "auto", "codec": "auto"}},
    }
    if text_encoder.lower().endswith(".gguf"):
        workflow["5"] = {"class_type": "CLIPLoaderGGUF", "inputs": {"clip_name": text_encoder, "type": "wan"}}
    if dpo_lora:  # the model's own quality LoRA (hands, lips, eyes) goes on before the step-distill LoRA
        workflow["27"] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["4", 0], "lora_name": dpo_lora, "strength_model": 1.0}}
        workflow["17"]["inputs"]["model"] = ["27", 0]
    return workflow, seed


def apply_qwen_loras(workflow: dict, loras: list[LoRAConfig], model_ref: list) -> list:
    """Chains LoraLoaderModelOnly nodes onto a Qwen-Image MODEL ref (these community LoRAs only
    target the diffusion transformer, not the text encoder). Returns the final MODEL ref."""
    next_id = max(int(k) for k in workflow.keys()) + 1
    for lora in loras:
        node_id = str(next_id)
        next_id += 1
        workflow[node_id] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": model_ref, "lora_name": lora.name, "strength_model": lora.weight},
        }
        model_ref = [node_id, 0]
    return model_ref


def build_qwen_txt2img_workflow(
    params: QwenGenerateParams, unet: str, text_encoder: str, vae: str
) -> tuple[dict, int]:
    workflow = copy.deepcopy(load_workflow("qwen_txt2img"))
    seed = params.seed if params.seed is not None else random.randint(0, 2**32 - 1)

    workflow["4"]["inputs"]["unet_name"] = unet
    workflow["11"]["inputs"]["clip_name"] = text_encoder
    workflow["10"]["inputs"]["vae_name"] = vae
    workflow["5"]["inputs"]["width"] = params.width
    workflow["5"]["inputs"]["height"] = params.height
    workflow["6"]["inputs"]["text"] = params.prompt
    workflow["7"]["inputs"]["text"] = params.negative_prompt
    workflow["3"]["inputs"]["seed"] = seed
    workflow["3"]["inputs"]["steps"] = params.steps
    workflow["3"]["inputs"]["cfg"] = params.cfg
    workflow["3"]["inputs"]["model"] = apply_qwen_loras(workflow, params.loras, ["4", 0])

    return workflow, seed


def build_qwen_edit_workflow(
    params: QwenEditParams, unet: str, text_encoder: str, vae: str, image_name: str, width: int, height: int,
    ref_names: "list[str] | tuple[str, ...]" = (),
    sampler: "tuple[str, str] | None" = None,
    shift: "float | None" = None,
) -> tuple[dict, int]:
    """Qwen-Image-Edit: the reference image feeds TextEncodeQwenImageEditPlus (which derives its own
    reference latents), while the KSampler canvas is a plain empty latent at `width`/`height`.

    `ref_names` (up to 2 uploaded images) become Picture 2 and Picture 3 of both encode nodes, e.g. an
    outfit for the character in Picture 1. `sampler` (name, scheduler) and `shift` override the template's
    euler/simple and 3.1, for merges tuned to other settings."""
    if len(ref_names) > 2:
        raise ValueError("Qwen-Image-Edit takes at most 3 pictures")
    workflow = copy.deepcopy(load_workflow("qwen_edit"))
    seed = params.seed if params.seed is not None else random.randint(0, 2**32 - 1)

    workflow["4"]["inputs"]["unet_name"] = unet
    workflow["11"]["inputs"]["clip_name"] = text_encoder
    workflow["10"]["inputs"]["vae_name"] = vae
    workflow["13"]["inputs"]["image"] = image_name
    workflow["5"]["inputs"]["width"] = width
    workflow["5"]["inputs"]["height"] = height
    workflow["6"]["inputs"]["prompt"] = params.prompt
    workflow["3"]["inputs"]["seed"] = seed
    workflow["3"]["inputs"]["steps"] = params.steps
    workflow["3"]["inputs"]["cfg"] = params.cfg
    if sampler is not None:
        workflow["3"]["inputs"]["sampler_name"], workflow["3"]["inputs"]["scheduler"] = sampler
    if shift is not None:
        workflow["12"]["inputs"]["shift"] = shift
    workflow["12"]["inputs"]["model"] = apply_qwen_loras(workflow, params.loras, ["4", 0])
    for slot, name in enumerate(ref_names, start=2):
        node_id = str(max(int(k) for k in workflow) + 1)
        workflow[node_id] = {"class_type": "LoadImage", "inputs": {"image": name}}
        for encode in ("6", "7"):
            workflow[encode]["inputs"][f"image{slot}"] = [node_id, 0]

    return workflow, seed


def build_pose_preprocess_node(image_ref: list, resolution: int = 1024, thick_sticks: bool = True) -> dict:
    """DWPose (comfyui_controlnet_aux) node that renders an OpenPose skeleton image.

    thick_sticks widens the limbs for xinsr's SDXL ControlNet; Wan Fun Control was trained on plain skeletons."""
    return {
        "class_type": "DWPreprocessor",
        "inputs": {
            "image": image_ref,
            "detect_hand": "enable",
            "detect_body": "enable",
            "detect_face": "enable",
            "resolution": resolution,
            "bbox_detector": "None",
            "pose_estimator": "dw-ll_ucoco_384_bs5.torchscript.pt",
            "scale_stick_for_xinsr_cn": "enable" if thick_sticks else "disable",
        },
    }


DEPTH_CKPT = "depth_anything_v2_vitl.pth"


def build_depth_preprocess_node(image_ref: list, resolution: int = 1024) -> dict:
    """Depth Anything V2 (comfyui_controlnet_aux) depth map: near is bright, far is dark.

    The checkpoint (~1.3 GB) is downloaded into state/comfyui/controlnet_aux on first use, like DWPose's.
    """
    return {
        "class_type": "DepthAnythingV2Preprocessor",
        "inputs": {"image": image_ref, "ckpt_name": DEPTH_CKPT, "resolution": resolution},
    }


def build_controlnet_workflow(
    params: ControlNetGenerateParams, comfyui_control_image_name: str
) -> tuple[dict, int]:
    workflow = copy.deepcopy(load_workflow("controlnet_txt2img"))
    seed = params.seed if params.seed is not None else random.randint(0, 2**32 - 1)

    workflow["4"]["inputs"]["ckpt_name"] = params.checkpoint
    workflow["10"]["inputs"]["sampling"] = params.sampling
    workflow["5"]["inputs"]["width"] = params.width
    workflow["5"]["inputs"]["height"] = params.height
    workflow["6"]["inputs"]["text"] = params.prompt
    workflow["7"]["inputs"]["text"] = params.negative_prompt
    workflow["3"]["inputs"]["seed"] = seed
    workflow["3"]["inputs"]["steps"] = params.steps
    workflow["3"]["inputs"]["cfg"] = params.cfg
    workflow["3"]["inputs"]["sampler_name"] = params.sampler

    workflow["14"]["inputs"]["image"] = comfyui_control_image_name
    workflow["15"]["inputs"]["low_threshold"] = params.canny_low_threshold
    workflow["15"]["inputs"]["high_threshold"] = params.canny_high_threshold
    workflow["16"]["inputs"]["control_net_name"] = params.controlnet_model
    workflow["17"]["inputs"]["strength"] = params.strength
    workflow["17"]["inputs"]["start_percent"] = params.start_percent
    workflow["17"]["inputs"]["end_percent"] = params.end_percent
    if params.preprocessor == "none":
        workflow["17"]["inputs"]["image"] = ["14", 0]
        del workflow["15"]
    elif params.preprocessor == "openpose":
        workflow["15"] = build_pose_preprocess_node(["14", 0])
    elif params.preprocessor == "depth":
        workflow["15"] = build_depth_preprocess_node(["14", 0])

    apply_loras_and_vae(workflow, params.loras, params.vae)
    apply_hires_fix(workflow, params.hires_fix, params.hires_scale, params.hires_denoise)
    apply_face_detailer(workflow, params.face_detailer, params.face_detailer_model, params.face_detailer_denoise)

    return workflow, seed


def build_ipadapter_workflow(
    params: IPAdapterGenerateParams, comfyui_reference_image_name: str
) -> tuple[dict, int]:
    workflow = copy.deepcopy(load_workflow("txt2img"))
    seed = params.seed if params.seed is not None else random.randint(0, 2**32 - 1)

    workflow["4"]["inputs"]["ckpt_name"] = params.checkpoint
    workflow["10"]["inputs"]["sampling"] = params.sampling
    workflow["5"]["inputs"]["width"] = params.width
    workflow["5"]["inputs"]["height"] = params.height
    workflow["6"]["inputs"]["text"] = params.prompt
    workflow["7"]["inputs"]["text"] = params.negative_prompt
    workflow["3"]["inputs"]["seed"] = seed
    workflow["3"]["inputs"]["steps"] = params.steps
    workflow["3"]["inputs"]["cfg"] = params.cfg
    workflow["3"]["inputs"]["sampler_name"] = params.sampler

    apply_loras_and_vae(workflow, params.loras, params.vae)
    apply_ipadapter(
        workflow,
        True,
        comfyui_reference_image_name,
        params.ipadapter_model,
        params.clip_vision_model,
        params.weight,
        params.weight_type,
        params.start_at,
        params.end_at,
    )
    apply_hires_fix(workflow, params.hires_fix, params.hires_scale, params.hires_denoise)
    apply_face_detailer(workflow, params.face_detailer, params.face_detailer_model, params.face_detailer_denoise)

    return workflow, seed
