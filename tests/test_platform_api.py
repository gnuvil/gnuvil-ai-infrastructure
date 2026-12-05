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
        settings = {"job_events": True, "lease_events": False, "service_events": True}
        self.assertTrue(self.call('platform-notification-update', settings)['ok'])
        self.assertEqual(self.call('platform-notification-settings', {})['preferences'], settings)
        self.assertFalse(any(self.call('platform-notification-settings', {}, uid='someone-else')['preferences'].values()))
        with self.assertRaises(ValueError):
            self.call('platform-notification-update', {**settings, 'owner_uid': 'someone-else'})
        with self.assertRaises(ValueError):
            self.call('platform-notification-update', {**settings, 'job_events': 1})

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

    def test_cpu_worker_is_disabled_by_default_and_missing_identity_fails_closed(self):
        from copy import deepcopy
        from unittest.mock import patch
        dispatcher = Dispatcher(Path(self.temp.name) / 'disabled.db', POLICY, SECRET)
        self.assertFalse(dispatcher.start_cpu_worker())
        policy = deepcopy(POLICY)
        policy['cpu_jobs']['enabled'] = True
        enabled = Dispatcher(Path(self.temp.name) / 'missing.db', policy, SECRET)
        with patch('platform_identity_lookup.read_api_token', side_effect=OSError('unavailable')):
            self.assertFalse(enabled.start_cpu_worker())
        self.assertFalse(enabled.cpu_enabled)
        self.assertFalse(Path(self.temp.name, 'missing.db').exists())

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

    def test_cpu_worker_retries_lock_contention(self):
        from copy import deepcopy
        from unittest.mock import patch
        policy = deepcopy(POLICY)
        policy['cpu_jobs']['enabled'] = True
        policy['cpu_jobs']['poll_seconds'] = 2
        dispatcher = Dispatcher(Path(self.temp.name) / 'retry.db', policy, SECRET)
        retried = threading.Event()
        class Scheduler:
            def __init__(self, *args): self.calls = 0
            def recover_after_restart(self): pass
            def tick(self):
                self.calls += 1
                if self.calls == 1: raise BlockingIOError('busy')
                retried.set()
        with patch('platform_identity_lookup.read_api_token', return_value='x' * 48), \
             patch('platform_identity_lookup.AuthentikMembership'), \
             patch('platform_cpu_runtime.CpuDockerRuntime'), \
             patch('platform_cpu_jobs.CpuScheduler', Scheduler):
            self.assertTrue(dispatcher.start_cpu_worker())
            try:
                self.assertTrue(retried.wait(4))
                self.assertTrue(dispatcher.cpu_enabled)
            finally:
                dispatcher._cpu_stop.set()
                dispatcher._cpu_thread.join(timeout=2)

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
            self.assertFalse(send(req("platform-gpu-queue", {}))["available"])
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
            self.assertTrue(send(req("platform-register", {"spec": job}))["ok"])
            self.assertTrue(send(req("platform-decide", {"id": "cpu-job", "approved": True}, **admin))["ok"])
            with dispatcher._store.connect() as db:
                job_revision = db.execute("SELECT id FROM service_revisions WHERE service_id='cpu-job'").fetchone()[0]
            dispatcher.inspector = lambda _: metadata(job)
            preview = send(req("platform-preview-cpu", {"revision": job_revision}))
            self.assertFalse(preview["preview"]["executable"])
            self.assertIn("network_mode: none", preview["preview"]["compose"])
            dispatcher.cpu_runtime = SimpleNamespace(logs=lambda _: "simulated log")
            dispatcher.cpu_enabled = True
            attest = {"revision": job_revision, "evidence": "Ivy Bridge AVX compatibility checked"}
            self.assertEqual(send(req("platform-cpu-attest", attest))["code"], "forbidden")
            self.assertTrue(send(req("platform-cpu-attest", attest, **admin))["ok"])
            submitted = send(req("platform-cpu-submit", {"id": "cpu-job", "request_key": "socket-test-request-1"}))
            self.assertTrue(submitted["ok"])
            run_id = submitted["run_id"]
            self.assertEqual(send(req("platform-cpu-cancel", {"run_id": run_id}, uid="other"))["code"], "forbidden")
            from contextlib import nullcontext
            from platform_cpu_jobs import CpuJobs
            dispatcher.cpu_runtime = SimpleNamespace(exclusive=lambda: nullcontext(),
                observe=lambda run: {"id": run["container_id"], "state": "exited", "exit_code": 0})
            jobs = CpuJobs(dispatcher._store)
            jobs.reserve_next()
            jobs.mark_running(run_id, 'a' * 64)
            jobs.recover_after_restart()
            self.assertEqual(send(req("platform-cpu-recover", {"run_id": run_id}))["code"], "forbidden")
            self.assertTrue(send(req("platform-cpu-recover", {"run_id": run_id}, **admin))["ok"])
            query = {"service": "cpu-job", "status": "completed", "from": "", "to": "", "page": 1}
            self.assertEqual(send(req("platform-cpu-history", query))["items"][0]["id"], run_id)
            self.assertEqual(send(req("platform-cpu-history", query, uid="other"))["items"], [])
            second = send(req("platform-cpu-submit", {"id": "cpu-job", "request_key": "socket-test-request-2"}))["run_id"]
            jobs.reserve_next()
            jobs.block_before_start(second, 'preflight_failed')
            self.assertEqual(send(req("platform-cpu-retry", {"run_id": second}, uid="other"))["code"], "forbidden")
            self.assertTrue(send(req("platform-cpu-retry", {"run_id": second}))["ok"])
            self.assertTrue(send(req("platform-cpu-cancel", {"run_id": second}))["ok"])
            deletion = send(req("platform-delete-request", {"id": "cpu-job", "reason": "끝난 실험"}))
            self.assertTrue(deletion["ok"])
            args = {"request_id": deletion["request_id"], "approved": True}
            self.assertEqual(send(req("platform-delete-decide", args))["code"], "forbidden")
            self.assertTrue(send(req("platform-delete-decide", args, **admin))["ok"])
            self.assertNotIn("cpu-job", [entry["id"] for entry in send(req("platform-catalog", {}))["services"]])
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
