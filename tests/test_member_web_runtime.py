"""Check private networking and graceful lifecycle via a fake Docker daemon."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import yaml

from test_platform_cpu_runtime import container, CONTAINER_ID
from test_platform_image import metadata
from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC
from platform_state import Principal, Store, validate_spec
from platform_web_runtime import WebRuntime, LABEL, REVISION, RuntimeRefused, verify_member_web_stopped


class MemberWebRuntimeTests(unittest.TestCase):
    def test_private_start_and_graceful_stop(self):
        spec = validate_spec({**SPEC, "gpu": False}, POLICY)
        project = "gnuvil-member-" + spec["id"]
        network = project + "_isolated"
        obj = container()
        obj["Config"]["Labels"] = {LABEL: spec["id"], REVISION: "1", "com.docker.compose.project": project}
        obj["HostConfig"]["NetworkMode"] = network
        obj["NetworkSettings"] = {"Networks": {network: {"NetworkID": "private-id", "IPAddress": "172.20.0.2"}}}
        created = False
        calls = []

        def docker(args, **options):
            nonlocal created
            calls.append(args)
            if args[0] == "ps":
                return CONTAINER_ID if created else ""
            if args[0] == "compose":
                definition = yaml.safe_load(options["input_text"])
                self.assertTrue(definition["networks"]["isolated"]["internal"])
                self.assertNotIn("ports", definition["services"][spec["id"]])
                obj["Config"]["Labels"] = {**definition["services"][spec["id"]]["labels"], "com.docker.compose.project": project}
                obj["State"]["Status"] = "created"
                obj["HostConfig"]["PortBindings"] = {}
                created = True
                return ""
            if args[:2] == ("container", "inspect"):
                return json.dumps(obj)
            if args[:2] == ("container", "rm"):
                self.assertEqual(args, ("container", "rm", "--", CONTAINER_ID))
                self.assertEqual(obj["State"]["Status"], "exited")
                created = False
                return CONTAINER_ID
            if args[0] == "network":
                return json.dumps({"Id": "private-id", "Internal": True, "Driver": "bridge",
                                   "Labels": {"com.docker.compose.project": project},
                                   "IPAM": {"Config": [{"Subnet": "172.20.0.0/24", "Gateway": "172.20.0.1"}]}})
            if args[0] == "start":
                obj["State"]["Status"] = "running"
                return CONTAINER_ID
            if args[0] == "kill":
                return CONTAINER_ID
            self.fail(args)

        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "state.db", POLICY)
            store.register(MEMBER, spec)
            store.decide(ADMIN, spec["id"], True)
            store.attest_cpu_compatibility(ADMIN, 1, "Ivy Bridge compatibility verified")
            runtime = WebRuntime(store, Mock(), command=docker, inspector=lambda _: metadata(spec))
            runtime.preflight = Mock(return_value=True)
            with self.assertRaises(PermissionError):
                runtime.query(OTHER, spec["id"])
            runtime._start(spec, 1)
            self.assertEqual(runtime.query(MEMBER, spec["id"])["status"], "running")
            self.assertEqual(runtime.route(OTHER, spec["id"]), f"172.20.0.2:{spec['port']}")
            obj["Config"]["Labels"][REVISION] = "99"
            with self.assertRaises(PermissionError):
                runtime.route(OTHER, spec["id"])
            obj["Config"]["Labels"][REVISION] = "1"
            runtime._stop(spec)
            self.assertEqual(calls[-1], ("kill", "--signal=TERM", "--", CONTAINER_ID))
            obj["State"]["Status"] = "exited"
            obj["HostConfig"]["PortBindings"] = {"80/tcp": [{}]}
            with self.assertRaises(RuntimeRefused):
                runtime._start(spec, 1)
            self.assertEqual(sum(args[0] == "start" for args in calls), 1)

            changes = {"description": "updated", "web_access": {"scope": "groups", "entries": ["demo-group"]}}
            next_revision = store.request_spec_update(MEMBER, spec["id"], changes)
            store.decide_image_update(ADMIN, next_revision, True)
            store.attest_cpu_compatibility(ADMIN, next_revision, "Ivy Bridge compatibility verified")
            next_spec = {**spec, **changes}
            with self.assertRaises(ValueError):
                runtime.submit(MEMBER, spec["id"], "replace", revision=1)
            obj["State"]["Status"] = "running"
            with self.assertRaises(RuntimeRefused):
                runtime._start(next_spec, next_revision, replace=True)
            self.assertNotIn(("container", "rm", "--", CONTAINER_ID), calls)
            obj["State"]["Status"] = "exited"
            runtime._start(next_spec, next_revision, replace=True)
            self.assertEqual(runtime.query(MEMBER, spec["id"])["deployed_revision"], next_revision)
            calls_before_access = len(calls)
            with self.assertRaises(PermissionError):
                runtime.route(OTHER, spec["id"])
            self.assertEqual(len(calls), calls_before_access)
            group_member = Principal(OTHER.uid, OTHER.groups | {"demo-group"})
            self.assertEqual(runtime.route(group_member, spec["id"]), f"172.20.0.2:{spec['port']}")
            self.assertEqual(runtime.route(ADMIN, spec["id"]), f"172.20.0.2:{spec['port']}")
            self.assertEqual(sum(args[:2] == ("container", "rm") for args in calls), 1)

    def test_archive_checks_live_container_identity(self):
        obj = container()
        obj["Config"]["Labels"] = {LABEL: "member-app", "com.docker.compose.project": "gnuvil-member-member-app"}
        command = lambda args, **kwargs: CONTAINER_ID if args[0] == "ps" else json.dumps(obj)
        obj["State"]["Status"] = "running"
        self.assertFalse(verify_member_web_stopped("member-app", command=command))
        obj["State"]["Status"] = "exited"
        self.assertTrue(verify_member_web_stopped("member-app", command=command))
        obj["Config"]["Labels"][LABEL] = "another"
        with self.assertRaises(RuntimeRefused):
            verify_member_web_stopped("member-app", command=command)

    def test_history_distinguishes_stop_signal_and_controller_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "state.db", POLICY)
            spec = validate_spec({**SPEC, "gpu": False}, POLICY)
            store.register(MEMBER, spec)
            store.decide(ADMIN, spec["id"], True)
            runtime = WebRuntime(store, Mock(), lock_path=Path(folder) / "web.lock")
            runtime._stop = Mock(return_value=True)
            runtime._container = Mock(return_value=None)

            def immediate_thread(*, target, **kwargs):
                return Mock(start=target)

            with patch("platform_web_runtime.threading.Thread", side_effect=immediate_thread):
                runtime.submit(MEMBER, spec["id"], "stop")
            history = runtime.query(MEMBER, spec["id"])["history"]
            self.assertEqual([entry["status"] for entry in history], ["stop_requested"])
            with store.transaction() as db:
                db.execute("""INSERT INTO member_web_operations(service_id,actor_uid,action,status,requested_at)
                    VALUES (?,?,'start','pending','2026-01-01T00:00:00Z')""", (spec["id"], MEMBER.uid))
            runtime.recover_after_restart()
            result = runtime.query(MEMBER, spec["id"])
            self.assertTrue(result["operation_failed"])
            self.assertEqual([entry["status"] for entry in result["history"]], ["interrupted", "stop_requested"])
            with self.assertRaises(PermissionError):
                runtime.query(OTHER, spec["id"])
