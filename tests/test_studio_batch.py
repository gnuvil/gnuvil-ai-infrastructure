"""Studio's queue: consecutive same-settings txt2img jobs from one person run as one real ComfyUI batch."""
import collections
import copy
import sys
from pathlib import Path
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from app.services import queue_service as qs
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    qs = None

TXT2IMG = {
    "3": {"class_type": "KSampler", "inputs": {"seed": 1, "steps": 28, "model": ["10", 0], "latent_image": ["5", 0]}},
    "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "NoobAI-XL-Vpred-v1.0.safetensors"}},
    "5": {"class_type": "EmptyLatentImage", "inputs": {"width": 832, "height": 1216, "batch_size": 1}},
    "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "1girl"}},
    "8": {"class_type": "VAEDecode", "inputs": {}},
    "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "local_image_ai"}},
    "10": {"class_type": "ModelSamplingDiscrete", "inputs": {"sampling": "v_prediction"}},
}


@unittest.skipIf(qs is None, "requires Studio's dependencies")
class BatchMergeTests(unittest.TestCase):
    def setUp(self):
        qs._actors.clear()
        qs._cancel_requested.clear()
        self._max_batch = qs.MAX_BATCH
        qs.MAX_BATCH = 4  # off by default; STUDIO_MAX_BATCH=4 turns it on

    def tearDown(self):
        qs.MAX_BATCH = self._max_batch

    def test_off_by_default(self):
        self.assertEqual(self._max_batch, 1)
        qs.MAX_BATCH = 1
        self.assertEqual(qs.take_batch_siblings(self.job(1, 100), collections.deque([self.job(2, 101)])), [])

    def job(self, gid, seed, actor="alice", **changes):
        wf = copy.deepcopy(TXT2IMG)
        wf["3"]["inputs"]["seed"] = seed
        for node, inputs in changes.items():
            wf[node]["inputs"].update(inputs)
        qs._actors[gid] = ({"uid": actor}, 0)
        return qs.GenerationJob(gid, wf)

    def test_same_settings_merge_into_one_batch(self):
        first = self.job(1, 100)
        pending = collections.deque([self.job(2, 101), self.job(3, 102), self.job(4, 103), self.job(5, 104)])
        siblings = qs.take_batch_siblings(first, pending)
        self.assertEqual([s.generation_id for s in siblings], [2, 3, 4])  # MAX_BATCH 4 in all
        self.assertEqual(first.workflow["5"]["inputs"]["batch_size"], 4)
        self.assertEqual([j.generation_id for j in pending], [5])

    def test_drain_batch_siblings_uses_public_queue_api_and_preserves_order(self):
        import asyncio

        queue: asyncio.Queue = asyncio.Queue()
        first = self.job(1, 100)
        for job in (self.job(2, 101), self.job(3, 102, actor="bob"), self.job(4, 103)):
            queue.put_nowait(job)
        siblings = qs._drain_batch_siblings(first, queue)
        self.assertEqual([s.generation_id for s in siblings], [2])
        remaining = []
        while not queue.empty():
            remaining.append(queue.get_nowait().generation_id)
        self.assertEqual(remaining, [3, 4])

    def test_different_prompt_person_or_cancelled_job_stops_the_batch(self):
        for other in (self.job(2, 101, **{"6": {"text": "1boy"}}), self.job(2, 101, actor="bob")):
            first = self.job(1, 100)
            self.assertEqual(qs.take_batch_siblings(first, collections.deque([other])), [])
            self.assertEqual(first.workflow["5"]["inputs"]["batch_size"], 1)
        first, cancelled = self.job(1, 100), self.job(2, 101)
        qs._cancel_requested.add(2)
        self.assertEqual(qs.take_batch_siblings(first, collections.deque([cancelled])), [])

    def test_graphs_with_unbatched_nodes_are_left_alone(self):
        first = self.job(1, 100)
        first.workflow["20"] = {"class_type": "FaceDetailer", "inputs": {}}
        self.assertIsNone(qs.batch_key(first))
        processed = qs.GenerationJob(9, copy.deepcopy(TXT2IMG), post_process=lambda p: p)
        self.assertIsNone(qs.batch_key(processed))


@unittest.skipIf(qs is None, "requires Studio's dependencies")
class ModelSwitchTests(unittest.TestCase):
    def tearDown(self):
        qs._loaded_models.clear()

    def test_switching_checkpoint_is_detected(self):
        noob = copy.deepcopy(TXT2IMG)
        illu = copy.deepcopy(TXT2IMG)
        illu["4"]["inputs"]["ckpt_name"] = "Illustrious-XL-v2.0.safetensors"
        self.assertEqual(qs.workflow_models(noob), {"NoobAI-XL-Vpred-v1.0.safetensors"})
        self.assertFalse(qs.switches_model(noob))  # nothing known loaded yet
        qs._loaded_models.update(qs.workflow_models(illu))
        self.assertTrue(qs.switches_model(noob))
        self.assertFalse(qs.switches_model(illu))

    def test_video_models_and_model_free_graphs(self):
        qs._loaded_models.add("NoobAI-XL-Vpred-v1.0.safetensors")
        video = {"4": {"class_type": "UnetLoaderGGUF", "inputs": {"unet_name": "wan2.2_ti2v_5B-Q8_0.gguf"}}}
        self.assertTrue(qs.switches_model(video))
        upscale_only = {"2": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": "4x.pth"}}}
        self.assertFalse(qs.switches_model(upscale_only))

    def test_plenty_of_ram_skips_the_drop(self):
        gb = 1024**3
        self.assertTrue(qs.keeps_models_on_switch(40 * gb, free_before=False))
        self.assertFalse(qs.keeps_models_on_switch(12 * gb, free_before=False))  # the old 15 GB VM
        self.assertFalse(qs.keeps_models_on_switch(40 * gb, free_before=True))  # video and Qwen still drop
        self.assertFalse(qs.keeps_models_on_switch(None, free_before=False))  # no reading: drop to be safe


if __name__ == "__main__":
    unittest.main()
