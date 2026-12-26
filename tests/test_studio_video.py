"""Studio's fast (Wan 2.2 TI2V 5B) video path: GGUF model choice, loader nodes and the models endpoint."""
import asyncio
import sys
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from fastapi import HTTPException
    from app.api import video
    from app.services.workflow_service import build_video_hq_workflow, build_video_workflow
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    HTTPException = video = build_video_hq_workflow = build_video_workflow = None

Q8 = "Wan2.2-TI2V-5B-Q8_0.gguf"
FP16 = "wan2.2_ti2v_5B_fp16.safetensors"
TE_GGUF = "umt5-xxl-encoder-Q5_K_M.gguf"
TE_FP8 = "umt5_xxl_fp8_e4m3fn_scaled.safetensors"
QWEN = "qwen-image-Q4_K_S.gguf"
HQ_HIGH = "Wan2.2-I2V-A14B-HighNoise-Q4_K_S.gguf"


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class FastModelChoiceTests(unittest.TestCase):
    def test_gguf_files_are_preferred_when_present(self):
        unet, encoder = video.pick_fast_models([QWEN, HQ_HIGH, Q8], [FP16], [TE_GGUF], [TE_FP8])
        self.assertEqual((unet, encoder), (Q8, TE_GGUF))

    def test_safetensors_are_used_without_gguf_files(self):
        unet, encoder = video.pick_fast_models([QWEN], [FP16], [], [TE_FP8])
        self.assertEqual((unet, encoder), (FP16, TE_FP8))

    def test_one_gguf_file_can_be_mixed_with_a_safetensors_file(self):
        self.assertEqual(video.pick_fast_models([Q8], [FP16], [], [TE_FP8]), (Q8, TE_FP8))
        self.assertEqual(video.pick_fast_models([QWEN], [FP16], [TE_GGUF], [TE_FP8]), (FP16, TE_GGUF))

    def test_14b_experts_and_image_models_are_not_fast_models(self):
        models, text = video.fast_model_choices([QWEN, HQ_HIGH], [], ["qwen_2.5_vl_7b.gguf"], [])
        self.assertEqual((models, text), ([], []))

    def test_an_explicit_choice_must_exist(self):
        self.assertEqual(video.pick_fast_models([Q8], [FP16], [TE_GGUF], [TE_FP8], FP16, TE_FP8), (FP16, TE_FP8))
        for wanted in ({"wanted_model": "missing.gguf"}, {"wanted_encoder": "missing.gguf"}):
            with self.assertRaises(HTTPException) as caught:
                video.pick_fast_models([Q8], [FP16], [TE_GGUF], [TE_FP8], **wanted)
            self.assertEqual(caught.exception.status_code, 400)

    def test_missing_models_are_reported(self):
        with self.assertRaises(HTTPException) as caught:
            video.pick_fast_models([QWEN], [], [], [])
        self.assertEqual(caught.exception.status_code, 400)


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class FastWorkflowTests(unittest.TestCase):
    def build(self, unet, encoder, image_name=None):
        workflow, seed = build_video_workflow(
            prompt="a lantern", negative_prompt="blurry", unet=unet, text_encoder=encoder,
            vae="wan2.2_vae.safetensors", width=704, height=480, length=49, steps=20, cfg=5.0,
            seed=7, fps=24.0, image_name=image_name,
        )
        self.assertEqual(seed, 7)
        return workflow

    def test_gguf_files_use_the_gguf_loaders(self):
        workflow = self.build(Q8, TE_GGUF)
        self.assertEqual(workflow["4"]["class_type"], "UnetLoaderGGUF")
        self.assertEqual(workflow["4"]["inputs"], {"unet_name": Q8})
        self.assertEqual(workflow["5"]["class_type"], "CLIPLoaderGGUF")
        self.assertEqual(workflow["5"]["inputs"], {"clip_name": TE_GGUF, "type": "wan"})
        self.assertNotIn("12", workflow)  # text-to-video has no start image
        self.assertNotIn("start_image", workflow["14"]["inputs"])

    def test_safetensors_keep_the_core_loaders(self):
        workflow = self.build(FP16, TE_FP8, image_name="start.png")
        self.assertEqual(workflow["4"]["class_type"], "UNETLoader")
        self.assertEqual(workflow["4"]["inputs"]["unet_name"], FP16)
        self.assertEqual(workflow["5"]["class_type"], "CLIPLoader")
        self.assertEqual(workflow["5"]["inputs"]["clip_name"], TE_FP8)
        self.assertEqual(workflow["12"]["inputs"]["image"], "start.png")

    def test_the_loaded_models_feed_the_same_nodes(self):
        gguf, core = self.build(Q8, TE_GGUF), self.build(FP16, TE_FP8)
        for node_id, node in core.items():
            if node_id not in ("4", "5"):
                self.assertEqual(gguf[node_id]["inputs"], node["inputs"], node_id)


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class HqWorkflowTests(unittest.TestCase):
    def build(self, encoder):
        workflow, _ = build_video_hq_workflow(
            prompt="a girl waves", negative_prompt="blurry", high_model=HQ_HIGH,
            low_model="Wan2.2-I2V-A14B-LowNoise-Q4_K_S.gguf", high_lora="wan22_i2v_lightning_high_noise.safetensors",
            low_lora="wan22_i2v_lightning_low_noise.safetensors", text_encoder=encoder,
            vae="wan_2.1_vae.safetensors", width=480, height=704, length=81, seed=3, fps=16.0, image_name="start.png",
        )
        return workflow

    def test_gguf_encoder_uses_the_gguf_clip_loader(self):
        workflow = self.build(TE_GGUF)
        self.assertEqual(workflow["5"]["class_type"], "CLIPLoaderGGUF")
        self.assertEqual(workflow["5"]["inputs"], {"clip_name": TE_GGUF, "type": "wan"})
        self.assertEqual(workflow["4"]["inputs"]["unet_name"], HQ_HIGH)

    def test_safetensors_encoder_keeps_the_core_loader(self):
        workflow = self.build(TE_FP8)
        self.assertEqual(workflow["5"]["class_type"], "CLIPLoader")
        self.assertEqual(workflow["5"]["inputs"]["clip_name"], TE_FP8)

    def test_fast_mode_chains_more_segments_than_high_quality(self):
        self.assertEqual((video.max_segments(False), video.max_segments(True)), (5, 3))

    def test_high_quality_is_opt_in(self):
        self.assertTrue(video.wants_hq("high", True, True))
        for args in (("auto", True, True), ("fast", True, True), ("high", False, True), ("high", True, False)):
            self.assertFalse(video.wants_hq(*args), args)

    def test_end_image_switches_to_first_last_frame(self):
        workflow, _ = build_video_hq_workflow(
            prompt="a girl waves", negative_prompt="blurry", high_model=HQ_HIGH,
            low_model="Wan2.2-I2V-A14B-LowNoise-Q4_K_S.gguf", high_lora="wan22_i2v_lightning_high_noise.safetensors",
            low_lora="wan22_i2v_lightning_low_noise.safetensors", text_encoder=TE_GGUF,
            vae="wan_2.1_vae.safetensors", width=480, height=704, length=49, seed=3, fps=16.0,
            image_name="start.png", end_image_name="end.png",
        )
        self.assertEqual(workflow["14"]["class_type"], "WanFirstLastFrameToVideo")
        self.assertEqual(workflow["14"]["inputs"]["start_image"], ["12", 0])
        self.assertEqual(workflow["14"]["inputs"]["end_image"], ["20", 0])
        self.assertEqual(workflow["20"], {"class_type": "LoadImage", "inputs": {"image": "end.png"}})
        plain = self.build(TE_GGUF)
        self.assertEqual(plain["14"]["class_type"], "WanImageToVideo")
        self.assertNotIn("20", plain)

    def test_end_image_needs_a_start_image_and_the_14b_models(self):
        client = video.comfyui_client
        cases = (({}, [], []), ({"source_generation_id": 1}, [Q8], []))  # no start image / no 14B models
        for extra, gguf_unets, loras in cases:
            with patch.multiple(client, is_available=AsyncMock(return_value=True),
                                get_gguf_unets=AsyncMock(return_value=gguf_unets), get_loras=AsyncMock(return_value=loras)):
                with self.assertRaises(HTTPException) as caught:
                    asyncio.run(video.create_video_job("walk", end_generation_id=5, **extra))
            self.assertEqual(caught.exception.status_code, 400, extra)

    def test_text_encoder_choices_put_gguf_first(self):
        self.assertEqual(video.text_encoder_choices([TE_GGUF, QWEN], [TE_FP8]), [TE_GGUF, TE_FP8])


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class ColorMatchTests(unittest.TestCase):
    @staticmethod
    def png(base):
        import io
        from PIL import Image
        img = Image.new("RGB", (64, 64))
        img.putdata([tuple(max(0, min(255, b + (x % 32) - 16)) for b in base) for x in range(64 * 64)])
        out = io.BytesIO()
        img.save(out, "PNG")
        return out.getvalue()

    def mean(self, data):
        import io
        from PIL import Image, ImageStat
        with Image.open(io.BytesIO(data)) as img:
            return ImageStat.Stat(img.convert("RGB")).mean

    def test_drifted_frame_moves_toward_the_reference_palette(self):
        from app.services import video_extend
        drifted, reference = self.png((60, 60, 90)), self.png((190, 190, 200))
        before = self.mean(drifted)
        after = self.mean(video_extend.match_colors(drifted, reference))
        target = self.mean(reference)
        for c in range(3):
            self.assertLess(abs(after[c] - target[c]), abs(before[c] - target[c]) * 0.3)

    def test_a_frame_that_already_matches_is_left_alone(self):
        from app.services import video_extend
        frame = self.png((120, 80, 160))
        before, after = self.mean(frame), self.mean(video_extend.match_colors(frame, frame))
        for c in range(3):
            self.assertAlmostEqual(before[c], after[c], delta=1.0)


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class VideoUpscaleTests(unittest.TestCase):
    def test_seedvr2_3b_and_its_vae_are_picked(self):
        unets = ["Wan2.2-TI2V-5B-Q8_0.gguf", "seedvr2_7b_fp8_e4m3fn.safetensors", "seedvr2_3b_fp8_e4m3fn.safetensors"]
        vaes = ["wan2.2_vae.safetensors", "seedvr2_ema_vae_fp16.safetensors"]
        self.assertEqual(video.pick_seedvr2(unets, vaes),
                         ("seedvr2_3b_fp8_e4m3fn.safetensors", "seedvr2_ema_vae_fp16.safetensors"))
        self.assertEqual(video.pick_seedvr2(["noobai.safetensors"], vaes), (None, "seedvr2_ema_vae_fp16.safetensors"))

    def test_workflow_upscales_with_the_source_frame_rate(self):
        from app.services.workflow_service import build_seedvr2_upscale_workflow
        wf = build_seedvr2_upscale_workflow("clip.mp4", "seedvr2_3b.safetensors", "seedvr2_vae.safetensors", 2, "lab", 7)
        self.assertEqual(wf["1"]["inputs"]["file"], "clip.mp4")
        self.assertEqual(wf["3"]["inputs"]["resize_type.multiplier"], 2)
        self.assertEqual(wf["8"]["inputs"]["unet_name"], "seedvr2_3b.safetensors")
        self.assertEqual(wf["10"]["inputs"]["steps"], 1)
        self.assertEqual(wf["13"]["inputs"]["color_correction_method"], "lab")
        self.assertEqual(wf["14"]["inputs"]["fps"], ["2", 2])
        self.assertEqual(wf["15"]["class_type"], "SaveVideo")
        # decoding uses tiles small enough for the V100; encoding keeps the blueprint's faster large tiles
        self.assertLessEqual(wf["12"]["inputs"]["tile_size"], 256)
        self.assertLessEqual(wf["12"]["inputs"]["temporal_size"], 16)
        self.assertEqual((wf["6"]["inputs"]["tile_size"], wf["6"]["inputs"]["temporal_size"]), (512, 64))

    def test_fps_is_read_from_ffmpeg_output(self):
        err = "Stream #0:0[0x1](und): Video: h264 (High), yuv420p, 480x704, 3979 kb/s, 24 fps, 24 tbr, 12288 tbn"
        self.assertEqual(video.parse_ffmpeg_fps(err), 24.0)
        self.assertEqual(video.parse_ffmpeg_fps("Stream: Video: h264, 480x704, 23.98 fps"), 23.98)
        self.assertIsNone(video.parse_ffmpeg_fps("no video here"))


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class JoinThreadTests(unittest.TestCase):
    def test_every_input_and_the_encoder_have_a_thread_cap(self):
        from app.services import video_extend
        run = AsyncMock()
        clips = [Path(f"/tmp/clip{i}.mp4") for i in range(5)]
        with patch.object(video_extend, "FFMPEG", "ffmpeg"), patch.object(video_extend, "_run", run):
            asyncio.run(video_extend.join_segments(clips, "joined"))
        args = list(run.await_args.args)
        self.assertEqual(args.count("-i"), 5)
        for i, arg in enumerate(args):
            if arg == "-i":
                self.assertEqual(args[i - 2:i], ["-threads", video_extend.DECODE_THREADS])
        self.assertEqual(args[-3:-1], ["-threads", video_extend.ENCODE_THREADS])


@unittest.skipIf(video is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class VideoModelsEndpointTests(unittest.TestCase):
    def test_gguf_only_installs_are_available(self):
        client = video.comfyui_client
        with patch.multiple(
            client,
            is_available=AsyncMock(return_value=True),
            get_unets=AsyncMock(return_value=["noobai.safetensors"]),
            get_gguf_unets=AsyncMock(return_value=[QWEN, Q8]),
            get_text_encoders=AsyncMock(return_value=["qwen_2.5_vl_7b_fp8_scaled.safetensors"]),
            get_gguf_text_encoders=AsyncMock(return_value=[TE_GGUF]),
            get_vaes=AsyncMock(return_value=["wan2.2_vae.safetensors"]),
            get_loras=AsyncMock(return_value=[]),
            get_clip_visions=AsyncMock(return_value=[]),
            get_checkpoints=AsyncMock(return_value=[]),
            get_interpolation_models=AsyncMock(return_value=["rife_v4.26.safetensors"]),
        ):
            result = asyncio.run(video.video_models())
        self.assertTrue(result["available"])
        self.assertFalse(result["hq_available"])
        self.assertEqual((result["models"], result["text_encoders"]), ([Q8], [TE_GGUF]))

    def test_hq_is_available_with_only_a_gguf_encoder(self):
        client = video.comfyui_client
        with patch.multiple(
            client,
            is_available=AsyncMock(return_value=True),
            get_unets=AsyncMock(return_value=[]),
            get_gguf_unets=AsyncMock(return_value=[Q8, HQ_HIGH, "Wan2.2-I2V-A14B-LowNoise-Q4_K_S.gguf"]),
            get_text_encoders=AsyncMock(return_value=[]),
            get_gguf_text_encoders=AsyncMock(return_value=[TE_GGUF]),
            get_vaes=AsyncMock(return_value=["wan2.2_vae.safetensors", "wan_2.1_vae.safetensors"]),
            get_loras=AsyncMock(return_value=["wan22_i2v_lightning_high_noise.safetensors",
                                              "wan22_i2v_lightning_low_noise.safetensors"]),
            get_clip_visions=AsyncMock(return_value=[]),
            get_checkpoints=AsyncMock(return_value=[]),
            get_interpolation_models=AsyncMock(return_value=[]),
        ):
            result = asyncio.run(video.video_models())
        self.assertTrue(result["available"])
        self.assertTrue(result["hq_available"])


if __name__ == "__main__":
    unittest.main()
