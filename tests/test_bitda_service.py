"""bitda (빚다): drain contract, member-only access and the one-at-a-time stage worker."""
import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "services/bitda/app"), str(ROOT / "scripts")]
try:
    from aiohttp import FormData, web
    from aiohttp.test_utils import TestClient, TestServer
    from PIL import Image
    import server
    import store as store_module
    import worker as worker_module
except ModuleNotFoundError as error:
    if error.name not in ("aiohttp", "PIL"):
        raise
    server = None

TOKEN = "t" * 48
IDENTITY = {"X-Identity-Token": TOKEN, "X-Authentik-Uid": "uid-1", "X-Authentik-Name": "Member One"}
OTHER = {"X-Identity-Token": TOKEN, "X-Authentik-Uid": "uid-2", "X-Authentik-Name": "Member Two"}


def png(size=(512, 768)):
    buffer = io.BytesIO()
    Image.new("RGB", size, (240, 200, 180)).save(buffer, "PNG")
    return buffer.getvalue()


def fake_command(script):
    def command(job, name, job_dir):
        return [sys.executable, "-c", script], job_dir, "fake"
    return command


@unittest.skipIf(server is None, "requires bitda's aiohttp and Pillow dependencies")
class BitdaServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = store_module.Store(self.tmp.name)
        self.real_command = worker_module.command
        patcher = patch.object(worker_module, "command", fake_command("print('BITDA {}'); print(' 50%|##')"))
        patcher.start()
        self.addCleanup(patcher.stop)
        env = patch.object(worker_module, "stage_env", lambda env: dict(os.environ))
        env.start()
        self.addCleanup(env.stop)
        self.app = server.make_app(self.store, token=TOKEN, socket_path=None)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.lifecycle = self.app[server.LIFECYCLE]
        self.origin = f"http://{self.client.server.host}:{self.client.server.port}"

    async def submit(self, headers=IDENTITY, **fields):
        form = FormData()
        form.add_field("image", png(), filename="a.png", content_type="image/png")
        for key, value in {"name": "test", "quality": "standard", "rig": "true", **fields}.items():
            form.add_field(key, value)
        return await self.client.post("/api/jobs", data=form, headers={**headers, "Origin": self.origin})

    async def wait_status(self, job_id, *statuses, seconds=20):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.store.get(job_id)["status"] in statuses:
                return self.store.get(job_id)
            await asyncio.sleep(0.05)
        self.fail(f"job stayed {self.store.get(job_id)['status']}")

    async def test_health_is_open_but_api_needs_the_gateway_identity(self):
        self.assertEqual((await self.client.get("/api/health")).status, 200)
        self.assertEqual((await self.client.get("/api/jobs")).status, 403)
        forged = {**IDENTITY, "X-Identity-Token": "x" * 48}
        self.assertEqual((await self.client.get("/api/jobs", headers=forged)).status, 403)
        self.assertEqual((await self.client.get("/api/jobs", headers=IDENTITY)).status, 200)

    async def test_cross_site_writes_are_refused(self):
        form = FormData()
        form.add_field("image", png(), filename="a.png", content_type="image/png")
        response = await self.client.post("/api/jobs", data=form, headers={**IDENTITY, "Origin": "https://evil.example"})
        self.assertEqual(response.status, 403)
        self.assertFalse(self.store.jobs)

    async def test_job_runs_every_planned_stage_and_is_private_to_its_owner(self):
        response = await self.submit(skirt_fix="true")
        self.assertEqual(response.status, 201)
        job_id = (await response.json())["id"]
        job = await self.wait_status(job_id, "done", "failed")
        self.assertEqual(job["status"], "done", job.get("message"))
        self.assertEqual([stage["name"] for stage in job["stages"]], ["cutout", "shape", "texture", "rig", "skirt", "preview"])
        self.assertTrue(all(stage["status"] == "done" for stage in job["stages"]))
        self.assertEqual((await self.client.get(f"/api/jobs/{job_id}", headers=OTHER)).status, 404)
        self.assertEqual((await (await self.client.get("/api/jobs", headers=OTHER)).json())["jobs"], [])
        detail = await (await self.client.get(f"/api/jobs/{job_id}", headers=IDENTITY)).json()
        self.assertIn("BITDA", detail["log"])

    async def test_failed_stage_stops_the_job_and_resume_restarts_from_it(self):
        with patch.object(worker_module, "command", fake_command("import sys; sys.exit(3)")):
            job_id = (await (await self.submit()).json())["id"]
            job = await self.wait_status(job_id, "failed")
        self.assertEqual(job["stages"][0]["status"], "failed")
        response = await self.client.post(f"/api/jobs/{job_id}/resume", headers={**IDENTITY, "Origin": self.origin})
        self.assertEqual(response.status, 200)
        job = await self.wait_status(job_id, "done")
        self.assertTrue(all(stage["status"] == "done" for stage in job["stages"]))

    async def test_queued_work_blocks_idle_drain_and_hold_drain_closes_admission(self):
        self.lifecycle.drained = True          # keep the worker from starting the job
        self.lifecycle.state("resume")
        self.lifecycle.worker.stopping = True  # worker loop exits; the job stays queued
        self.lifecycle.worker.wake()
        await asyncio.sleep(0.05)
        job_id = (await (await self.submit()).json())["id"]
        self.assertEqual(self.store.get(job_id)["status"], "queued")
        state = self.lifecycle.state("drain", 0)
        self.assertTrue(state["busy"])
        self.assertFalse(state["drained"])
        self.assertEqual(state["activity"]["active_users"][0]["queued"], 1)
        state = self.lifecycle.state("drain", hold=True)
        self.assertTrue(state["drained"])
        self.assertFalse(state["busy"], "queued work waits for its owner once admission is closed")
        self.assertEqual((await self.submit()).status, 503)
        resume = await self.client.post(f"/api/jobs/{job_id}/resume", headers={**IDENTITY, "Origin": self.origin})
        self.assertEqual(resume.status, 409)
        self.assertFalse(self.lifecycle.state("resume")["drained"])

    async def test_idle_drain_needs_the_idle_threshold(self):
        state = self.lifecycle.state("drain", 3600)
        self.assertFalse(state["drained"])
        self.assertTrue(self.lifecycle.state("drain", 0)["drained"])

    async def test_control_requests_are_validated(self):
        handler = self.app[server.CONTROL]

        class Request:
            path = "/drain"

            def __init__(self, body):
                self.body = body

            async def json(self):
                return self.body

        for body in ({"hold": True, "min_idle_seconds": 1}, {"min_idle_seconds": -1}, {"hold": "yes"}, {"other": 1}, []):
            with self.assertRaises(web.HTTPBadRequest):
                await handler(Request(body))
        response = await handler(Request({"min_idle_seconds": 0}))
        self.assertEqual(json.loads(response.text)["drained"], True)

    async def test_per_member_limits_and_bad_uploads(self):
        form = FormData()
        form.add_field("image", b"not an image", filename="a.png", content_type="image/png")
        response = await self.client.post("/api/jobs", data=form, headers={**IDENTITY, "Origin": self.origin})
        self.assertEqual(response.status, 400)
        self.lifecycle.worker.stopping = True
        self.lifecycle.worker.wake()
        await asyncio.sleep(0.05)
        for _ in range(server.MAX_ACTIVE_PER_USER):
            self.assertEqual((await self.submit()).status, 201)
        self.assertEqual((await self.submit()).status, 429)
        self.assertEqual((await self.submit(headers=OTHER)).status, 201)

    async def test_restart_pauses_unfinished_jobs(self):
        self.lifecycle.worker.stopping = True
        self.lifecycle.worker.wake()
        await asyncio.sleep(0.05)
        job_id = (await (await self.submit()).json())["id"]
        reloaded = store_module.Store(self.tmp.name)
        reloaded.pause_unfinished("restarted")
        self.assertEqual(reloaded.get(job_id)["status"], "interrupted")

    async def test_side_and_back_drawings_switch_to_the_multiview_shape(self):
        self.lifecycle.worker.stopping = True
        self.lifecycle.worker.wake()
        await asyncio.sleep(0.05)
        form = FormData()
        form.add_field("image", png(), filename="front.png", content_type="image/png")
        form.add_field("image_back", png(), filename="back.png", content_type="image/png")
        form.add_field("image_left", png(), filename="left.png", content_type="image/png")
        form.add_field("image_top", png(), filename="top.png", content_type="image/png")   # unknown view: ignored
        form.add_field("quality", "high")
        response = await self.client.post("/api/jobs", data=form, headers={**IDENTITY, "Origin": self.origin})
        self.assertEqual(response.status, 201)
        body = await response.json()
        self.assertEqual(body["views"], ["front", "left", "back"])
        job = self.store.get(body["id"])
        self.assertEqual(job["uploads"], {"front": "upload.png", "back": "upload_back.png", "left": "upload_left.png"})
        job_dir = self.store.path(job["id"])
        self.assertTrue((job_dir / "upload_back.png").is_file())
        with patch.object(worker_module, "command", self.real_command):
            argv, workdir, env = worker_module.command(job, "shape", job_dir)
            self.assertEqual((Path(argv[1]).name, env), ("hy2mv_shape.py", "hy20"))
            self.assertIn("--back", argv)
            self.assertNotIn("--right", argv)
            argv, _, _ = worker_module.command(job, "cutout", job_dir)
            self.assertIn(str(job_dir / "upload_left.png"), argv)
            argv, _, _ = worker_module.command(job, "texture", job_dir)
            self.assertEqual(argv[argv.index("--left") + 1], str(job_dir / "prep/left.png"))
        single = {**job, "uploads": {"front": "upload.png"}}
        argv, _, env = self.real_command(single, "shape", job_dir)
        self.assertEqual((Path(argv[1]).name, env), ("hy21_shape.py", "hy21"))

    def test_job_ids_cannot_escape_the_output_folder(self):
        for bad in ("../x", "20261207-120000-abcdeg", "", "20261207-120000-abcdef/..", "a" * 30):
            with self.assertRaises(KeyError):
                self.store.path(bad)


if __name__ == "__main__":
    unittest.main()
