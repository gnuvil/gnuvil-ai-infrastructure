import json
import time
import uuid
import asyncio
import aiohttp
from identity import read_identity_token

from app.core.config import COMFYUI_BASE_URL
from app.services import lifecycle


COMFYUI_OFF_MESSAGE = "ComfyUI가 꺼져 있습니다. 포털에서 ComfyUI를 켠 뒤 다시 시도하세요."
COMFYUI_STOPPING_MESSAGE = "ComfyUI가 종료(전환) 중이라 새 작업을 받지 않습니다. 다시 켜진 뒤 시도하세요."
COMFY_IDENTITY_TOKEN = read_identity_token("/run/gnuvil-identity/comfy-token")


class ComfyUIUnavailableError(Exception):
    pass


class ComfyUIClient:
    # A busy ComfyUI (SeedVR2 VAE decode, SAM 3 tracking, a docker build on the host) can take longer than the
    # 3 s check to answer /system_stats. Those timeouts made Studio report "ComfyUI off" and refuse or fail jobs
    # (a queued edit failed that way on 2026-12-18). A refused connection still means off at once; a slow answer
    # from a ComfyUI that answered within BUSY_GRACE seconds counts as busy, not off.
    STATS_TIMEOUT = aiohttp.ClientTimeout(total=8, sock_connect=3)
    BUSY_GRACE = 120.0

    def __init__(self, base_url: str = COMFYUI_BASE_URL):
        self.base_url = base_url
        self._last_ok = 0.0
        self._last_stats: dict | None = None

    def _recently_ok(self) -> bool:
        return self._last_ok > 0 and time.monotonic() - self._last_ok < self.BUSY_GRACE

    async def _stats(self) -> dict | None:
        """/system_stats; None when ComfyUI is off. Raises asyncio.TimeoutError when it is up but slow."""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{self.base_url}/system_stats", timeout=self.STATS_TIMEOUT) as resp:
                    if resp.status != 200:
                        return None
                    stats = await resp.json()
        except aiohttp.ClientConnectorError:
            return None
        except asyncio.TimeoutError:  # includes aiohttp's ServerTimeoutError
            raise
        except (aiohttp.ClientError, ValueError):
            return None
        self._last_ok = time.monotonic()
        self._last_stats = stats if isinstance(stats, dict) else {}
        return self._last_stats

    async def is_available(self) -> bool:
        try:
            return await self._stats() is not None
        except asyncio.TimeoutError:
            return self._recently_ok()

    async def get_system_stats(self) -> dict | None:
        """ComfyUI's /system_stats (device name and VRAM), or None when ComfyUI is not running. While ComfyUI is
        too busy to answer, the last answer is returned with "busy": True."""
        try:
            return await self._stats()
        except asyncio.TimeoutError:
            if self._recently_ok() and self._last_stats is not None:
                return {**self._last_stats, "busy": True}
            return None

    async def get_object_info(self) -> dict:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{self.base_url}/object_info") as resp:
                if resp.status != 200:
                    raise ComfyUIUnavailableError(f"ComfyUI /object_info returned {resp.status}")
                return await resp.json()

    async def get_checkpoints(self) -> list[str]:
        info = await self.get_object_info()
        try:
            return info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0]
        except (KeyError, IndexError):
            return []

    async def get_loras(self) -> list[str]:
        info = await self.get_object_info()
        try:
            return info["LoraLoader"]["input"]["required"]["lora_name"][0]
        except (KeyError, IndexError):
            return []

    async def get_vaes(self) -> list[str]:
        info = await self.get_object_info()
        try:
            return info["VAELoader"]["input"]["required"]["vae_name"][0]
        except (KeyError, IndexError):
            return []

    async def get_unets(self) -> list[str]:
        info = await self.get_object_info()
        try:
            return info["UNETLoader"]["input"]["required"]["unet_name"][0]
        except (KeyError, IndexError):
            return []

    async def get_upscale_models(self) -> list[str]:
        """Files in ComfyUI's models/upscale_models (ESRGAN-style image upscalers)."""
        info = await self.get_object_info()
        try:
            spec = info["UpscaleModelLoader"]["input"]["required"]["model_name"]
        except (KeyError, TypeError):
            return []
        # older ComfyUI lists combo options directly, newer ones as ["COMBO", {"options": [...]}]
        if spec and isinstance(spec[0], list):
            return list(spec[0])
        if len(spec) > 1 and isinstance(spec[1], dict):
            return list(spec[1].get("options", []))
        return []

    async def get_interpolation_models(self) -> list[str]:
        info = await self.get_object_info()
        try:
            spec = info["FrameInterpolationModelLoader"]["input"]["required"]["model_name"]
            return list(spec[1].get("options", []))
        except (KeyError, IndexError, AttributeError):
            return []

    async def get_gguf_unets(self) -> list[str]:
        info = await self.get_object_info()
        try:
            return info["UnetLoaderGGUF"]["input"]["required"]["unet_name"][0]
        except (KeyError, IndexError):
            return []

    async def get_gguf_text_encoders(self) -> list[str]:
        """GGUF text encoders (ComfyUI-GGUF's CLIP loader also lists safetensors; only .gguf are returned)."""
        info = await self.get_object_info()
        try:
            names = info["CLIPLoaderGGUF"]["input"]["required"]["clip_name"][0]
        except (KeyError, IndexError):
            return []
        return [n for n in names if n.lower().endswith(".gguf")]

    async def get_text_encoders(self) -> list[str]:
        info = await self.get_object_info()
        try:
            return info["CLIPLoader"]["input"]["required"]["clip_name"][0]
        except (KeyError, IndexError):
            return []

    async def get_controlnets(self) -> list[str]:
        info = await self.get_object_info()
        try:
            return info["ControlNetLoader"]["input"]["required"]["control_net_name"][0]
        except (KeyError, IndexError):
            return []

    async def get_ipadapters(self) -> list[str]:
        info = await self.get_object_info()
        try:
            return info["IPAdapterModelLoader"]["input"]["required"]["ipadapter_file"][0]
        except (KeyError, IndexError):
            return []

    async def get_clip_visions(self) -> list[str]:
        info = await self.get_object_info()
        try:
            return info["CLIPVisionLoader"]["input"]["required"]["clip_name"][0]
        except (KeyError, IndexError):
            return []

    async def get_bbox_detectors(self) -> list[str]:
        info = await self.get_object_info()
        try:
            return info["UltralyticsDetectorProvider"]["input"]["required"]["model_name"][0]
        except (KeyError, IndexError):
            return []

    async def queue_prompt(self, workflow: dict, client_id: str) -> str:
        payload = {"prompt": workflow, "client_id": client_id}
        actor = lifecycle.CURRENT_ACTOR.get()
        headers = {}
        if len(COMFY_IDENTITY_TOKEN) >= 32:
            # The token tells ComfyUI the job comes from Studio (it refuses prompts from anywhere else),
            # so it goes with every job, including ones with no signed-in person.
            headers["X-Identity-Token"] = COMFY_IDENTITY_TOKEN
            if actor:
                headers.update({"X-Authentik-Uid": actor["uid"], "X-Authentik-Name": actor["name"],
                                "X-Authentik-Username": actor["username"]})
        async with aiohttp.ClientSession() as session:
            try:
                async with session.post(f"{self.base_url}/prompt", json=payload, headers=headers) as resp:
                    body = await resp.json(content_type=None)
                    if resp.status != 200:
                        error = body.get("error", body) if isinstance(body, dict) else body
                        if isinstance(error, dict) and error.get("type") == "service_stopping":
                            # gnuvil_lifecycle blocks new prompts while the server is stopping ComfyUI
                            raise ComfyUIUnavailableError(COMFYUI_STOPPING_MESSAGE)
                        raise ComfyUIUnavailableError(error)
                    return body["prompt_id"]
            except aiohttp.ClientConnectionError as e:
                raise ComfyUIUnavailableError(COMFYUI_OFF_MESSAGE) from e

    HISTORY_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=30)
    IMAGE_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=60)

    async def get_history(self, prompt_id: str) -> dict:
        async with aiohttp.ClientSession(timeout=self.HISTORY_TIMEOUT) as session:
            async with session.get(f"{self.base_url}/history/{prompt_id}") as resp:
                return await resp.json()

    async def get_image_bytes(self, filename: str, subfolder: str, folder_type: str) -> bytes:
        params = {"filename": filename, "subfolder": subfolder, "type": folder_type}
        async with aiohttp.ClientSession(timeout=self.IMAGE_TIMEOUT) as session:
            async with session.get(f"{self.base_url}/view", params=params) as resp:
                return await resp.read()

    async def upload_image(self, filename: str, content: bytes, overwrite: bool = True) -> dict:
        form = aiohttp.FormData()
        form.add_field("image", content, filename=filename, content_type="application/octet-stream")
        form.add_field("overwrite", "true" if overwrite else "false")
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{self.base_url}/upload/image", data=form) as resp:
                if resp.status != 200:
                    raise ComfyUIUnavailableError(f"ComfyUI 이미지 업로드 실패 ({resp.status})")
                return await resp.json()

    async def free_memory(self) -> bool:
        payload = {"unload_models": True, "free_memory": True}
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(f"{self.base_url}/free", json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    return resp.status == 200
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False

    async def cancel_prompt(self, prompt_id: str) -> None:
        """Removes one prompt from ComfyUI's waiting queue and interrupts it if it is running.
        Targeted by prompt id, so other people's ComfyUI jobs are left alone."""
        try:
            async with aiohttp.ClientSession() as session:
                await session.post(f"{self.base_url}/queue", json={"delete": [prompt_id]}, timeout=aiohttp.ClientTimeout(total=5))
                await session.post(f"{self.base_url}/interrupt", json={"prompt_id": prompt_id}, timeout=aiohttp.ClientTimeout(total=5))
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass

    async def stop_all(self) -> None:
        """Clears ComfyUI's waiting queue and interrupts whatever is running, including jobs sent
        to ComfyUI directly rather than through Studio. Operator-only (GPU unload with stop_jobs)."""
        try:
            async with aiohttp.ClientSession() as session:
                await session.post(f"{self.base_url}/queue", json={"clear": True}, timeout=aiohttp.ClientTimeout(total=5))
                await session.post(f"{self.base_url}/interrupt", json={}, timeout=aiohttp.ClientTimeout(total=5))
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass

    async def get_queue_counts(self) -> dict | None:
        """How many prompts ComfyUI is running and holding (every sender), or None when unreachable."""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{self.base_url}/queue", timeout=aiohttp.ClientTimeout(total=3)) as resp:
                    q = await resp.json()
            return {"running": len(q.get("queue_running", [])), "pending": len(q.get("queue_pending", []))}
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

    async def prompt_active(self, prompt_id: str) -> bool:
        """True while the prompt is running or waiting in ComfyUI (True when unsure)."""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{self.base_url}/queue", timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    q = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return True
        return any(item[1] == prompt_id for item in q.get("queue_running", []) + q.get("queue_pending", []))

    async def interrupt(self):
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{self.base_url}/interrupt") as resp:
                return resp.status == 200

    @staticmethod
    def new_client_id() -> str:
        return str(uuid.uuid4())


comfyui_client = ComfyUIClient()
