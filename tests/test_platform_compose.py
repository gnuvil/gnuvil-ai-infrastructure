"""Closed Compose definition for GPU workloads; never runs containers."""
from copy import deepcopy
import json
import os
import shutil
import subprocess
import tempfile
import unittest

import yaml
from test_platform_state import POLICY, SPEC
from test_platform_image import metadata
from platform_compose import SandboxUnavailable, sandbox_compose
from platform_image import ImageMismatch

JOB = {**SPEC, "mode": "job", "port": None,
       "environment": {"EXAMPLE": "${SECRET} $(id) $$ ${USER:-x}"}}


class SandboxComposeTests(unittest.TestCase):
    def build(self, spec=JOB, info=None, policy=POLICY):
        return sandbox_compose(spec, policy, info or metadata(spec))

    def test_isolation_limits_and_determinism(self):
        document = self.build()
        self.assertEqual(document, self.build())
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
        self.assertEqual(definition["image"], metadata()["Id"])
        for forbidden in ("ports", "volumes", "gpus", "devices", "deploy", "privileged", "cap_add", "runtime", "entrypoint", "command"):
            self.assertNotIn(forbidden, definition)

    def test_local_image_keeps_its_immutable_id(self):
        image = "sha256:" + "f" * 64
        local = {**JOB, "image": image}
        info = {**metadata(JOB), "RepoDigests": None}
        self.assertEqual(self.build(local, info)["services"][JOB["id"]]["image"], image)
        with self.assertRaises(ImageMismatch):
            self.build(local, {**info, "Id": "sha256:" + "e" * 64})

    def test_web_service_uses_an_internal_network_and_never_publishes_ports(self):
        document = self.build(SPEC)
        service = document["services"][SPEC["id"]]
        self.assertEqual(service["expose"], [str(SPEC["port"])])
        self.assertEqual(service["networks"], ["isolated"])
        self.assertNotIn("network_mode", service)
        self.assertNotIn("ports", service)
        self.assertEqual(document["networks"], {"isolated": {"internal": True}})

    def test_cpu_only_volumes_and_identity_mismatch_are_refused(self):
        with self.assertRaises(SandboxUnavailable):
            self.build({**JOB, "gpu": False})
        info = metadata(JOB)
        info["Config"]["Volumes"] = {"/data": {}}
        with self.assertRaises(SandboxUnavailable):
            self.build(JOB, info)
        info = metadata(JOB)
        info["RepoDigests"] = ["ghcr.io/other/image@sha256:" + "a" * 64]
        with self.assertRaises(ImageMismatch):
            self.build(JOB, info)

    def test_invalid_root_identity_and_untrusted_fields_rejected(self):
        policy = deepcopy(POLICY)
        policy["execution_preview"]["uid"] = 0
        with self.assertRaises(ValueError):
            self.build(policy=policy)
        with self.assertRaises(ValueError):
            self.build({**JOB, "privileged": True}, metadata(JOB))

    @unittest.skipUnless(shutil.which("docker"), "Docker CLI is unavailable")
    def test_compose_config_keeps_interpolation_escaped_without_a_daemon(self):
        env = {**os.environ, "COMPOSE_DISABLE_ENV_FILE": "1", "SECRET": "must-not-be-injected"}
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run(["docker", "compose", "--file", "-", "--profile", "member-member-app", "config", "--format", "json"],
                                    input=yaml.safe_dump(self.build()), text=True, capture_output=True, cwd=folder,
                                    env=env, timeout=15, check=True)
        config = json.loads(result.stdout)["services"][JOB["id"]]
        self.assertEqual(config["environment"]["EXAMPLE"], JOB["environment"]["EXAMPLE"].replace("$", "$$"))
        self.assertNotIn("must-not-be-injected", result.stdout)
        self.assertEqual(config["network_mode"], "none")
        self.assertTrue(config["read_only"])


if __name__ == "__main__":
    unittest.main()
