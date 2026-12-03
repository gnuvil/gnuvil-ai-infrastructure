"""Transparent backgrounds: cut the subject out of a finished image.

Runs skytnt/anime-seg's ISNet (Apache-2.0) as ONNX on the CPU, so ComfyUI and the GPU are not
involved. The model file comes from services/studio/fetch-anime-seg.sh. One cut runs at a time
(about 2 s on the AI VM), and the model is dropped after a few idle minutes because Studio runs
with a 2 GB memory limit.
"""
import asyncio
import os
import threading
from pathlib import Path

import numpy as np
from PIL import Image
from PIL.PngImagePlugin import PngInfo

MODEL_PATH = Path(os.environ.get("STUDIO_BG_MODEL", "/models/studio/isnetis.onnx"))
THREADS = int(os.environ.get("STUDIO_BG_THREADS", "8"))
IDLE_SECONDS = 300
SIZE = 1024  # the model's fixed input size

_lock = threading.Lock()
_session = None
_idle_timer: threading.Timer | None = None


def available() -> bool:
    return MODEL_PATH.is_file()


def _get_session():
    global _session
    if _session is None:
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = THREADS
        opts.inter_op_num_threads = 1
        # without the memory arena one cut peaks near 1 GB instead of 1.7 GB
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        _session = ort.InferenceSession(str(MODEL_PATH), opts, providers=["CPUExecutionProvider"])
    return _session


def _release() -> None:
    global _session
    with _lock:
        _session = None


def _schedule_release() -> None:
    global _idle_timer
    if _idle_timer is not None:
        _idle_timer.cancel()
    _idle_timer = threading.Timer(IDLE_SECONDS, _release)
    _idle_timer.daemon = True
    _idle_timer.start()


def letterbox(image: Image.Image, size: int = SIZE) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """The image fitted into a black size x size square as a (1, 3, size, size) float batch in 0..1,
    plus the (left, top, width, height) box it occupies there."""
    w0, h0 = image.size
    if h0 >= w0:
        h, w = size, max(1, round(size * w0 / h0))
    else:
        h, w = max(1, round(size * h0 / w0)), size
    top, left = (size - h) // 2, (size - w) // 2
    canvas = np.zeros((size, size, 3), dtype=np.float32)
    resized = image.convert("RGB").resize((w, h), Image.BICUBIC)
    canvas[top:top + h, left:left + w] = np.asarray(resized, dtype=np.float32) / 255
    return canvas.transpose(2, 0, 1)[None], (left, top, w, h)


def mask_to_alpha(mask: np.ndarray, box: tuple[int, int, int, int], original_size: tuple[int, int]) -> Image.Image:
    left, top, w, h = box
    crop = np.clip(mask[top:top + h, left:left + w], 0.0, 1.0)
    return Image.fromarray((crop * 255).round().astype(np.uint8), "L").resize(original_size, Image.BILINEAR)


def cut_out(image: Image.Image, run) -> Image.Image:
    """RGBA copy of `image` whose alpha is the subject mask. `run` maps the (1, 3, S, S) batch to a
    (1, 1, S, S) mask in 0..1; it is a parameter so tests need no model."""
    batch, box = letterbox(image)
    mask = np.asarray(run(batch))[0, 0]
    rgba = image.convert("RGBA")
    rgba.putalpha(mask_to_alpha(mask, box, image.size))
    return rgba


def _cut_file(path: Path) -> Path:
    with _lock:
        session = _get_session()
        input_name = session.get_inputs()[0].name
        with Image.open(path) as image:
            info = PngInfo()
            for key, value in getattr(image, "text", {}).items():  # keep ComfyUI's prompt metadata
                info.add_text(key, value)
            result = cut_out(image, lambda batch: session.run(None, {input_name: batch})[0])
        target = path.with_suffix(".png")
        result.save(target, "PNG", pnginfo=info)
        if target != path:
            path.unlink(missing_ok=True)
        _schedule_release()
    return target


async def remove_background(path: Path) -> Path:
    return await asyncio.to_thread(_cut_file, path)
