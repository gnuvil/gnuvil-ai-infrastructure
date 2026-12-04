"""Registration authorization and protocol tests without Docker or GPU."""
from pathlib import Path
import json
import socket
import threading
from types import SimpleNamespace
import tempfile
import unittest

from test_platform_state import POLICY, SPEC
from platform_api import Dispatcher, handle
from platform_state import Store
from test_portal import controller_module

SECRET = "s" * 48


def req(action, data, uid="member-1", groups="gnuvil-members", token=SECRET):
    return {"action": action, "data": data, "identity": {"uid": uid, "groups": groups, "token": token}}


class PlatformApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "state.db", POLICY)

    def call(self, action, data, **identity):
        return handle(self.store, req(action, data, **identity), SECRET)

    def test_dispatcher_fails_closed_before_database_creation(self):
        path = Path(self.temp.name) / "dispatcher.db"
        dispatcher = Dispatcher(path, POLICY, SECRET)
        result = dispatcher.dispatch(req("platform-list", {}, token="forged"))
        self.assertEqual(result["code"], "forbidden")
        self.assertFalse(path.exists())
        self.assertTrue(dispatcher.dispatch(req("platform-list", {}))["ok"])
        self.assertTrue(path.exists())

    def test_real_unix_socket_rechecks_identity(self):
        path = str(Path(self.temp.name) / "controller.sock")
        dispatcher = Dispatcher(Path(self.temp.name) / "socket.db", POLICY, SECRET)
        try:
            server = controller_module.Server(path, SimpleNamespace(platform=dispatcher))
        except PermissionError:
            self.skipTest("Sandbox denies Unix socket binding")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def send(payload):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.connect(path)
                    client.sendall(json.dumps(payload).encode() + b"\n")
                    with client.makefile("rb") as stream:
                        return json.loads(stream.readline())
            self.assertEqual(send(req("platform-list", {}, token="forged"))["code"], "forbidden")
            self.assertTrue(send(req("platform-register", {"spec": SPEC}))["ok"])
            result = send(req("platform-decide", {"id": SPEC["id"], "approved": True}))
            self.assertEqual(result["code"], "forbidden")
            admin = {"uid": "admin", "groups": "gnuvil-admins"}
            self.assertTrue(send(req("platform-decide", {"id": SPEC["id"], "approved": True}, **admin))["ok"])
            image = "ghcr.io/gnuvil/example:2.0@sha256:" + "b" * 64
            revision = send(req("platform-update-image", {"id": SPEC["id"], "image": image}))["revision"]
            self.assertEqual(send(req("platform-decide-image", {"revision": revision, "approved": True}))["code"], "forbidden")
            self.assertTrue(send(req("platform-decide-image", {"revision": revision, "approved": True}, **admin))["ok"])
            from test_platform_image import metadata
            dispatcher.inspector = lambda _: metadata({**SPEC, "image": image})
            result = send(req("platform-inspect-image", {"revision": revision}))
            self.assertTrue(result["ok"])
            self.assertFalse(result["plan"]["executable"])
            self.assertEqual(send(req("platform-inspect-image", {"revision": revision}, uid="other"))["code"], "forbidden")
            job = {**SPEC, "id": "cpu-job", "mode": "job", "gpu": False, "port": None}
            self.assertTrue(send(req("platform-register", {"spec": job}))["ok"])
            self.assertTrue(send(req("platform-decide", {"id": "cpu-job", "approved": True}, **admin))["ok"])
            with dispatcher._store.connect() as db:
                job_revision = db.execute("SELECT id FROM service_revisions WHERE service_id='cpu-job'").fetchone()[0]
            dispatcher.inspector = lambda _: metadata(job)
            preview = send(req("platform-preview-cpu", {"revision": job_revision}))
            self.assertFalse(preview["preview"]["executable"])
            self.assertIn("network_mode: none", preview["preview"]["compose"])
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    def test_member_registers_but_only_admin_can_approve(self):
        self.call("platform-register", {"spec": SPEC})
        with self.assertRaises(PermissionError):
            self.call("platform-decide", {"id": SPEC["id"], "approved": True})
        self.call("platform-decide", {"id": SPEC["id"], "approved": True}, uid="admin", groups="gnuvil-admins")
        self.assertEqual(self.call("platform-list", {})["services"][0]["status"], "approved")

    def test_member_sees_only_own_registration(self):
        self.call("platform-register", {"spec": SPEC})
        self.assertEqual(self.call("platform-list", {}, uid="other")["services"], [])
        self.assertEqual(len(self.call("platform-list", {}, uid="admin", groups="gnuvil-admins")["services"]), 1)

    def test_group_names_are_exact_and_token_required(self):
        for identity in ({"groups": "gnuvil-admins-extra"}, {"groups": "gnuvil-memberships"},
                         {"token": "wrong"}, {"uid": "other\nuser"}, {"groups": "gnuvil-members||x"}):
            with self.subTest(identity=identity), self.assertRaises(PermissionError):
                self.call("platform-list", {}, **identity)
        self.assertEqual(self.call("platform-list", {}, groups="gnuvil-members|gnuvil-admins")["role"], "admin")

    def test_client_cannot_supply_owner_or_extra_arguments(self):
        for data in ({"spec": {**SPEC, "owner_uid": "someone"}}, {"spec": SPEC, "owner_uid": "someone"}):
            with self.assertRaises(ValueError):
                self.call("platform-register", data)
        with self.assertRaises(ValueError):
            handle(self.store, {**req("platform-list", {}), "extra": True}, SECRET)

    def test_duplicate_registration_has_safe_error(self):
        self.call("platform-register", {"spec": SPEC})
        with self.assertRaisesRegex(ValueError, "이미 사용 중"):
            self.call("platform-register", {"spec": SPEC})


if __name__ == "__main__":
    unittest.main()
