"""Isolated CPU-only Compose review artifacts; never runs containers."""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml
from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC
from test_platform_api import SECRET, req
from test_platform_image import metadata
from platform_api import handle
from platform_compose import PreviewUnavailable, preview_cpu_job, preview_cpu_web
from platform_image import ImageMismatch
from platform_state import Store

JOB = {**SPEC, "mode": "job", "gpu": False, "port": None,
       "environment": {"EXAMPLE": "${SECRET} $(id) $$ ${USER:-x}"}}


class ComposePreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "state.db", POLICY)
        self.store.register(MEMBER, JOB)
        with self.store.connect() as db:
            self.revision = db.execute("SELECT id FROM service_revisions").fetchone()[0]

    def preview(self):
        return preview_cpu_job(JOB, POLICY, metadata(JOB))

    def test_isolation_limits_and_determinism(self):
        result = self.preview()
        self.assertFalse(result["executable"])
        self.assertEqual(result, self.preview())
        changed_policy = deepcopy(POLICY)
        changed_policy["execution_preview"]["tmpfs_mib"] += 1
        changed = preview_cpu_job(JOB, changed_policy, metadata(JOB))
        self.assertNotEqual(result["compose_sha256"], changed["compose_sha256"])
        document = yaml.safe_load(result["compose"])
        definition = document["services"][JOB["id"]]
        self.assertEqual(definition["network_mode"], "none")
        self.assertEqual(definition["user"], "65534:65534")
        self.assertEqual(definition["profiles"], ["member-member-app"])
        self.assertEqual(definition["stop_signal"], "SIGTERM")
        self.assertEqual(definition["cap_drop"], ["ALL"])
        self.assertEqual(definition["security_opt"], ["no-new-privileges:true"])
        self.assertEqual((definition["read_only"], definition["restart"], definition["pull_policy"]), (True, "no", "never"))
        self.assertEqual((definition["cpus"], definition["mem_limit"], definition["pids_limit"]), ("1", "1024m", 128))
        self.assertEqual(definition["environment"]["EXAMPLE"], "$${SECRET} $$(id) $$$$ $${USER:-x}")
        for forbidden in ("ports", "volumes", "gpus", "devices", "privileged", "cap_add", "runtime", "entrypoint", "command"):
            self.assertNotIn(forbidden, definition)

    def test_local_image_preview_preserves_immutable_id(self):
        image = "sha256:" + "f" * 64
        local = {**JOB, "image": image}
        info = {**metadata(JOB), "RepoDigests": None}
        result = preview_cpu_job(local, POLICY, info)
        self.assertEqual(yaml.safe_load(result["compose"])["services"][JOB["id"]]["image"], image)
        with self.assertRaises(ImageMismatch):
            preview_cpu_job(local, POLICY, {**info, "Id": "sha256:" + "e" * 64})

    def test_cpu_web_preview_is_isolated_and_never_publishes_ports(self):
        spec = {**SPEC, "gpu": False}
        result = preview_cpu_web(spec, POLICY, metadata(spec))
        config = yaml.safe_load(result["compose"])
        service = config["services"][spec["id"]]
        self.assertFalse(result["executable"])
        self.assertEqual(service["image"], metadata()["Id"])
        self.assertEqual(service["expose"], [str(spec["port"])])
        self.assertNotIn("ports", service)
        self.assertEqual(config["networks"], {"isolated": {"internal": True}})
        self.assertNotIn("devices", service)
        with self.assertRaises(PreviewUnavailable):
            preview_cpu_web(SPEC, POLICY, metadata())
        info = metadata(spec)
        info["Config"]["Volumes"] = {"/data": {}}
        with self.assertRaises(PreviewUnavailable):
            preview_cpu_web(spec, POLICY, info)

    def test_cpu_web_preview_requires_owner_and_current_approval(self):
        spec = {**SPEC, "id": "web-app", "gpu": False}
        self.store.register(MEMBER, spec)
        self.store.decide(ADMIN, spec["id"], True)
        with self.store.connect() as db:
            revision = db.execute("SELECT id FROM service_revisions WHERE service_id=?", (spec["id"],)).fetchone()[0]
        request = req("platform-preview-web", {"revision": revision})
        with self.assertRaises(PermissionError):
            handle(self.store, req("platform-preview-web", {"revision": revision}, uid=OTHER.uid), SECRET, inspector=lambda _: metadata(spec))
        result = handle(self.store, request, SECRET, inspector=lambda _: metadata(spec))
        self.assertEqual(result["preview"]["kind"], "web")

    @unittest.skipUnless(shutil.which("docker"), "Docker CLI is unavailable")
    def test_compose_config_keeps_interpolation_escaped_without_a_daemon(self):
        env = {**os.environ, "COMPOSE_DISABLE_ENV_FILE": "1", "SECRET": "must-not-be-injected"}
        result = subprocess.run(["docker", "compose", "--file", "-", "--profile", "member-member-app", "config", "--format", "json"],
                                input=self.preview()["compose"], text=True, capture_output=True, cwd=self.tmp.name,
                                env=env, timeout=15, check=True)
        config = json.loads(result.stdout)["services"][JOB["id"]]
        self.assertEqual(config["environment"]["EXAMPLE"], JOB["environment"]["EXAMPLE"].replace("$", "$$"))
        self.assertNotIn("must-not-be-injected", result.stdout)
        self.assertEqual(config["network_mode"], "none")
        self.assertTrue(config["read_only"])

    def test_gpu_web_volume_and_identity_mismatch_refused(self):
        for spec in ({**JOB, "gpu": True}, {**JOB, "mode": "service", "port": 8000}):
            with self.subTest(spec=spec), self.assertRaises(PreviewUnavailable):
                preview_cpu_job(spec, POLICY, metadata(spec))
        image = metadata(JOB)
        image["Config"]["Volumes"] = {"/data": {}}
        with self.assertRaises(PreviewUnavailable):
            preview_cpu_job(JOB, POLICY, image)
        image = metadata(JOB)
        image["RepoDigests"] = ["ghcr.io/other/image@sha256:" + "a" * 64]
        with self.assertRaises(ImageMismatch):
            preview_cpu_job(JOB, POLICY, image)

    def test_invalid_root_identity_and_untrusted_fields_rejected(self):
        policy = deepcopy(POLICY)
        policy["execution_preview"]["uid"] = 0
        with self.assertRaises(ValueError):
            preview_cpu_job(JOB, policy, metadata(JOB))
        with self.assertRaises(ValueError):
            preview_cpu_job({**JOB, "privileged": True}, POLICY, metadata(JOB))

    def test_preview_authorization_and_approval(self):
        calls = []
        inspector = lambda image: calls.append(image) or metadata(JOB)
        request = req("platform-preview-cpu", {"revision": self.revision})
        with self.assertRaises(PreviewUnavailable):
            handle(self.store, request, SECRET, inspector=inspector)
        self.assertEqual(calls, [])
        self.store.decide(ADMIN, JOB["id"], True)
        with self.assertRaises(PermissionError):
            handle(self.store, req("platform-preview-cpu", {"revision": self.revision}, uid=OTHER.uid), SECRET, inspector=inspector)
        self.assertEqual(calls, [])
        result = handle(self.store, request, SECRET, inspector=inspector)
        self.assertFalse(result["preview"]["executable"])
        self.assertEqual(calls, [JOB["image"]])

    def test_stale_approval_during_inspection_is_rejected(self):
        self.store.decide(ADMIN, JOB["id"], True)
        new_image = "ghcr.io/gnuvil/example:2.0@sha256:" + "b" * 64
        revision = self.store.request_image_update(MEMBER, JOB["id"], new_image)
        def inspect(_):
            self.store.decide_image_update(ADMIN, revision, True)
            return metadata(JOB)
        with self.assertRaises(PreviewUnavailable):
            handle(self.store, req("platform-preview-cpu", {"revision": self.revision}), SECRET, inspector=inspect)


if __name__ == "__main__":
    unittest.main()
