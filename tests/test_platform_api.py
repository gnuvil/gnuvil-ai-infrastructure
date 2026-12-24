"""Registration authorization and protocol tests without Docker or GPU."""
from pathlib import Path
import json
import socket
import sqlite3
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

    def test_image_worker_retries_transient_and_escalates_unexpected(self):
        dispatcher = Dispatcher(Path(self.temp.name) / "image.db", POLICY, SECRET)
        calls = []

        class StubWorker:
            def tick(self):
                calls.append(1)
                if len(calls) == 1:
                    raise BlockingIOError()
                raise OSError("boom")

        dispatcher.run_image_worker(StubWorker())
        self.assertEqual(dispatcher.image_worker_failure, "OSError")
        self.assertIsNone(dispatcher.image_worker)
        self.assertEqual(len(calls), 2)

    def test_image_worker_transient_error_does_not_escalate(self):
        dispatcher = Dispatcher(Path(self.temp.name) / "image2.db", POLICY, SECRET)
        stop = threading.Event()
        calls = []

        class StubWorker:
            def tick(self):
                calls.append(1)
                stop.set()
                raise BlockingIOError()

        dispatcher.run_image_worker(StubWorker(), stop)
        self.assertIsNone(dispatcher.image_worker_failure)
        self.assertEqual(len(calls), 1)

    def test_dispatcher_fails_closed_before_database_creation(self):
        path = Path(self.temp.name) / "dispatcher.db"
        dispatcher = Dispatcher(path, POLICY, SECRET)
        result = dispatcher.dispatch(req("platform-list", {}, token="forged"))
        self.assertEqual(result["code"], "forbidden")
        self.assertFalse(path.exists())
        self.assertTrue(dispatcher.dispatch(req("platform-list", {}))["ok"])
        self.assertTrue(path.exists())

    def test_local_image_listing_requires_member_and_policy(self):
        from copy import deepcopy
        calls = []
        def list_images():
            calls.append(True)
            return {"ids": ["sha256:" + "f" * 64], "truncated": False}
        dispatcher = Dispatcher(Path(self.temp.name) / 'images.db', POLICY, SECRET, image_lister=list_images)
        self.assertEqual(dispatcher.dispatch(req('platform-local-images', {}, groups='outsiders'))['code'], 'forbidden')
        self.assertEqual(calls, [])
        self.assertEqual(dispatcher.dispatch(req('platform-local-images', {}))['ids'], ['sha256:' + 'f' * 64])
        policy = deepcopy(POLICY)
        policy['images']['allow_local'] = False
        disabled = Dispatcher(Path(self.temp.name) / 'disabled-images.db', policy, SECRET, image_lister=list_images)
        self.assertFalse(disabled.dispatch(req('platform-local-images', {}))['ok'])
        self.assertEqual(len(calls), 1)

    def test_notification_settings_are_private_and_strict(self):
        settings = {"lease_events": False, "service_events": True}
        self.assertTrue(self.call('platform-notification-update', settings)['ok'])
        self.assertEqual(self.call('platform-notification-settings', {})['preferences'], settings)
        self.assertFalse(any(self.call('platform-notification-settings', {}, uid='someone-else')['preferences'].values()))
        with self.assertRaises(ValueError):
            self.call('platform-notification-update', {**settings, 'owner_uid': 'someone-else'})
        with self.assertRaises(ValueError):
            self.call('platform-notification-update', {**settings, 'lease_events': 1})
        with self.assertRaises(ValueError):
            self.call('platform-notification-update', {**settings, 'job_events': True})

    def test_test_notification_requires_link_and_is_rate_limited(self):
        with self.assertRaises(ValueError):
            self.call('platform-notification-test', {})
        with self.store.transaction() as db:
            db.execute("INSERT INTO discord_links VALUES (?, ?, ?, ?)", ('member-1', '123456789012345678', 'user', '2026-01-01T00:00:00Z'))
        self.assertTrue(self.call('platform-notification-test', {})['ok'])
        with self.assertRaises(ValueError):
            self.call('platform-notification-test', {})
        with self.assertRaises(ValueError):
            self.call('platform-notification-test', {}, uid='another')

    def test_gpu_worker_is_disabled_by_default_and_missing_identity_fails_closed(self):
        from copy import deepcopy
        from unittest.mock import patch
        dispatcher = Dispatcher(Path(self.temp.name) / 'disabled-gpu.db', POLICY, SECRET)
        self.assertFalse(dispatcher.start_gpu_worker(None, {}))
        policy = deepcopy(POLICY)
        policy['gpu_jobs']['enabled'] = True
        enabled = Dispatcher(Path(self.temp.name) / 'missing-gpu.db', policy, SECRET)
        with patch('platform_identity_lookup.read_api_token', side_effect=OSError('unavailable')):
            self.assertFalse(enabled.start_gpu_worker(None, {}))
        self.assertFalse(enabled.gpu_enabled)
        self.assertFalse(Path(self.temp.name, 'missing-gpu.db').exists())

    def test_gpu_worker_recovers_then_retries_shared_lock_contention(self):
        from copy import deepcopy
        from unittest.mock import patch
        from service_runtime import ControlRefused
        policy = deepcopy(POLICY)
        policy['gpu_jobs']['enabled'] = True
        policy['gpu_jobs']['poll_seconds'] = 2
        dispatcher = Dispatcher(Path(self.temp.name) / 'gpu-worker.db', policy, SECRET)
        retried, recovered = threading.Event(), threading.Event()
        class Scheduler:
            def __init__(self, *args): self.calls = 0
            def recover_after_restart(self): recovered.set()
            def tick(self):
                self.calls += 1
                if self.calls == 1: raise ControlRefused('lock busy')
                retried.set()
        with patch('platform_identity_lookup.read_api_token', return_value='x' * 48), \
             patch('platform_identity_lookup.AuthentikMembership'), \
             patch('platform_gpu_runtime.GpuDockerRuntime'), \
             patch('platform_scheduler.Scheduler', Scheduler):
            self.assertTrue(dispatcher.start_gpu_worker(None, {}))
            try:
                self.assertTrue(recovered.wait(2))
                self.assertTrue(retried.wait(4))
                self.assertTrue(dispatcher.gpu_enabled)
            finally:
                dispatcher._gpu_stop.set()
                dispatcher._gpu_thread.join(timeout=2)
            self.assertFalse(dispatcher.gpu_enabled)

    def test_gpu_worker_retries_sqlite_busy_during_recovery_and_tick(self):
        from copy import deepcopy
        from unittest.mock import patch
        policy = deepcopy(POLICY)
        policy['gpu_jobs']['enabled'] = True
        policy['gpu_jobs']['poll_seconds'] = 2
        dispatcher = Dispatcher(Path(self.temp.name) / 'gpu-sqlite.db', policy, SECRET)
        recovered, retried = threading.Event(), threading.Event()
        class Scheduler:
            def __init__(self, *args):
                self.recoveries, self.calls = 0, 0
            def recover_after_restart(self):
                self.recoveries += 1
                if self.recoveries == 1:
                    raise sqlite3.OperationalError('database is locked')
                recovered.set()
            def tick(self):
                self.calls += 1
                if self.calls == 1:
                    raise sqlite3.OperationalError('database is locked')
                retried.set()
        with patch('platform_identity_lookup.read_api_token', return_value='x' * 48), \
             patch('platform_identity_lookup.AuthentikMembership'), \
             patch('platform_gpu_runtime.GpuDockerRuntime'), \
             patch('platform_scheduler.Scheduler', Scheduler):
            self.assertTrue(dispatcher.start_gpu_worker(None, {}))
            try:
                self.assertTrue(recovered.wait(3))
                self.assertTrue(retried.wait(6))
                self.assertTrue(dispatcher.gpu_enabled)
                self.assertIsNone(dispatcher.gpu_worker_failure)
                self.assertTrue(dispatcher._gpu_thread.is_alive())
            finally:
                dispatcher._gpu_stop.set()
                dispatcher._gpu_thread.join(timeout=2)
            self.assertFalse(dispatcher.gpu_enabled)

    def test_gpu_worker_reports_unexpected_failure(self):
        from copy import deepcopy
        from unittest.mock import patch
        policy = deepcopy(POLICY)
        policy['gpu_jobs']['enabled'] = True
        dispatcher = Dispatcher(Path(self.temp.name) / 'gpu-failure.db', policy, SECRET)
        class Scheduler:
            def __init__(self, *args): pass
            def recover_after_restart(self): pass
            def tick(self): raise RuntimeError('boom')
        with patch('platform_identity_lookup.read_api_token', return_value='x' * 48), \
             patch('platform_identity_lookup.AuthentikMembership'), \
             patch('platform_gpu_runtime.GpuDockerRuntime'), \
             patch('platform_scheduler.Scheduler', Scheduler):
            self.assertTrue(dispatcher.start_gpu_worker(None, {}))
            dispatcher._gpu_thread.join(timeout=2)
        self.assertFalse(dispatcher._gpu_thread.is_alive())
        self.assertFalse(dispatcher.gpu_enabled)
        self.assertEqual(dispatcher.gpu_worker_failure, 'RuntimeError')
        with self.assertRaises(SystemExit):
            controller_module.Server.service_actions(SimpleNamespace(controller=SimpleNamespace(platform=dispatcher)))

    def test_real_unix_socket_rechecks_identity(self):
        path = str(Path(self.temp.name) / "controller.sock")
        dispatcher = Dispatcher(Path(self.temp.name) / "socket.db", POLICY, SECRET)
        try:
            server = controller_module.Server(path, SimpleNamespace(platform=dispatcher, host_gpu_state=lambda: "idle"))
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
            self.assertFalse(send(req("platform-gpu-queue", {}))["available"])
            self.assertEqual(send(req("platform-shared-list", {}))["code"], "forbidden")
            self.assertEqual(send(req("platform-shared-change", {"action": "run", "id": "1"}))["code"], "forbidden")
            self.assertFalse(send(req("platform-shared-list", {}, groups="gnuvil-admins"))["available"])
            self.assertEqual(send(req("platform-gpu-request", {"id": "missing", "minutes": 60}))["code"], "gpu_unavailable")
            from test_platform_discord import FakeOAuth
            dispatcher.discord_oauth = FakeOAuth()
            self.assertTrue(send(req("platform-discord-status", {}))["configured"])
            self.assertTrue(send(req("platform-discord-begin", {}))["ok"])
            self.assertEqual(send(req("platform-discord-begin", {}, groups="outsiders"))["code"], "forbidden")
            dispatcher.image_lister = lambda: {"ids": ["sha256:" + "f" * 64], "truncated": False}
            self.assertEqual(send(req("platform-local-images", {}))["ids"], ["sha256:" + "f" * 64])
            self.assertEqual(send(req("platform-local-images", {}, groups="outsiders"))["code"], "forbidden")
            self.assertTrue(send(req("platform-register", {"spec": SPEC}))["ok"])
            result = send(req("platform-decide", {"id": SPEC["id"], "approved": True}))
            self.assertEqual(result["code"], "forbidden")
            admin = {"uid": "admin", "groups": "gnuvil-admins"}
            self.assertTrue(send(req("platform-decide", {"id": SPEC["id"], "approved": True}, **admin))["ok"])
            attestation = {"revision": 1, "cpu_evidence": "Ivy Bridge AVX dependencies reviewed", "gpu_evidence": "V100 sm_70 CUDA support verified"}
            self.assertEqual(send(req("platform-gpu-attest", attestation))["code"], "forbidden")
            self.assertTrue(send(req("platform-gpu-attest", attestation, **admin))["ok"])
            self.assertEqual(send(req("platform-catalog", {}, uid="other"))["services"][0]["id"], SPEC["id"])
            settings = {"id": SPEC["id"], "changes": {"cpus": 2}}
            self.assertEqual(send(req("platform-update-settings", settings, uid="other"))["code"], "forbidden")
            request_id = send(req("platform-update-settings", settings))["revision"]
            self.assertTrue(send(req("platform-decide-image", {"revision": request_id, "approved": True}, **admin))["ok"])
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
            self.assertEqual(send(req("platform-register", {"spec": job}))["code"], "invalid")
            for action, data in (("platform-cpu-submit", {"id": SPEC["id"], "request_key": "socket-test-request-1"}),
                                 ("platform-cpu-history", {}), ("platform-preview-cpu", {"revision": revision}),
                                 ("platform-web-start", {"id": SPEC["id"]})):
                with self.subTest(retired=action):
                    self.assertFalse(send(req(action, data, **admin))["ok"])
            deletion = send(req("platform-delete-request", {"id": SPEC["id"], "reason": "끝난 실험"}))
            self.assertTrue(deletion["ok"])
            args = {"request_id": deletion["request_id"], "approved": True}
            self.assertEqual(send(req("platform-delete-decide", args))["code"], "forbidden")
            self.assertTrue(send(req("platform-delete-decide", args, **admin))["ok"])
            self.assertNotIn(SPEC["id"], [entry["id"] for entry in send(req("platform-catalog", {}))["services"]])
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

    def test_catalog_exposes_only_approved_public_metadata(self):
        self.call("platform-register", {"spec": {**SPEC, "environment": {"PRIVATE": "hidden-value"}}})
        self.assertEqual(self.call("platform-catalog", {}, uid="other")["services"], [])
        self.call("platform-decide", {"id": SPEC["id"], "approved": True}, uid="admin", groups="gnuvil-admins")
        result = self.call("platform-catalog", {}, uid="other")
        self.assertEqual(result["services"][0]["owner_uid"], "member-1")
        self.assertNotIn("hidden-value", json.dumps(result))
        self.assertNotIn("image", result["services"][0])
        with self.assertRaises(PermissionError):
            self.call("platform-catalog", {}, groups="gnuvil-members-extra")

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
