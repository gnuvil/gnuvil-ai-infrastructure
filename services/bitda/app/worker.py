"""bitda stage plan and the single GPU worker.

Each stage runs as its own subprocess in the Python env that Phase 0 validated for it (envs on the
/bitda data volume), so a stage's VRAM and RAM are fully returned before the next one starts."""

import asyncio
import os
import re
import signal
import time
from pathlib import Path

BITDA = Path(os.environ.get("BITDA_ROOT", "/bitda"))
PIPELINE = Path(os.environ.get("BITDA_PIPELINE", "/opt/bitda/pipeline"))
STATE = Path(os.environ.get("BITDA_STATE", "/data/state"))

QUALITY = {
    # Measured end to end in the service container on the V100 (2026-12-07): standard ~10 min, high ~13 min
    # per character with rigging (each stage loads its model fresh: ~70 s of every GPU stage is loading).
    "standard": {"label": "표준", "steps": 30, "octree": 384, "max_faces": 40000, "chunks": 8000},
    "high": {"label": "고품질", "steps": 50, "octree": 512, "max_faces": 100000, "chunks": 20000},
}
# name: (label, env, workdir, (estimate standard s, estimate high s))
STAGES = {
    "cutout": ("배경 분리", "mva", PIPELINE, (15, 15)),
    "shape": ("형태 빚기", "hy21", BITDA / "repos/Hunyuan3D-2.1", (200, 320)),
    "texture": ("색 입히기", "hy20", BITDA / "repos/Hunyuan3D-2", (215, 230)),
    "rig": ("뼈대 심기", "skt", BITDA / "repos/SkinTokens", (150, 170)),
    "skirt": ("치마 보정", "hy21", PIPELINE, (45, 45)),
    "preview": ("미리보기 렌더", "hy21", PIPELINE, (25, 60)),
}
# Optional drawings of the other sides, in Hunyuan's view order (left = profile with the face toward image left).
EXTRA_VIEWS = ("left", "back", "right")
MULTIVIEW_SHAPE = ("hy20", BITDA / "repos/Hunyuan3D-2", (120, 160))   # Hunyuan3D-2mv (1.1B): 154 s at 50 steps on the V100
LOG_TAIL_BYTES = 6000
PERCENT = re.compile(rb"(\d{1,3})%\|")


def extra_views(job):
    """Tags of the optional side/back drawings this job has, in a fixed order."""
    uploads = job.get("uploads") or {}
    return [tag for tag in EXTRA_VIEWS if tag in uploads]


def plan(options):
    names = ["cutout", "shape", "texture"]
    if options["rig"]:
        names.append("rig")
        if options["skirt_fix"]:
            names.append("skirt")
    names.append("preview")
    return [{"name": name, "label": STAGES[name][0], "status": "pending"} for name in names]


def stage_spec(job, name):
    """(label, env, workdir, estimates): a job with side/back drawings builds its shape with Hunyuan3D-2mv."""
    label, env, workdir, est = STAGES[name]
    if name == "shape" and extra_views(job):
        env, workdir, est = MULTIVIEW_SHAPE
    return label, env, workdir, est


def estimate(job):
    column = 1 if job["options"]["quality"] == "high" else 0
    return sum(stage_spec(job, stage["name"])[3][column] for stage in job["stages"] if stage["status"] in ("pending", "running"))


def outputs(job_dir):
    """Downloadable files, by public name. Missing files are left out."""
    rig = job_dir / "rig"
    rigged = rig / "rigged_skirtfix.glb" if (rig / "rigged_skirtfix.glb").exists() else rig / "rigged.glb"
    textured = job_dir / "texture/textured.glb"
    files = {
        "model.glb": rigged if rigged.exists() else textured,
        "rigged.glb": rigged,
        "textured.glb": textured,
        "shape.glb": job_dir / "shape/shape.glb",
        "input.png": job_dir / "prep/input.png",
        "views.png": job_dir / "texture/views.png",
        "preview.jpg": job_dir / "preview/preview.jpg",
        "preview_detail.jpg": job_dir / "preview/preview_detail.jpg",
    }
    return {name: path for name, path in files.items() if path.is_file()}


def command(job, name, job_dir):
    quality = QUALITY[job["options"]["quality"]]
    seed = str(job["options"]["seed"])
    art = str(job_dir / "prep/input.png")
    views = extra_views(job)
    view_args = [arg for tag in views for arg in (f"--{tag}", str(job_dir / f"prep/{tag}.png"))]
    if name == "cutout":
        args = ["cutout.py", "--image", str(job_dir / job["upload"])]
        args += [arg for tag in views for arg in (f"--{tag}", str(job_dir / job["uploads"][tag]))]
    elif name == "shape":
        script = "hy2mv_shape.py" if views else "hy21_shape.py"
        args = [script, "--image", art, *view_args, "--steps", str(quality["steps"]),
                "--octree", str(min(quality["octree"], 384) if views else quality["octree"]),
                "--max-faces", str(quality["max_faces"]), "--num-chunks", str(quality["chunks"])]
    elif name == "texture":
        args = ["hy20_paint_plus.py", "--image", art, *view_args, "--mesh", str(job_dir / "shape/shape.glb")]
    elif name == "rig":
        args = ["skt_rig.py", "--mesh", str(job_dir / "texture/textured.glb"), "--transfer"]
    elif name == "skirt":
        args = ["rig_fix_skirt.py", "--mesh", str(job_dir / "rig/rigged.glb")]
    elif name == "preview":
        args = ["render_preview.py", "--mesh", str(outputs(job_dir)["model.glb"]), "--name", "preview", "--size", "640"]
        if job["options"]["quality"] == "high":
            args.append("--detail")
    else:
        raise ValueError(name)
    out = {"cutout": "prep", "skirt": "rig"}.get(name, name)
    args += ["--out", str(job_dir / out)]
    if name in ("cutout", "shape", "texture", "rig"):
        args += ["--seed", seed]
    _, env, workdir, _ = stage_spec(job, name)
    return [str(BITDA / "envs" / env / "bin/python"), str(PIPELINE / args[0]), *args[1:]], workdir, env


def stage_env(env):
    venv = BITDA / "envs" / env
    home = STATE / "home"
    home.mkdir(parents=True, exist_ok=True)
    return {
        **{key: value for key, value in os.environ.items() if key.startswith(("NVIDIA_", "CUDA_", "LANG", "LC_", "TZ"))},
        "PATH": f"{venv}/bin:/usr/local/cuda/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "VIRTUAL_ENV": str(venv),
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "TMPDIR": "/tmp",
        "HF_HOME": str(BITDA / "cache/hf"),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "HY3DGEN_MODELS": str(BITDA / "models"),
        "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
        "CUDA_HOME": "/usr/local/cuda",
        "TORCH_CUDA_ARCH_LIST": "7.0",
        "OMP_NUM_THREADS": os.environ.get("BITDA_THREADS", "16"),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


class Worker:
    """Runs queued jobs one at a time. Never starts a job while the service is drained."""

    def __init__(self, store, lifecycle_gate):
        self.store = store
        self.drained = lifecycle_gate          # callable -> bool
        self.current = None                    # job id while a job runs
        self.process = None
        self.stopping = False
        self._wake = asyncio.Event()
        self._task = None

    def wake(self):
        self._wake.set()

    def start(self):
        self._task = asyncio.create_task(self._loop())

    async def _loop(self):
        while not self.stopping:
            job = None if self.drained() else next(iter(self.store.queued()), None)
            if job is None:
                self._wake.clear()
                await self._wake.wait()
                continue
            await self.run_job(job)

    async def run_job(self, job):
        job_dir = self.store.path(job["id"])
        self.current = job["id"]
        job.update(status="running", message="", started_at=job.get("started_at") or int(time.time()))
        job.pop("cancel", None)
        self.store.save(job)
        try:
            for stage in job["stages"]:
                if stage["status"] in ("done", "skipped"):
                    continue
                ok = await self.run_stage(job, stage, job_dir)
                if self.stopping:
                    return
                if job.get("cancel"):
                    stage["status"] = "pending"
                    job.update(status="canceled", message="취소했습니다.", finished_at=int(time.time()))
                    return
                if not ok:
                    stage["status"] = "failed"
                    job.update(status="failed", finished_at=int(time.time()),
                               message=job.get("message") or f"{stage['label']} 단계에서 실패했습니다. 로그를 확인하세요.")
                    return
                stage["status"] = "done"
                self.store.save(job)
            (job_dir / "shape/shape_raw.glb").unlink(missing_ok=True)   # 20 MB pre-cleanup mesh, never served
            job.update(status="done", message="", finished_at=int(time.time()))
        finally:
            self.process = None
            self.current = None
            if job["id"] in self.store.jobs:
                self.store.save(job)

    async def run_stage(self, job, stage, job_dir):
        argv, workdir, env = command(job, stage["name"], job_dir)
        (job_dir / "logs").mkdir(exist_ok=True)
        stage.update(status="running", started_at=int(time.time()), progress=None)
        stage.pop("sec", None)
        self.store.save(job)
        started = time.monotonic()
        column = 1 if job["options"]["quality"] == "high" else 0
        limit = 3 * stage_spec(job, stage["name"])[3][column] + 600
        with open(job_dir / "logs" / f"{stage['name']}.log", "wb") as log:
            log.write(("$ " + " ".join(argv) + "\n").encode())
            log.flush()
            self.process = await asyncio.create_subprocess_exec(
                *argv, cwd=str(workdir), env=stage_env(env), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
            try:
                await asyncio.wait_for(self._pump(self.process, log, job, stage), timeout=limit)
                code = await self.process.wait()
            except asyncio.TimeoutError:
                job["message"] = f"{stage['label']} 단계가 제한 시간({limit // 60}분)을 넘었습니다."
                await self.kill()
                code = -1
        stage["sec"] = round(time.monotonic() - started, 1)
        stage["progress"] = None
        return code == 0

    async def _pump(self, process, log, job, stage):
        last_save = 0.0
        while True:
            chunk = await process.stdout.read(65536)
            if not chunk:
                return
            log.write(chunk)
            log.flush()
            found = PERCENT.findall(chunk)
            if found:
                stage["progress"] = min(100, int(found[-1]))
            for line in chunk.split(b"\n"):
                if line.startswith(b"BITDA ") and b'"stage": "error"' in line:
                    job["message"] = line[6:].decode("utf-8", "replace")[:300]
            now = time.monotonic()
            if found and now - last_save > 2:
                last_save = now
                self.store.save(job)

    async def kill(self):
        process = self.process
        if process is None or process.returncode is not None:
            return
        for sig, wait in ((signal.SIGTERM, 15), (signal.SIGKILL, 10)):
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(process.wait(), timeout=wait)
                return
            except asyncio.TimeoutError:
                continue

    async def cancel(self, job):
        job["cancel"] = True
        if job["status"] == "queued":
            job.update(status="canceled", message="취소했습니다.", finished_at=int(time.time()))
            self.store.save(job)
        elif self.current == job["id"]:
            await self.kill()

    async def shutdown(self):
        """Container stop: end the running stage now; its owner can resume from that stage later."""
        self.stopping = True
        self._wake.set()
        job = self.store.jobs.get(self.current) if self.current else None
        await self.kill()
        if job is not None:
            for stage in job["stages"]:
                if stage["status"] == "running":
                    stage["status"] = "pending"
            job.update(status="interrupted", message="GPU 사용권이 끝나 중단됐습니다. 이어하기로 남은 단계부터 계속합니다.")
            self.store.save(job)
        if self._task is not None:
            self._task.cancel()


def log_tail(job_dir, job):
    """Last lines of the stage that is running or failed (or the last one that ran)."""
    names = [stage["name"] for stage in job["stages"] if stage["status"] in ("running", "failed")]
    if not names:
        names = [stage["name"] for stage in job["stages"] if stage["status"] == "done"][-1:]
    if not names:
        return ""
    path = job_dir / "logs" / f"{names[0]}.log"
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - LOG_TAIL_BYTES))
            data = handle.read()
    except OSError:
        return ""
    lines = [line.rsplit(b"\r", 1)[-1] for line in data.split(b"\n")]
    return b"\n".join(lines[-40:]).decode("utf-8", "replace")
