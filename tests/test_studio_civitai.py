"""Studio's Civitai LoRA search and install, against a fake Civitai API."""
import asyncio
import hashlib
import json
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/studio/app/backend"))
sys.path.insert(0, str(ROOT / "scripts"))
try:
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from fastapi import HTTPException
    from app.api import admin, civitai
    from app.services import lifecycle
except ModuleNotFoundError as error:
    if error.name not in {"aiohttp", "PIL", "fastapi", "pydantic"}:
        raise
    civitai = None

ADMIN = {"uid": "u-admin", "name": "Admin", "username": "121214"}
USER = {"uid": "u-user", "name": "User", "username": "someone"}
CONTENT = b"fake-safetensors-bytes" * 1000
SHA = hashlib.sha256(CONTENT).hexdigest().upper()


def version(vid, base="Illustrious", fmt="SafeTensor", sha=SHA, images=None):
    return {
        "id": vid, "modelId": vid * 10, "name": f"v{vid}", "baseModel": base, "trainedWords": [f"trigger{vid}"],
        "files": [{"name": f"Lora {vid}!.safetensors", "type": "Model", "sizeKB": len(CONTENT) / 1024,
                   "metadata": {"format": fmt}, "hashes": {"SHA256": sha}, "downloadUrl": f"/download/{vid}"}],
        "images": images if images is not None else [{"url": "https://img/x/original=true/1.jpeg", "nsfwLevel": 1, "type": "image"}],
    }


def model(mid, vid, **flags):
    return {"id": mid, "name": f"Model {mid}", "type": "LORA", "nsfw": False, "minor": False, "poi": False,
            "creator": {"username": "maker"}, "stats": {"downloadCount": 1234},
            "modelVersions": [version(vid, **flags.pop("version", {}))], **flags}


@unittest.skipIf(civitai is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class CivitaiHelpersTests(unittest.TestCase):
    def test_install_name_is_safe_and_unique(self):
        self.assertEqual(civitai.install_name("My Lora (v2)!.safetensors", 77), "My_Lora_v2-77.safetensors")
        self.assertEqual(civitai.install_name("../../etc/passwd", 5), "passwd-5.safetensors")
        self.assertEqual(civitai.install_name("한글.safetensors", 6), "lora-6.safetensors")

    def test_only_safetensors_with_a_hash_are_picked(self):
        self.assertIsNotNone(civitai.pick_file(version(1)))
        self.assertIsNone(civitai.pick_file(version(1, fmt="PickleTensor")))
        self.assertIsNone(civitai.pick_file(version(1, sha=None)))

    def test_version_must_match_the_base_filter(self):
        m = model(1, 2, version={"base": "Pony"})
        self.assertEqual(civitai.pick_version(m, ["Illustrious"]), (None, None))
        self.assertEqual(civitai.pick_version(m, [])[0]["id"], 2)

    def test_thumbnail_skips_mature_images(self):
        v = version(1, images=[{"url": "https://img/a/original=true/1.jpeg", "nsfwLevel": 4, "type": "image"},
                               {"url": "https://img/b/original=true/2.jpeg", "nsfwLevel": 1, "type": "image"}])
        self.assertEqual(civitai.thumbnail(v), "https://img/b/width=320/2.jpeg")
        self.assertIsNone(civitai.thumbnail(version(1, images=[{"url": "u", "nsfwLevel": 8}])))
    
    def test_too_big_message_shows_the_size(self):
        message = civitai.too_big_message(int(1.5 * 1024 ** 3))
        self.assertEqual(message, "파일이 너무 큽니다 (1.5GB, 최대 1GB).")

@unittest.skipIf(civitai is None, "requires Studio's FastAPI, aiohttp and Pillow dependencies")
class CivitaiEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.models = [
            model(1, 11),
            model(2, 21, nsfw=True),
            model(3, 31, minor=True),
            model(4, 41, poi=True),
            model(5, 51, version={"fmt": "PickleTensor"}),
        ]
        self.download_status = 200
        self.download_body = CONTENT
        self.seen_auth = []
        app = web.Application()

        async def models(request):
            return web.json_response({"items": self.models, "metadata": {"nextCursor": "next"}})

        async def model_detail(request):
            mid = int(request.match_info["mid"])
            return web.json_response({"id": mid, "type": "LORA", "nsfw": False, "poi": False, "minor": mid == 310})

        async def model_version(request):
            vid = int(request.match_info["vid"])
            v = version(vid)
            v["model"] = {"name": f"Model {vid}", "type": "LORA", "nsfw": False, "poi": False}
            return web.json_response(v)

        async def download(request):
            self.seen_auth.append(request.headers.get("Authorization"))
            return web.Response(status=self.download_status, body=self.download_body)

        app.router.add_get("/api/v1/models", models)
        app.router.add_get("/api/v1/models/{mid}", model_detail)
        app.router.add_get("/api/v1/model-versions/{vid}", model_version)
        app.router.add_get("/download/{vid}", download)
        self.server = TestServer(app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        base = str(self.server.make_url("")).rstrip("/")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.token = self.dir / "token"
        for target, value in (("API_BASE", base), ("INSTALL_DIR", self.dir), ("TOKEN_FILE", self.token)):
            p = patch.object(civitai, target, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(admin, "GPU_ADMINS", frozenset({"121214"}))
        p.start()
        self.addCleanup(p.stop)
        # download URLs in the fake versions are relative to the fake server
        original = civitai.pick_file

        def pick_file(v):
            f = original(v)
            if f is not None and f["downloadUrl"].startswith("/"):
                f = {**f, "downloadUrl": base + f["downloadUrl"]}
            return f

        p = patch.object(civitai, "pick_file", side_effect=pick_file)
        p.start()
        self.addCleanup(p.stop)

    def as_actor(self, actor):
        token = lifecycle.CURRENT_ACTOR.set(actor)
        self.addCleanup(lifecycle.CURRENT_ACTOR.reset, token)

    async def wait_install(self, install_id):
        for _ in range(100):
            status = await civitai.install_status(install_id)
            if status["state"] in ("done", "error"):
                return status
            await asyncio.sleep(0.02)
        self.fail("install did not finish")

    async def test_search_hides_blocked_and_pickle_models(self):
        self.as_actor(USER)
        res = await civitai.search(q="cat", base="noobai")
        self.assertEqual([i["model_id"] for i in res["items"]], [1])
        item = res["items"][0]
        self.assertEqual((item["version_id"], item["trained_words"], item["installed_as"]), (11, ["trigger11"], None))
        self.assertEqual(item["thumbnail"], "https://img/x/width=320/1.jpeg")
        self.assertFalse(res["can_install"])
        self.assertEqual(res["next_cursor"], "next")

    async def test_only_operators_install(self):
        for actor in (None, USER):
            self.as_actor(actor)
            with self.assertRaises(HTTPException) as caught:
                await civitai.install(civitai.InstallRequest(version_id=11))
            self.assertEqual(caught.exception.status_code, 403)

    async def test_install_downloads_verifies_and_shows_as_installed(self):
        self.as_actor(ADMIN)
        started = await civitai.install(civitai.InstallRequest(version_id=11))
        self.assertEqual(started["installed_as"], "civitai/Lora_11-11.safetensors")
        status = await self.wait_install(started["install_id"])
        self.assertEqual(status["state"], "done", status)
        self.assertEqual((self.dir / "Lora_11-11.safetensors").read_bytes(), CONTENT)
        meta = json.loads((self.dir / "Lora_11-11.safetensors.civitai.json").read_text(encoding="utf-8"))
        self.assertEqual((meta["installed_by"], meta["sha256"]), ("121214", SHA))
        self.assertEqual(list(self.dir.glob(".*.part")), [])
        res = await civitai.search()
        self.assertEqual(res["items"][0]["installed_as"], "civitai/Lora_11-11.safetensors")
        again = await civitai.install(civitai.InstallRequest(version_id=11))
        self.assertEqual((again["install_id"], again["state"]), (None, "done"))

    async def test_hash_mismatch_leaves_nothing_behind(self):
        self.as_actor(ADMIN)
        self.download_body = b"tampered" + CONTENT
        status = await self.wait_install((await civitai.install(civitai.InstallRequest(version_id=11)))["install_id"])
        self.assertEqual(status["state"], "error")
        self.assertIn("SHA-256", status["error"])
        self.assertEqual([p.name for p in self.dir.iterdir()], [])

    async def test_login_required_download_says_so_and_uses_the_token(self):
        self.as_actor(ADMIN)
        self.download_status = 401
        status = await self.wait_install((await civitai.install(civitai.InstallRequest(version_id=11)))["install_id"])
        self.assertEqual(status["error"], civitai.LOGIN_REQUIRED)
        self.assertEqual(self.seen_auth[-1], None)
        self.token.write_text("secret-key\n", encoding="ascii")
        self.download_status = 200
        status = await self.wait_install((await civitai.install(civitai.InstallRequest(version_id=11)))["install_id"])
        self.assertEqual(status["state"], "done")
        self.assertEqual(self.seen_auth[-1], "Bearer secret-key")

    async def test_model_marked_minor_is_refused_even_by_direct_call(self):
        self.as_actor(ADMIN)
        with self.assertRaises(HTTPException) as caught:
            await civitai.install(civitai.InstallRequest(version_id=31))  # modelId 310 is marked minor
        self.assertEqual(caught.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
