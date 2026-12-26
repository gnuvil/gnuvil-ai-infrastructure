"""Studio's motion-from-a-reference-video mode (Wan 2.2 Fun 5B Control): model choice, graph and endpoint."""
import asyncio
import io
import sys
import tempfile
from pathlib import Path
from unittest import mock
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from fastapi import HTTPException
    from app.api import video
    from app.services import uploads, video_extend
    from PIL import Image
    from app.services.workflow_service import (
        apply_interpolation,
        build_video_animate_workflow,
        build_video_control_workflow,
        build_video_scail_workflow,
    )
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    HTTPException = video = uploads = video_extend = Image = None
    apply_interpolation = build_video_animate_workflow = None
    build_video_control_workflow = build_video_scail_workflow = None

Q8 = "Wan2.2-TI2V-5B-Q8_0.gguf"
FUN = "Wan2.2-Fun-5B-Control-Q8_0.gguf"  # has "wan" and "5b" and sorts before the TI2V model
FUN_BF16 = "wan2.2_fun_control_5B_bf16.safetensors"
CAMERA = "Wan2.2-Fun-5B-Control-Camera-Q8_0.gguf"
TE = "umt5-xxl-encoder-Q5_K_M.gguf"
HQ = ["Wan2.2-I2V-A14B-HighNoise-Q4_K_S.gguf", "Wan2.2-I2V-A14B-LowNoise-Q4_K_S.gguf"]
LIGHTNING = ["wan22_i2v_lightning_high_noise.safetensors", "wan22_i2v_lightning_low_noise.safetensors"]
ANIMATE = "Wan2.2-Animate-14B-Q4_K_S.gguf"
DISTILL = "lightx2v_I2V_14B_480p_cfg_step_distill_rank64_bf16.safetensors"
VISION = "clip_vision_h.safetensors"
SCAIL = "SCAIL-2-Q4_K_M.gguf"
DPO = "wan2.1_SCAIL_2_DPO_lora_bf16.safetensors"
SAM = "sam3.1_multiplex_fp16.safetensors"
CKPTS = ["Illustrious-XL-v2.0.safetensors", "NoobAI-XL-Vpred-v1.0.safetensors", SAM]


@unittest.skipIf(video is None, "requires Studio dependencies")
class VideoPromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_form_enforces_both_prompt_limits_before_logging(self):
        try:
            import httpx
        except ImportError:
            self.skipTest("requires httpx for ASGI requests")
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(video.router, prefix="/api")
        result = {"generation_id": 1, "prompt_id": "", "status": "queued"}
        with mock.patch.object(video, "create_video_job", return_value=result) as create, \
                mock.patch.object(video, "log_generation_request") as log:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                data = {"prompt": "가" * 8000, "negative_prompt": "x" * 8000}
                for field in data:
                    with self.subTest(field=field):
                        response = await client.post("/api/video_generate", data={**data, field: data[field] + "x"})
                        self.assertEqual(response.status_code, 422)
                        self.assertEqual(response.json()["detail"][0]["loc"][-1], field)
                create.assert_not_awaited()
                log.assert_not_called()
                response = await client.post("/api/video_generate", data=data)
                self.assertEqual(response.status_code, 200)
                create.assert_awaited_once()


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class ControlModelChoiceTests(unittest.TestCase):
    def test_fun_models_are_never_the_fast_model(self):
        models, _ = video.fast_model_choices([FUN, CAMERA, Q8], [FUN_BF16], [TE], [])
        self.assertEqual(models, [Q8])
        self.assertEqual(video.pick_fast_models([FUN, Q8], [FUN_BF16], [TE], []), (Q8, TE))

    def test_control_model_is_found_but_not_the_camera_one(self):
        self.assertEqual(video.pick_control_model([CAMERA, FUN, Q8], []), FUN)
        self.assertEqual(video.pick_control_model([Q8], [FUN_BF16]), FUN_BF16)
        self.assertIsNone(video.pick_control_model([CAMERA, Q8], []))

    def test_variants_are_recognised_by_name(self):
        for name in (FUN, FUN_BF16, CAMERA, "Wan2.2-VACE-Fun-A14B-high-noise-Q4_K_S.gguf", "Wan2.2-Animate-14B-Q4.gguf"):
            self.assertTrue(video.is_wan_variant(name), name)
        for name in (Q8, *HQ, "wan2.2_ti2v_5B_fp16.safetensors"):
            self.assertFalse(video.is_wan_variant(name), name)

    def test_models_endpoint_reports_control(self):
        client = video.comfyui_client
        with mock.patch.multiple(
            client,
            is_available=mock.AsyncMock(return_value=True),
            get_unets=mock.AsyncMock(return_value=[]),
            get_gguf_unets=mock.AsyncMock(return_value=[FUN, Q8]),
            get_text_encoders=mock.AsyncMock(return_value=[]),
            get_gguf_text_encoders=mock.AsyncMock(return_value=[TE]),
            get_vaes=mock.AsyncMock(return_value=["wan2.2_vae.safetensors"]),
            get_loras=mock.AsyncMock(return_value=[]),
            get_clip_visions=mock.AsyncMock(return_value=[]),
            get_checkpoints=mock.AsyncMock(return_value=[]),
            get_interpolation_models=mock.AsyncMock(return_value=[]),
        ):
            result = asyncio.run(video.video_models())
        self.assertFalse(result["animate_available"])
        self.assertFalse(result["scail_available"])
        self.assertTrue(result["control_available"])
        self.assertEqual(result["control_model"], FUN)
        self.assertEqual(result["models"], [Q8])


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class ControlWorkflowTests(unittest.TestCase):
    def build(self, control_type="pose", image_name="start.png"):
        workflow, _ = build_video_control_workflow(
            prompt="dance", negative_prompt="blurry", unet=FUN, text_encoder=TE, vae="wan2.2_vae.safetensors",
            width=480, height=704, length=49, steps=20, cfg=5.0, seed=7, fps=24.0,
            control_video_name="control_ref.mp4", control_type=control_type, image_name=image_name,
        )
        return workflow

    def test_pose_graph_follows_the_reference_video(self):
        wf = self.build()
        self.assertEqual(wf["4"]["class_type"], "UnetLoaderGGUF")
        self.assertEqual(wf["4"]["inputs"]["unet_name"], FUN)
        self.assertEqual(wf["15"], {"class_type": "LoadVideo", "inputs": {"file": "control_ref.mp4"}})
        self.assertEqual(wf["16"]["class_type"], "GetVideoComponents")
        self.assertEqual(wf["17"]["class_type"], "DWPreprocessor")
        self.assertEqual(wf["17"]["inputs"]["image"], ["16", 0])
        self.assertEqual(wf["17"]["inputs"]["resolution"], 512)
        self.assertEqual(wf["17"]["inputs"]["scale_stick_for_xinsr_cn"], "disable")
        latent = wf["14"]
        self.assertEqual(latent["class_type"], "Wan22FunControlToVideo")
        self.assertEqual(latent["inputs"]["control_video"], ["17", 0])
        self.assertEqual(latent["inputs"]["ref_image"], ["12", 0])
        self.assertNotIn("start_image", latent["inputs"])
        self.assertEqual((latent["inputs"]["width"], latent["inputs"]["height"], latent["inputs"]["length"]), (480, 704, 49))
        sampler = wf["3"]["inputs"]
        self.assertEqual((sampler["positive"], sampler["negative"], sampler["latent_image"]), (["14", 0], ["14", 1], ["14", 2]))
        self.assertEqual((sampler["steps"], sampler["cfg"], sampler["sampler_name"]), (20, 5.0, "uni_pc"))
        self.assertEqual(wf["10"]["inputs"]["shift"], 8.0)

    def test_other_extractors(self):
        self.assertEqual(self.build("depth")["17"]["class_type"], "DepthAnythingV2Preprocessor")
        canny = self.build("canny")["17"]
        self.assertEqual((canny["class_type"], canny["inputs"]["low_threshold"], canny["inputs"]["high_threshold"]), ("Canny", 0.1, 0.6))
        plain = self.build("none")
        self.assertNotIn("17", plain)
        self.assertEqual(plain["14"]["inputs"]["control_video"], ["16", 0])
        with self.assertRaises(ValueError):
            self.build("blur")

    def test_without_a_character_image(self):
        wf = self.build(image_name=None)
        self.assertNotIn("12", wf)
        self.assertNotIn("ref_image", wf["14"]["inputs"])

    def test_interpolation_still_attaches(self):
        wf = apply_interpolation(self.build(), 2, "rife_v4.26.safetensors")
        self.assertEqual(wf["11"]["inputs"]["images"], ["21", 0])
        self.assertEqual(wf["11"]["inputs"]["fps"], 48.0)


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class AnimateTests(unittest.TestCase):
    def test_models_are_found_by_name(self):
        found = video.pick_animate_models([FUN, ANIMATE, Q8], [], [*LIGHTNING, DISTILL], [VISION])
        self.assertEqual(found, {"model": ANIMATE, "lora": DISTILL, "clip_vision": VISION, "available": True})
        # the 14B Lightning LoRAs are for the plain I2V experts, and Animate 2 needs other nodes
        self.assertFalse(video.pick_animate_models([ANIMATE], [], LIGHTNING, [VISION])["available"])
        self.assertIsNone(video.pick_animate_models([], ["wan_animate_2_int8_convrot.safetensors"], [DISTILL], [VISION])["model"])
        self.assertFalse(video.pick_animate_models([ANIMATE], [], [DISTILL], [])["available"])

    def test_video_loras_stay_out_of_the_image_lora_list(self):
        from app.api import models

        kept = [n for n in [DISTILL, *LIGHTNING, "Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16.safetensors",
                            "civitai/frieren.safetensors"] if models.is_image_lora(n)]
        self.assertEqual(kept, ["civitai/frieren.safetensors"])

    def test_animate_is_never_a_plain_video_model(self):
        self.assertEqual(video.fast_model_choices([ANIMATE, Q8], [], [TE], [])[0], [Q8])
        self.assertFalse(video._hq_models([ANIMATE, *HQ], [DISTILL])["available"])  # no Lightning pair

    def test_graph_reads_pose_and_face_from_the_clip(self):
        wf, seed = build_video_animate_workflow(
            prompt="laughing", negative_prompt="blurry", unet=ANIMATE, lora=DISTILL, clip_vision=VISION,
            text_encoder=TE, vae="wan_2.1_vae.safetensors", width=576, height=576, length=49, seed=3, fps=16.0,
            control_video_name="control_ref.mp4", image_name="girl.png",
        )
        self.assertEqual(seed, 3)
        self.assertEqual(wf["4"], {"class_type": "UnetLoaderGGUF", "inputs": {"unet_name": ANIMATE}})
        self.assertEqual(wf["5"]["class_type"], "CLIPLoaderGGUF")
        self.assertEqual(wf["17"]["inputs"], {"model": ["4", 0], "lora_name": DISTILL, "strength_model": 1.0})
        self.assertEqual(wf["10"]["inputs"], {"shift": 8.0, "model": ["17", 0]})
        pose, face = wf["22"]["inputs"], wf["23"]["inputs"]
        self.assertEqual((pose["detect_body"], pose["detect_hand"], pose["detect_face"]), ("enable", "enable", "disable"))
        self.assertEqual((face["detect_body"], face["detect_face"]), ("enable", "enable"))
        self.assertEqual(wf["24"]["inputs"]["keypoints"], ["23", 1])
        self.assertEqual(wf["25"]["inputs"]["image"], ["16", 0])
        self.assertEqual((wf["25"]["inputs"]["output_width"], wf["25"]["inputs"]["output_height"]), (512, 512))
        node = wf["14"]
        self.assertEqual(node["class_type"], "WanAnimateToVideo")
        self.assertEqual(node["inputs"]["pose_video"], ["22", 0])
        self.assertEqual(node["inputs"]["face_video"], ["25", 0])
        self.assertEqual(node["inputs"]["reference_image"], ["12", 0])
        self.assertEqual(node["inputs"]["clip_vision_output"], ["19", 0])
        sampler = wf["3"]["inputs"]
        self.assertEqual((sampler["steps"], sampler["cfg"], sampler["sampler_name"], sampler["scheduler"]), (6, 1.0, "euler", "simple"))
        self.assertEqual((sampler["positive"], sampler["negative"], sampler["latent_image"]), (["14", 0], ["14", 1], ["14", 2]))
        # the reference frame in front of the latent is trimmed before decoding
        self.assertEqual(wf["26"]["inputs"], {"samples": ["3", 0], "trim_amount": ["14", 3]})
        self.assertEqual(wf["8"]["inputs"]["samples"], ["26", 0])
        self.assertEqual(apply_interpolation(wf, 2, "rife.safetensors")["11"]["inputs"]["fps"], 32.0)


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class ScailTests(unittest.TestCase):
    def test_models_are_found_by_name(self):
        found = video.pick_scail_models([FUN, ANIMATE, SCAIL], [], [*LIGHTNING, DISTILL, DPO], [VISION], CKPTS)
        self.assertEqual(found, {"model": SCAIL, "lora": DISTILL, "dpo_lora": DPO, "clip_vision": VISION, "sam": SAM, "available": True})
        # the DPO LoRA is optional, SAM 3 is not; SCAIL v1 wants rendered poses
        self.assertTrue(video.pick_scail_models([SCAIL], [], [DISTILL], [VISION], CKPTS)["available"])
        self.assertFalse(video.pick_scail_models([SCAIL], [], [DISTILL], [VISION], CKPTS[:2])["available"])
        self.assertIsNone(video.pick_scail_models(["SCAIL-Preview-Q4_K_M.gguf"], [], [DISTILL], [VISION], CKPTS)["model"])

    def test_scail_files_stay_out_of_other_lists(self):
        from app.api import models

        self.assertTrue(video.is_wan_variant("wan2.1_14B_SCAIL_2_fp8_scaled.safetensors"))
        self.assertFalse(models.is_image_lora(DPO))
        client = mock.MagicMock()
        client.is_available = mock.AsyncMock(return_value=True)
        client.get_checkpoints = mock.AsyncMock(return_value=CKPTS)
        with mock.patch.object(models, "comfyui_client", client):
            self.assertEqual(asyncio.run(models.get_models()), {"checkpoints": CKPTS[:2]})

    def build(self, dpo=DPO):
        return build_video_scail_workflow(
            prompt="dancing", negative_prompt="", unet=SCAIL, lora=DISTILL, dpo_lora=dpo, clip_vision=VISION,
            sam_checkpoint=SAM, text_encoder=TE, vae="wan_2.1_vae.safetensors", width=576, height=576, length=49,
            seed=5, fps=16.0, control_video_name="control_ref.mp4", image_name="girl.png",
        )[0]

    def test_graph_feeds_the_clip_itself_and_sam3_masks(self):
        wf = self.build()
        self.assertEqual(wf["4"], {"class_type": "UnetLoaderGGUF", "inputs": {"unet_name": SCAIL}})
        self.assertEqual(wf["27"]["inputs"], {"model": ["4", 0], "lora_name": DPO, "strength_model": 1.0})
        self.assertEqual(wf["17"]["inputs"], {"model": ["27", 0], "lora_name": DISTILL, "strength_model": 0.8})
        self.assertEqual(wf["10"]["inputs"], {"shift": 5.0, "model": ["17", 0]})
        self.assertEqual(wf["28"]["inputs"]["ckpt_name"], SAM)
        self.assertEqual(wf["29"]["inputs"], {"text": "human", "clip": ["28", 1]})
        self.assertEqual((wf["30"]["inputs"]["images"], wf["31"]["inputs"]["images"]), (["16", 0], ["12", 0]))
        mask = wf["32"]["inputs"]
        self.assertEqual((mask["driving_track_data"], mask["ref_track_data"], mask["replacement_mode"]), (["30", 0], ["31", 0], False))
        node = wf["14"]["inputs"]
        self.assertEqual(wf["14"]["class_type"], "WanSCAILToVideo")
        self.assertEqual((node["pose_video"], node["pose_video_mask"]), (["16", 0], ["32", 0]))  # raw frames, no skeleton
        self.assertEqual((node["reference_image"], node["reference_image_mask"]), (["12", 0], ["32", 1]))
        self.assertFalse(node["replacement_mode"])
        sampler = wf["3"]["inputs"]
        self.assertEqual((sampler["steps"], sampler["cfg"], sampler["sampler_name"], sampler["scheduler"]), (6, 1.0, "euler", "simple"))
        self.assertEqual(wf["8"]["inputs"]["samples"], ["3", 0])
        self.assertFalse(any(n["class_type"] == "DWPreprocessor" for n in wf.values()))

    def test_replacement_mode_flips_both_switches(self):
        wf = build_video_scail_workflow(
            prompt="x", negative_prompt="", unet=SCAIL, lora=DISTILL, dpo_lora=None, clip_vision=VISION,
            sam_checkpoint=SAM, text_encoder=TE, vae="wan_2.1_vae.safetensors", width=576, height=320, length=49,
            seed=5, fps=16.0, control_video_name="c.mp4", image_name="girl.png", replace=True,
        )[0]
        self.assertTrue(wf["14"]["inputs"]["replacement_mode"])
        self.assertTrue(wf["32"]["inputs"]["replacement_mode"])
        self.assertFalse(self.build()["32"]["inputs"]["replacement_mode"])

    def test_reference_mask_options(self):
        grow = video.apply_scail_ref_mask(self.build(), "grow")
        self.assertEqual(grow["32"]["inputs"]["ref_track_data"], ["34", 0])
        self.assertEqual(grow["33"]["inputs"]["track_data"], ["31", 0])
        self.assertEqual(grow["34"]["inputs"]["expand"], 24)
        full = video.apply_scail_ref_mask(self.build(), "full")
        self.assertEqual(full["32"]["inputs"]["ref_track_data"], ["35", 0])
        self.assertNotIn("31", full)
        self.assertEqual(video.apply_scail_ref_mask(self.build(), "sam")["32"]["inputs"]["ref_track_data"], ["31", 0])

    def test_without_the_dpo_lora(self):
        wf = self.build(dpo=None)
        self.assertNotIn("27", wf)
        self.assertEqual(wf["17"]["inputs"]["model"], ["4", 0])


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class GifExportTests(unittest.TestCase):
    def test_pingpong_reverses_and_both_cap_threads(self):
        loop = video_extend.gif_args(Path("a.mp4"), Path("a.gif"), mode="loop", width=480, fps=15)
        ping = video_extend.gif_args(Path("a.mp4"), Path("a.gif"), mode="pingpong", width=480, fps=15)
        self.assertNotIn("reverse", loop[loop.index("-filter_complex") + 1])
        self.assertIn("reverse,trim=start_frame=1", ping[ping.index("-filter_complex") + 1])
        for args in (loop, ping):
            self.assertEqual(args[args.index("-i") - 1], video_extend.DECODE_THREADS)
            self.assertEqual(args[args.index("-loop") + 1], "0")
            self.assertIn("palettegen", args[args.index("-filter_complex") + 1])

    @unittest.skipUnless(video_extend and video_extend.FFMPEG, "needs ffmpeg")
    def test_real_clip_becomes_a_looping_gif(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "clip.mp4"
            subprocess.run([video_extend.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=16:duration=1",
                            "-pix_fmt", "yuv420p", str(clip)], check=True)
            loop = asyncio.run(video_extend.make_gif(clip, mode="loop", width=200, fps=8))
            ping = asyncio.run(video_extend.make_gif(clip, mode="pingpong", width=200, fps=8))
        for data in (loop, ping):
            self.assertTrue(data.startswith(b"GIF89a"))
        frames = lambda b: Image.open(io.BytesIO(b)).n_frames
        self.assertEqual(Image.open(io.BytesIO(loop)).size[0], 200)
        self.assertEqual(frames(ping), 2 * frames(loop) - 1)

    @unittest.skipUnless(video_extend and video_extend.FFMPEG, "needs ffmpeg")
    def test_reference_and_result_side_by_side(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            ref, res = Path(tmp) / "ref.mp4", Path(tmp) / "res.mp4"
            for path, size in ((ref, "320x240"), (res, "288x288")):
                subprocess.run([video_extend.FFMPEG, "-v", "error", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=16:duration=1",
                                "-pix_fmt", "yuv420p", str(path)], check=True)
            gif = asyncio.run(video_extend.make_side_by_side(ref, res, height=200, fmt="gif"))
            mp4 = asyncio.run(video_extend.make_side_by_side(ref, res, height=201, fmt="mp4"))
        im = Image.open(io.BytesIO(gif))
        self.assertEqual(im.size[1], 200)
        self.assertEqual(im.size[0], 266 + 200)  # 4:3 next to 1:1 at the same height
        self.assertTrue(mp4[4:8] == b"ftyp")

    def test_compare_endpoint_needs_the_saved_reference(self):
        row = {"image_path": "/outputs/clip.mp4", "media_type": "video", "frames": 49}
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(video, "OUTPUTS_DIR", Path(tmp)), \
             mock.patch.object(video.db, "get_generation", return_value=row), \
             mock.patch.object(video.output_files, "find_result", return_value=Path("clip.mp4")), \
             mock.patch.object(video_extend, "make_side_by_side", mock.AsyncMock(return_value=b"GIF89a")):
            with self.assertRaises(HTTPException) as caught:
                asyncio.run(video.video_compare(9))
            self.assertEqual(caught.exception.status_code, 404)
            video.motion_ref_path(9).write_bytes(b"ref")
            response = asyncio.run(video.video_compare(9))
            self.assertIn('filename="studio_9_vs_ref.gif"', response.headers["content-disposition"])

    def test_endpoint_checks_and_returns_a_download(self):
        row = {"image_path": "/outputs/clip.mp4", "media_type": "video", "frames": 49}
        with mock.patch.object(video.db, "get_generation", return_value=row), \
             mock.patch.object(video.output_files, "find_result", return_value=Path("clip.mp4")), \
             mock.patch.object(video_extend, "make_gif", mock.AsyncMock(return_value=b"GIF89a...")) as make:
            response = asyncio.run(video.video_gif(7, mode="pingpong"))
            self.assertEqual(response.media_type, "image/gif")
            self.assertIn('filename="studio_7_pingpong.gif"', response.headers["content-disposition"])
            self.assertEqual(make.call_args.kwargs["mode"], "pingpong")
            for kwargs in ({"mode": "zoom"}, {"width": 2000}, {"fps": 60}):
                with self.assertRaises(HTTPException) as caught:
                    asyncio.run(video.video_gif(7, **kwargs))
                self.assertEqual(caught.exception.status_code, 400)
        with mock.patch.object(video.db, "get_generation", return_value={"image_path": "/outputs/a.png", "media_type": "image", "frames": 0}):
            with self.assertRaises(HTTPException) as caught:
                asyncio.run(video.video_gif(8))
            self.assertEqual(caught.exception.status_code, 404)


def png():
    out = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(out, "PNG")
    return out.getvalue()


class FakeUpload:
    def __init__(self, name="dance.mp4", data=b"not really a video"):
        self.filename, self.data = name, data

    async def read(self, size=-1):
        return self.data if size < 0 else self.data[:size]


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class ControlJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.enqueued = []
        self.prepared = {}

        async def enqueue(gid, workflow, post_process=None, **kwargs):
            self.enqueued.append((workflow, post_process, kwargs))

        async def prepare(src, out, **kwargs):
            self.prepared.update(kwargs)
            out.write_bytes(b"trimmed")
            return self.frames_in_clip

        self.frames_in_clip = 49
        self.info = {"width": 1080, "height": 1920, "fps": 29.97, "duration": 12.5}
        client = mock.MagicMock()
        client.is_available = mock.AsyncMock(return_value=True)
        client.get_gguf_unets = mock.AsyncMock(return_value=[FUN, ANIMATE, SCAIL, Q8, *HQ])
        client.get_unets = mock.AsyncMock(return_value=[])
        client.get_loras = mock.AsyncMock(return_value=[*LIGHTNING, DISTILL, DPO])
        client.get_checkpoints = mock.AsyncMock(return_value=CKPTS)
        client.get_clip_visions = mock.AsyncMock(return_value=[VISION])
        client.get_gguf_text_encoders = mock.AsyncMock(return_value=[TE])
        client.get_text_encoders = mock.AsyncMock(return_value=[])
        client.get_vaes = mock.AsyncMock(return_value=["wan2.2_vae.safetensors", "wan_2.1_vae.safetensors"])
        client.upload_image = mock.AsyncMock(side_effect=lambda name, content: {"name": name})
        self.client = client
        self.patches = [
            mock.patch.object(video, "comfyui_client", client),
            mock.patch.object(uploads, "UPLOADS_DIR", Path(self.tmp.name)),
            # motion jobs keep their reference clip in OUTPUTS_DIR; never let a test write into the real one
            mock.patch.object(video, "OUTPUTS_DIR", Path(self.tmp.name)),
            mock.patch.object(video.queue_service, "enqueue", enqueue),
            mock.patch.object(video.db, "create_generation", return_value=88),
            mock.patch.object(video_extend, "require_ffmpeg", return_value="ffmpeg"),
            mock.patch.object(video_extend, "read_video_info", mock.AsyncMock(side_effect=lambda path: self.info)),
            mock.patch.object(video_extend, "prepare_control_video", prepare),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_job(self, **kwargs):
        kwargs.setdefault("control_file", FakeUpload())
        return asyncio.run(video.create_video_job("dance like the video", **kwargs))

    def test_reference_video_drives_a_fast_control_job(self):
        self.run_job(control_type="depth", control_start=2.5)
        workflow, post_process, kwargs = self.enqueued[0]
        self.assertIsNone(post_process)
        self.assertEqual(workflow["4"]["inputs"]["unet_name"], FUN)
        self.assertEqual(workflow["14"]["class_type"], "Wan22FunControlToVideo")
        self.assertEqual(workflow["17"]["class_type"], "DepthAnythingV2Preprocessor")
        self.assertEqual(workflow["15"]["inputs"]["file"], "control_dance.mp4")
        # no character image: the portrait phone clip sets the shape
        w, h = workflow["14"]["inputs"]["width"], workflow["14"]["inputs"]["height"]
        self.assertLess(w, h)
        self.assertEqual(self.prepared, {"start": 2.5, "fps": 24.0, "width": w, "height": h, "max_frames": 49, "gif": False})
        self.assertEqual(kwargs["stage_names"], video.CONTROL_STAGE_NAMES)
        self.assertEqual(video.db.create_generation.call_args.kwargs["model"], FUN)

    def test_animate_uses_the_14b_model_with_the_character_image(self):
        self.run_job(control_type="animate", file=FakeUpload("girl.png", png()), length=81)
        workflow, _, kwargs = self.enqueued[0]
        self.assertEqual(workflow["14"]["class_type"], "WanAnimateToVideo")
        self.assertEqual(workflow["4"]["inputs"]["unet_name"], ANIMATE)
        self.assertEqual(workflow["13"]["inputs"]["vae_name"], "wan_2.1_vae.safetensors")
        self.assertEqual(workflow["12"]["inputs"]["image"], "girl.png")
        self.assertEqual(workflow["14"]["inputs"]["length"], 49)  # the clip had 49 frames
        self.assertEqual(self.prepared["fps"], 16.0)
        self.assertEqual(self.prepared["max_frames"], 81)
        self.assertEqual((self.prepared["width"], self.prepared["height"]), (576, 576))
        made = video.db.create_generation.call_args.kwargs
        self.assertEqual((made["model"], made["steps"], made["cfg"], made["sampler"]), (ANIMATE, 6, 1.0, "euler"))
        self.assertEqual(kwargs["stage_names"], video.ANIMATE_STAGE_NAMES)

    def test_animate_needs_a_character_image_and_its_models(self):
        with self.assertRaises(HTTPException) as caught:
            self.run_job(control_type="animate")
        self.assertIn("캐릭터 이미지", caught.exception.detail)
        self.client.get_clip_visions = mock.AsyncMock(return_value=[])
        with self.assertRaises(HTTPException) as caught:
            self.run_job(control_type="animate", file=FakeUpload("girl.png", png()))
        self.assertIn("Animate-14B", caught.exception.detail)
        self.assertEqual(self.enqueued, [])

    def test_scail_uses_its_model_sam3_and_the_character_image(self):
        self.run_job(control_type="scail", file=FakeUpload("girl.png", png()), length=81)
        workflow, _, kwargs = self.enqueued[0]
        self.assertEqual(workflow["14"]["class_type"], "WanSCAILToVideo")
        self.assertEqual((workflow["4"]["inputs"]["unet_name"], workflow["28"]["inputs"]["ckpt_name"]), (SCAIL, SAM))
        self.assertEqual(workflow["13"]["inputs"]["vae_name"], "wan_2.1_vae.safetensors")
        self.assertEqual((self.prepared["fps"], self.prepared["max_frames"]), (16.0, 81))
        made = video.db.create_generation.call_args.kwargs
        self.assertEqual((made["model"], made["steps"], made["cfg"], made["sampler"]), (SCAIL, 6, 1.0, "euler"))
        self.assertEqual(kwargs["stage_names"], video.SCAIL_STAGE_NAMES)

    def test_scene_replacement_keeps_the_clip_shape(self):
        # a square character picture, a portrait phone clip: the clip's scene decides the shape
        self.run_job(control_type="scail_replace", file=FakeUpload("girl.png", png()))
        wf = self.enqueued[0][0]
        self.assertTrue(wf["14"]["inputs"]["replacement_mode"])
        self.assertLess(wf["14"]["inputs"]["width"], wf["14"]["inputs"]["height"])
        self.assertEqual(wf["32"]["inputs"]["ref_track_data"], ["35", 0])  # whole picture: no blotches
        self.assertEqual(wf["35"]["class_type"], "SolidMask")
        self.assertEqual(video.db.create_generation.call_args.kwargs["model"], SCAIL)

    def test_scail_needs_a_character_image_and_sam3(self):
        with self.assertRaises(HTTPException) as caught:
            self.run_job(control_type="scail")
        self.assertIn("캐릭터 이미지", caught.exception.detail)
        self.client.get_checkpoints = mock.AsyncMock(return_value=CKPTS[:2])
        with self.assertRaises(HTTPException) as caught:
            self.run_job(control_type="scail", file=FakeUpload("girl.png", png()))
        self.assertIn("sam3.1", caught.exception.detail)
        self.assertEqual(self.enqueued, [])

    def test_operators_can_tune_a_motion_job(self):
        tuning = '{"steps": 8, "shift": 3, "lora": 1.0, "dpo": 0.5, "pose_strength": 1.2, "max_pixels": 409600, "sampler": "uni_pc"}'
        with mock.patch.object(video, "is_gpu_admin", return_value=True):
            self.run_job(control_type="scail", file=FakeUpload("girl.png", png()), tuning=tuning)
        wf = self.enqueued[0][0]
        self.assertEqual((wf["3"]["inputs"]["steps"], wf["3"]["inputs"]["sampler_name"]), (8, "uni_pc"))
        self.assertEqual((wf["10"]["inputs"]["shift"], wf["17"]["inputs"]["strength_model"]), (3.0, 1.0))
        self.assertEqual((wf["27"]["inputs"]["strength_model"], wf["14"]["inputs"]["pose_strength"]), (0.5, 1.2))
        self.assertEqual((wf["14"]["inputs"]["width"], wf["14"]["inputs"]["height"]), (640, 640))
        made = video.db.create_generation.call_args.kwargs
        self.assertEqual((made["steps"], made["sampler"], made["width"]), (8, "uni_pc", 640))

    def test_hd_renders_the_14b_motion_models_at_704(self):
        self.run_job(control_type="scail", file=FakeUpload("girl.png", png()), hd=True)
        wf = self.enqueued[0][0]
        self.assertEqual((wf["14"]["inputs"]["width"], wf["14"]["inputs"]["height"]), (704, 704))
        self.assertEqual((self.prepared["width"], self.prepared["height"]), (704, 704))
        # 5 s clips keep the normal budget: at 704 the model no longer fits next to the activations
        self.enqueued.clear()
        self.run_job(control_type="scail", file=FakeUpload("girl.png", png()), hd=True, length=81)
        self.assertEqual(self.enqueued[0][0]["14"]["inputs"]["width"], 576)
        # the 5B control model keeps its measured budget
        self.enqueued.clear()
        self.run_job(control_type="pose", file=FakeUpload("girl.png", png()), hd=True)
        self.assertEqual(self.enqueued[0][0]["14"]["inputs"]["width"], 576)

    def test_character_tags_keep_only_appearance(self):
        tags = video.character_tags("masterpiece, best quality, newest, absurdres, highres, safe, 1girl, solo, "
                                    "very long hair, (light blue hair:1.2), blue eyes, smile, white blouse, "
                                    "blue ribbon, standing, cowboy shot, white background")
        self.assertEqual(tags, "very long hair, light blue hair, blue eyes, smile, white blouse, blue ribbon")

    def test_auto_character_appends_the_source_image_tags(self):
        row = {"image_path": "/outputs/girl.png", "media_type": "image", "prompt": "masterpiece, 1girl, silver hair, kimono"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(video, "OUTPUTS_DIR", Path(tmp)), \
             mock.patch.object(video.db, "get_generation", return_value=row), \
             mock.patch.object(video, "is_gpu_admin", return_value=True):
            (Path(tmp) / "girl.png").write_bytes(png())
            self.run_job(control_type="scail", source_generation_id=5, tuning='{"auto_character": true}')
        positive = self.enqueued[0][0]["6"]["inputs"]["text"]
        self.assertTrue(positive.endswith("Character appearance: silver hair, kimono."))

    def test_tuning_is_operator_only_and_checked(self):
        with mock.patch.object(video, "is_gpu_admin", return_value=False):
            with self.assertRaises(HTTPException) as caught:
                self.run_job(control_type="scail", file=FakeUpload("girl.png", png()), tuning='{"steps": 8}')
        self.assertEqual(caught.exception.status_code, 403)
        with mock.patch.object(video, "is_gpu_admin", return_value=True):
            for bad in ('{"steps": 99}', '{"bogus": 1}', '[1]', '{"sampler": "ddim_magic"}', 'nope'):
                with self.assertRaises(HTTPException) as caught:
                    self.run_job(control_type="scail", file=FakeUpload("girl.png", png()), tuning=bad)
                self.assertEqual(caught.exception.status_code, 400, bad)
        self.assertEqual(self.enqueued, [])

    def test_animate_tuning_reaches_the_pose_and_face_nodes(self):
        with mock.patch.object(video, "is_gpu_admin", return_value=True):
            self.run_job(control_type="animate", file=FakeUpload("girl.png", png()),
                         tuning='{"pose_res": 1024, "face_scale": 2.0, "steps": 8}')
        wf = self.enqueued[0][0]
        self.assertEqual((wf["22"]["inputs"]["resolution"], wf["23"]["inputs"]["resolution"]), (1024, 1024))
        self.assertEqual((wf["24"]["inputs"]["scale"], wf["3"]["inputs"]["steps"]), (2.0, 8))

    def test_gif_reference_is_looped(self):
        self.info = {"width": 400, "height": 399, "fps": 16.67, "duration": 0.54, "codec": "gif"}
        self.run_job(control_file=FakeUpload("idle.gif"))
        self.assertTrue(self.prepared["gif"])
        self.assertEqual(self.enqueued[0][0]["15"]["inputs"]["file"], "control_idle.mp4")

    def test_the_trimmed_reference_is_kept_for_side_by_side(self):
        self.run_job(control_type="scail", file=FakeUpload("girl.png", png()))
        self.assertEqual(video.motion_ref_path(88), Path(self.tmp.name) / "motionref_88.mp4")
        self.assertEqual(video.motion_ref_path(88).read_bytes(), b"trimmed")
        from app.services import output_files

        names, _ = output_files._candidates({"id": 88, "image_path": "/outputs/x.mp4"}, [])
        self.assertIn("motionref_88.mp4", names)

    def test_a_short_reference_makes_a_shorter_clip(self):
        self.frames_in_clip = 40
        self.run_job()
        self.assertEqual(self.enqueued[0][0]["14"]["inputs"]["length"], 37)
        self.assertEqual(video.db.create_generation.call_args.kwargs["frames"], 37)

    def test_too_short_or_unreadable_references_are_refused(self):
        self.frames_in_clip = 5
        with self.assertRaises(HTTPException) as caught:
            self.run_job()
        self.assertEqual(caught.exception.status_code, 400)
        self.info = None
        with self.assertRaises(HTTPException) as caught:
            self.run_job()
        self.assertIn("읽을 수 없습니다", caught.exception.detail)
        self.info = {"width": 640, "height": 360, "fps": 24.0, "duration": 3.0}
        with self.assertRaises(HTTPException) as caught:
            self.run_job(control_start=5)
        self.assertIn("길이", caught.exception.detail)
        self.assertEqual(self.enqueued, [])

    def test_control_only_combines_with_fast_single_segments(self):
        cases = (
            {"quality": "high", "source_generation_id": 1},
            {"end_generation_id": 5, "source_generation_id": 1},
            {"segments": 2},
            {"control_type": "blur"},
        )
        for extra in cases:
            with self.assertRaises(HTTPException) as caught:
                self.run_job(**extra)
            self.assertEqual(caught.exception.status_code, 400, extra)
            self.assertIn("동작", caught.exception.detail, extra)
        self.assertEqual(self.enqueued, [])

    def test_missing_control_model_is_reported(self):
        self.client.get_gguf_unets = mock.AsyncMock(return_value=[Q8])
        with self.assertRaises(HTTPException) as caught:
            self.run_job()
        self.assertIn("Fun-5B-Control", caught.exception.detail)

    def test_too_big_reference_is_refused(self):
        with mock.patch.object(video, "CONTROL_MAX_BYTES", 4):
            with self.assertRaises(HTTPException) as caught:
                self.run_job()
        self.assertIn("200 MB", caught.exception.detail)


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class ReferenceClipTests(unittest.TestCase):
    PHONE = (
        "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'IMG_1234.MOV':\n"
        "  Duration: 00:00:12.53, start: 0.000000, bitrate: 15925 kb/s\n"
        "  Stream #0:0[0x1](und): Video: hevc (Main) (hvc1 / 0x31637668), yuv420p(tv, bt709), 1920x1080, "
        "15837 kb/s, 29.97 fps, 30 tbr, 600 tbn (default)\n"
        "    Side data:\n      displaymatrix: rotation of -90.00 degrees\n"
        "  Stream #0:1[0x2](und): Audio: aac (LC), 44100 Hz, stereo, fltp, 125 kb/s (default)\n"
    )

    def test_phone_clip_is_read_upright(self):
        info = video_extend.parse_ffmpeg_video_info(self.PHONE)
        self.assertEqual(info, {"width": 1080, "height": 1920, "fps": 29.97, "duration": 12.53, "codec": "hevc"})

    def test_phone_shapes_fit_the_pixel_budget(self):
        # 16:9 and 9:16 used to loop forever in fit_size (rounding to the nearest 32 never shrank 448x768)
        for source, expected in (((1080, 1920), (416, 736)), ((1920, 1080), (736, 416)), ((832, 1216), (480, 704))):
            self.assertEqual(video.fit_size(None, None, source), expected)

    def test_gif_is_recognised(self):
        info = video_extend.parse_ffmpeg_video_info(
            "Input #0, gif, from 'idle.gif':\n  Duration: 00:00:00.54, start: 0.000000, bitrate: 4513 kb/s\n"
            "  Stream #0:0: Video: gif, bgra, 400x399, 16.67 fps, 16.67 tbr, 100 tbn\n"
        )
        self.assertEqual((info["codec"], info["width"], info["height"], info["duration"]), ("gif", 400, 399, 0.54))

    def test_gif_loops_and_goes_on_white(self):
        args = video_extend.control_video_args(
            Path("idle.gif"), Path("out.mp4"), start=0, fps=24.0, width=576, height=576, max_frames=49, gif=True
        )
        self.assertEqual(args[args.index("-stream_loop") + 1], "-1")
        self.assertLess(args.index("-stream_loop"), args.index("-i"))
        graph = args[args.index("-filter_complex") + 1]
        self.assertIn("color=white:s=576x576", graph)
        self.assertIn("crop=576:576", graph)
        self.assertNotIn("-vf", args)
        self.assertEqual(args[args.index("-frames:v") + 1], "49")  # the endless loop stops at the clip length

    def test_audio_only_file_has_no_video(self):
        self.assertIsNone(video_extend.parse_ffmpeg_video_info("Stream #0:0: Audio: mp3, 44100 Hz\n"))

    def test_frame_count_comes_from_progress_output(self):
        self.assertEqual(video_extend.parse_progress_frames("frame=12\nprogress=continue\nframe=49\nprogress=end\n"), 49)
        self.assertEqual(video_extend.parse_progress_frames(""), 0)

    def test_trim_arguments_cap_frames_threads_and_crop(self):
        args = video_extend.control_video_args(
            Path("in.mov"), Path("out.mp4"), start=1.5, fps=24.0, width=480, height=704, max_frames=49
        )
        self.assertEqual(args[args.index("-ss") + 1], "1.5")
        self.assertLess(args.index("-ss"), args.index("-i"))  # input seeking: long clips are not decoded from 0
        self.assertEqual(args[args.index("-frames:v") + 1], "49")
        self.assertIn("crop=480:704", args[args.index("-vf") + 1])
        self.assertIn("fps=24,", args[args.index("-vf") + 1])
        self.assertIn("-an", args)
        self.assertEqual(args[args.index("-i") - 1], video_extend.DECODE_THREADS)
        self.assertEqual(args[args.index("-threads", args.index("-i")) + 1], video_extend.ENCODE_THREADS)

    def test_probe_video_falls_back_to_ffmpeg_when_ffprobe_is_missing(self):
        with mock.patch.object(video_extend.shutil, "which", return_value=None), \
                mock.patch.object(video_extend, "read_video_info", new=mock.AsyncMock(return_value={
                    "width": 640, "height": 480, "fps": 24.0, "duration": 3.5, "codec": "h264",
                })):
            info = asyncio.run(video_extend.probe_video(Path("clip.mp4")))
        self.assertEqual(info, {"width": 640, "height": 480, "fps": 24.0, "duration": 3.5})

    def test_probe_video_falls_back_when_ffprobe_reports_zero_frame_rate(self):
        class Proc:
            returncode = 0

            async def communicate(self):
                return b'{"streams": [{"width": 640, "height": 480, "r_frame_rate": "0/0", "duration": "3.5"}]}', b""

        with mock.patch.object(video_extend.shutil, "which", return_value="/usr/bin/ffprobe"), \
                mock.patch.object(video_extend.asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=Proc())), \
                mock.patch.object(video_extend, "read_video_info", new=mock.AsyncMock(return_value={
                    "width": 640, "height": 480, "fps": 30.0, "duration": 3.5, "codec": "h264",
                })):
            info = asyncio.run(video_extend.probe_video(Path("clip.mp4")))
        self.assertEqual(info, {"width": 640, "height": 480, "fps": 30.0, "duration": 3.5})


if __name__ == "__main__":
    unittest.main()
