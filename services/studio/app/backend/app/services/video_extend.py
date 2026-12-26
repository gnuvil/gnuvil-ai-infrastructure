"""Longer videos by chaining: the last frame of a finished clip starts the next clip and the clips are joined.

Each extra segment costs a full generation (~9 min on an RTX 3060), and small identity/colour drift can
accumulate from segment to segment, so the number of segments is capped by the caller.
"""
import asyncio
import io
import re
import shutil
import tempfile
from pathlib import Path
from typing import Optional

from PIL import Image, ImageStat

from app.core.config import OUTPUTS_DIR

FFMPEG = shutil.which("ffmpeg")
# The Studio container allows 128 processes/threads. ffmpeg starts about one decoder thread per CPU core for
# every input (20 on the AI VM) plus the x264 threads, so joining 5 clips failed with "Error while opening
# encoder". Fixed counts keep any join well under the limit.
DECODE_THREADS = "2"
ENCODE_THREADS = "8"


def _input(path: Path) -> list[str]:
    return ["-threads", DECODE_THREADS, "-i", str(path)]


class FfmpegMissingError(RuntimeError):
    pass


def require_ffmpeg() -> str:
    if not FFMPEG:
        raise FfmpegMissingError("ffmpeg를 찾을 수 없습니다. 이어 붙이기(여러 구간)에는 ffmpeg가 필요합니다 (PATH에 추가하세요).")
    return FFMPEG


async def _run(*args: str) -> None:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 실패: {err.decode(errors='ignore')[-400:]}")


async def extract_first_frame(video: Path) -> bytes:
    ffmpeg = require_ffmpeg()
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "first.png"
        await _run(ffmpeg, "-v", "error", "-y", *_input(video), "-frames:v", "1", str(out))
        return out.read_bytes()


def match_colors(frame: bytes, reference: bytes, strength: float = 0.8) -> bytes:
    """Pulls a frame's per-channel mean and contrast toward the reference image (the chain's start image).

    Each chained segment starts from the previous clip's last frame, so colour drift compounds: in a
    5-segment test silver hair turned dark and the palette got heavier. Matching the next start frame back
    to the original keeps the palette anchored. Contrast changes are limited to 0.5-2x, and strength < 1
    leaves room for real lighting changes in the scene.
    """
    with Image.open(io.BytesIO(frame)) as f_img, Image.open(io.BytesIO(reference)) as r_img:
        f_img = f_img.convert("RGB")
        fs, rs = ImageStat.Stat(f_img), ImageStat.Stat(r_img.convert("RGB"))
        table: list[int] = []
        for c in range(3):
            scale = rs.stddev[c] / fs.stddev[c] if fs.stddev[c] > 1e-3 else 1.0
            scale = min(2.0, max(0.5, scale))
            for v in range(256):
                target = (v - fs.mean[c]) * scale + rs.mean[c]
                table.append(int(round(min(255.0, max(0.0, v + strength * (target - v))))))
        out = io.BytesIO()
        f_img.point(table).save(out, "PNG")
        return out.getvalue()


async def extract_last_frame(video: Path) -> bytes:
    ffmpeg = require_ffmpeg()
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "last.png"
        await _run(ffmpeg, "-v", "error", "-y", "-sseof", "-0.2", *_input(video), "-update", "1", "-q:v", "1", str(out))
        return out.read_bytes()


def parse_ffmpeg_video_info(stderr: str) -> Optional[dict]:
    """Width, height (as displayed: phone clips stored sideways with a 90-degree rotation are swapped),
    fps and duration of the first video stream from `ffmpeg -i` output; None when there is no video stream.
    Used directly and as a fallback when ffprobe is unavailable."""
    stream = re.search(r"Stream #[^\n]*?Video:[^\n]*?\b(\d{2,5})x(\d{2,5})\b", stderr)
    if not stream:
        return None
    width, height = int(stream.group(1)), int(stream.group(2))
    if re.search(r"rotation of -?(?:90|270)\.|rotate\s*:\s*-?(?:90|270)\b", stderr):
        width, height = height, width
    fps = re.search(r"(\d+(?:\.\d+)?) fps", stderr)
    duration = re.search(r"Duration: (\d+):(\d{2}):(\d{2}(?:\.\d+)?)", stderr)
    seconds = None
    if duration:
        seconds = int(duration.group(1)) * 3600 + int(duration.group(2)) * 60 + float(duration.group(3))
    codec = re.search(r"Video: (\w+)", stderr)
    return {
        "width": width,
        "height": height,
        "fps": float(fps.group(1)) if fps else None,
        "duration": seconds,
        "codec": codec.group(1).lower() if codec else None,
    }


async def read_video_info(path: Path) -> Optional[dict]:
    ffmpeg = require_ffmpeg()
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-nostdin", "-i", str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    _, err = await proc.communicate()  # exits 1 ("no output file"), the stream list is still printed
    return parse_ffmpeg_video_info(err.decode(errors="ignore"))


def control_video_args(
    src: Path, out: Path, *, start: float, fps: float, width: int, height: int, max_frames: int, gif: bool = False
) -> list[str]:
    """ffmpeg arguments that cut a reference clip down to what a Fun Control job reads: `max_frames` frames
    from `start` seconds at the clip's fps, scaled to cover width x height and centre-cropped (the way
    Wan22FunControlToVideo would crop it), no audio. ComfyUI decodes the whole file into RAM as float frames,
    so a long phone video must never reach it as it is. `-progress` reports the real frame count.

    A GIF is usually a short loop (a game idle animation is often under a second), so it repeats until the
    clip is full, and its transparent pixels are put on white instead of turning black in yuv420p."""
    fit = (
        f"fps={fps:g},scale={width}:{height}:force_original_aspect_ratio=increase:flags=bicubic,"
        f"crop={width}:{height},setsar=1"
    )
    if gif:
        video = ["-filter_complex", f"color=white:s={width}x{height}:r={fps:g}[bg];[0:v]{fit}[fg];[bg][fg]overlay=shortest=1"]
        loop = ["-stream_loop", "-1"]
    else:
        video, loop = ["-vf", fit], []
    return [
        "-hide_banner", "-nostdin", "-nostats", "-y", *loop, "-ss", f"{max(0.0, start):g}", *_input(src),
        "-an", "-sn", "-dn", *video, "-frames:v", str(max_frames),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "15", "-pix_fmt", "yuv420p", "-threads", ENCODE_THREADS,
        "-progress", "pipe:1", str(out),
    ]


def parse_progress_frames(progress: str) -> int:
    found = re.findall(r"^frame=(\d+)", progress, re.MULTILINE)
    return int(found[-1]) if found else 0


async def prepare_control_video(src: Path, out: Path, **kwargs) -> int:
    """Writes the trimmed reference clip to `out` and returns how many frames it has."""
    ffmpeg = require_ffmpeg()
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, *control_video_args(src, out, **kwargs), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 실패: {err.decode(errors='ignore')[-400:]}")
    return parse_progress_frames(stdout.decode(errors="ignore"))


GIF_MODES = ("loop", "pingpong")


def gif_args(src: Path, out: Path, *, mode: str, width: int, fps: float) -> list[str]:
    """ffmpeg arguments for a looping GIF with its own palette (diff-weighted so moving parts get the colours).
    "pingpong" plays the clip forwards and then backwards, which loops without a jump for clips whose start
    and end do not match (the reversed half drops its first frame so the turn has no doubled frame)."""
    base = f"fps={fps:g},scale={width}:-2:flags=lanczos"
    palette = "split[x][y];[x]palettegen=stats_mode=diff[p];[y][p]paletteuse=dither=bayer:bayer_scale=4"
    if mode == "pingpong":
        graph = f"[0:v]{base},split[a][b];[b]reverse,trim=start_frame=1,setpts=PTS-STARTPTS[r];[a][r]concat=n=2:v=1:a=0,{palette}"
    else:
        graph = f"[0:v]{base},{palette}"
    return ["-v", "error", "-y", *_input(src), "-filter_complex", graph, "-loop", "0", str(out)]


async def make_gif(src: Path, *, mode: str = "loop", width: int = 480, fps: float = 15.0) -> bytes:
    ffmpeg = require_ffmpeg()
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "clip.gif"
        await _run(ffmpeg, *gif_args(src, out, mode=mode, width=width, fps=fps))
        return out.read_bytes()


def side_by_side_args(left: Path, right: Path, out: Path, *, height: int, fmt: str, fps: float = 12.0) -> list[str]:
    """The reference clip and the result next to each other at the same height, as a looping GIF or an mp4."""
    graph = (
        f"[0:v]scale=-2:{height}:flags=lanczos,setsar=1[a];[1:v]scale=-2:{height}:flags=lanczos,setsar=1[b];"
        "[a][b]hstack=inputs=2:shortest=1"
    )
    if fmt == "gif":
        graph += f",fps={fps:g},split[x][y];[x]palettegen=stats_mode=diff[p];[y][p]paletteuse=dither=bayer:bayer_scale=4"
        tail = ["-loop", "0"]
    else:
        graph += ",pad=ceil(iw/2)*2:ceil(ih/2)*2"
        tail = ["-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-threads", ENCODE_THREADS, "-movflags", "+faststart"]
    return ["-v", "error", "-y", *_input(left), *_input(right), "-filter_complex", graph, "-an", *tail, str(out)]


async def make_side_by_side(left: Path, right: Path, *, height: int = 360, fmt: str = "gif") -> bytes:
    ffmpeg = require_ffmpeg()
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / f"compare.{fmt}"
        await _run(ffmpeg, *side_by_side_args(left, right, out, height=height, fmt=fmt))
        return out.read_bytes()


async def join_segments(segments: list[Path], name: str) -> Path:
    """Concatenate clips, dropping the first frame of every later clip (it repeats the previous clip's last frame)."""
    ffmpeg = require_ffmpeg()
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    out = OUTPUTS_DIR / f"{name}_ext.mp4"
    inputs: list[str] = []
    parts = []
    for i, seg in enumerate(segments):
        inputs += _input(seg)
        parts.append(f"[{i}:v]setpts=PTS-STARTPTS[v{i}]" if i == 0 else f"[{i}:v]trim=start_frame=1,setpts=PTS-STARTPTS[v{i}]")
    chain = "".join(f"[v{i}]" for i in range(len(segments)))
    graph = ";".join(parts) + f";{chain}concat=n={len(segments)}:v=1:a=0[out]"
    await _run(ffmpeg, "-v", "error", "-y", *inputs, "-filter_complex", graph, "-map", "[out]",
               "-c:v", "libx264", "-crf", "17", "-pix_fmt", "yuv420p", "-threads", ENCODE_THREADS, str(out))
    return out


def _parse_frame_rate(value: object) -> Optional[float]:
    """ffprobe's r_frame_rate ("24/1", "0/0" for broken streams) as a positive fps, else None."""
    try:
        num, _, den = str(value).partition("/")
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return None
    return fps if fps > 0 else None


async def probe_video(path: Path) -> dict:
    """Width, height, fps and duration of a clip (uses ffprobe when available, else falls back to ffmpeg -i)."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        proc = await asyncio.create_subprocess_exec(
            ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height,r_frame_rate,duration",
            "-of", "json", str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"영상을 읽을 수 없습니다: {path.name}")
        import json

        streams = json.loads(out).get("streams") or []
        if not streams:
            raise RuntimeError(f"영상 스트림을 찾을 수 없습니다: {path.name}")
        st = streams[0]
        fps = _parse_frame_rate(st.get("r_frame_rate"))
        if fps is not None:
            return {"width": int(st["width"]), "height": int(st["height"]), "fps": fps, "duration": float(st.get("duration") or 0)}
        # ffprobe reported no usable frame rate (e.g. "0/0"): fall through to ffmpeg's own stream summary.

    info = await read_video_info(path)
    if not info or not info.get("fps"):
        raise RuntimeError(f"영상을 읽을 수 없습니다: {path.name}")
    return {
        "width": int(info["width"]),
        "height": int(info["height"]),
        "fps": float(info["fps"]),
        "duration": float(info.get("duration") or 0),
    }


async def join_scenes(clips: list[Path], transition: str, name: str, fade_seconds: float = 0.5) -> Path:
    """Joins different scenes into one video. transition: "cut" (default) or "fade" (cross-fade).

    Every clip is scaled/padded to the first clip's size and converted to the highest frame rate so mixed
    16/24/32 fps clips line up.
    """
    ffmpeg = require_ffmpeg()
    if not clips:
        raise ValueError("합칠 영상이 없습니다.")
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    infos = [await probe_video(c) for c in clips]
    width, height = infos[0]["width"], infos[0]["height"]
    fps = max(i["fps"] for i in infos)

    inputs: list[str] = []
    prep = []
    for i, clip in enumerate(clips):
        inputs += _input(clip)
        prep.append(
            f"[{i}:v]fps={fps},scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,setpts=PTS-STARTPTS[v{i}]"
        )

    if len(clips) == 1:
        graph = ";".join(prep) + ";[v0]null[out]"
    elif transition == "fade":
        fade = min(fade_seconds, min(i["duration"] for i in infos) / 2)
        parts = list(prep)
        prev, elapsed = "v0", infos[0]["duration"]
        for i in range(1, len(clips)):
            out_label = f"x{i}" if i < len(clips) - 1 else "out"
            parts.append(f"[{prev}][v{i}]xfade=transition=fade:duration={fade:.3f}:offset={elapsed - fade:.3f}[{out_label}]")
            prev, elapsed = out_label, elapsed + infos[i]["duration"] - fade
        graph = ";".join(parts)
    else:
        chain = "".join(f"[v{i}]" for i in range(len(clips)))
        graph = ";".join(prep) + f";{chain}concat=n={len(clips)}:v=1:a=0[out]"

    out = OUTPUTS_DIR / f"{name}.mp4"
    await _run(ffmpeg, "-v", "error", "-y", *inputs, "-filter_complex", graph, "-map", "[out]",
               "-c:v", "libx264", "-crf", "17", "-pix_fmt", "yuv420p", "-r", f"{fps}", "-threads", ENCODE_THREADS,
               str(out))
    return out
