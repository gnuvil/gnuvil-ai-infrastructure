"""Tests for unused/idle GPU lease tracking, warnings, grace limits and safe auto-return."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]

from discord_messages import action_embed, notice_embed
from discord_outbox import Outbox
from member_gpu_lifecycle import WorkGate, lifecycle_listener
import platform_ui
from platform_api import Dispatcher
from platform_discord_control import ButtonRefused, DiscordLeaseControls
from platform_gpu_queue import GpuQueue
from platform_scheduler import Scheduler
from platform_state import IdleGraceRefused, Store, timestamp, validate_policy
from service_runtime import ControlRefused, probe, validated_activity
from test_platform_discord_control import Membership
from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC, attest_gpu
from test_portal import web


def load_module(name, relative_path):
    path = ROOT / relative_path
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    old_path = list(sys.path)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = old_path
    return module


with patch.dict(sys.modules, {"serve.server_parts.base": SimpleNamespace(CTX_SLACK=512)}):
    STRATA_GATEWAY = load_module("strata_gateway_test", "services/strata/gateway.py")
POLYSTRATA_GATEWAY = load_module("polystrata_gateway_test", "services/polystrata/gateway.py")
COMFY_LIFECYCLE = load_module("comfy_idle_lifecycle_test", "services/comfyui/gnuvil_lifecycle/lifecycle.py")
STUDIO_LIFECYCLE = load_module("studio_idle_lifecycle_test", "services/studio/app/backend/app/services/lifecycle.py")


class ActivityRuntime:
    """Deterministic runtime double with explicit lifecycle activity and cooperative drain."""

    def __init__(self):
        self.builtins = {"strata": "Strata", "polystrata": "PolyStrata", "comfyui": "ComfyUI · Image AI Studio",
                         "gpu-smoke": "GPU 진단 (gpu-smoke)"}
        self.idle = True
        self.ready = "ready"
        self.matches = True
        self.kind_by_service = {"builtin:gpu-smoke": "job"}
        self.busy = False
        self.work_count = 0
        self.work_idle_seconds = None
        self.drain_state = "idle"
        self.stop_result = True
        self.begin_error = None
        self.begin_hook = None
        self.resumed = 0
        self.stopped = 0

    def exclusive(self):
        return nullcontext()

    def gpu_idle(self):
        return self.idle

    def is_current_member(self, uid):
        return True

    def preflight(self, lease):
        return True

    def start(self, lease):
        target = lease.get("builtin", lease["service_id"])
        return {"targets": {target: ["a" * 64, "sha256:" + "b" * 64, "2026-12-06T00:00:00+00:00"]}}

    def lease_workload_matches(self, service_id, lease_id):
        return self.matches

    def readiness(self, service_id, lease_id):
        return self.ready

    def work_result(self, service_id, lease_id):
        return "running" if self.stopped == 0 else "completed"

    def observe_activity(self, service_id, lease_id):
        kind = self.kind_by_service.get(service_id, "service")
        if kind == "job":
            return {"kind": "job", "busy": True, "work_counts": {}, "work_idle_seconds": {}}
        counts = {"primary": self.work_count}
        idles = {"primary": 0 if self.busy else (self.work_idle_seconds or 0)} if self.work_count > 0 else {}
        return {"kind": "service", "busy": self.busy, "work_counts": counts, "work_idle_seconds": idles}

    def begin_idle_return(self, service_id, lease_id):
        if self.begin_hook is not None:
            self.begin_hook()
        if self.begin_error is not None:
            raise self.begin_error
        sample = self.observe_activity(service_id, lease_id)
        if sample["kind"] == "job":
            return "exempt", None
        if sample["busy"]:
            return "busy", sample
        return "drained", sample

    def cancel_idle_return(self, service_id, lease_id):
        self.resumed += 1

    def drain(self, service_id, lease_id):
        return "busy" if self.busy else self.drain_state

    def stop(self, service_id, lease_id):
        if self.stop_result:
            self.stopped += 1
        return self.stop_result


class ServiceActivitySignalTests(unittest.IsolatedAsyncioTestCase):
    async def test_strata_ignores_page_and_model_polls_and_counts_only_inference(self):
        from aiohttp import ClientSession, web as aio_web
        from aiohttp.test_utils import TestClient as AioClient, TestServer

        state = {"loaded": False, "processing": False}
        async def health(_):
            return aio_web.json_response({"loaded": state["loaded"], "api_key": True})

        async def slots(_):
            return aio_web.json_response([{"is_processing": state["processing"]}])

        async def v1_models(_):
            return aio_web.json_response({"data": [{"id": "qwen4"}]})

        async def completions(_):
            return aio_web.json_response({"choices": []})

        backend = aio_web.Application()
        backend.add_routes([
            aio_web.get("/health", health),
            aio_web.get("/slots", slots),
            aio_web.get("/v1/models", v1_models),
            aio_web.post("/v1/chat/completions", completions),
        ])
        upstream = TestServer(backend)
        await upstream.start_server()
        self.addAsyncCleanup(upstream.close)

        session = ClientSession()
        self.addAsyncCleanup(session.close)
        with patch.object(STRATA_GATEWAY, "BACKEND", str(upstream.make_url("/")).rstrip("/")):
            auth = {"Authorization": "Bearer secret-key"}
            gateway = STRATA_GATEWAY.Gateway(session, "secret-key", {"qwen4": (Path("standard.json"), 4096)})
            public = aio_web.Application()
            public.router.add_get("/health", gateway.health)
            public.router.add_get("/v1/models", gateway.models_response)
            public.router.add_post("/v1/chat/completions", gateway.relay)
            control = aio_web.Application()
            control.router.add_get("/state", gateway.control)
            control.router.add_post("/drain", gateway.control)
            control.router.add_post("/resume", gateway.control)

            pub_client = AioClient(TestServer(public))
            ctl_client = AioClient(TestServer(control))
            await pub_client.start_server()
            await ctl_client.start_server()
            self.addAsyncCleanup(pub_client.close)
            self.addAsyncCleanup(ctl_client.close)

            # Boot phase (loaded=False): busy for startup safety, but never counted as user work.
            boot = await (await ctl_client.get("/state")).json()
            self.assertFalse(boot["ready"])
            self.assertEqual(boot["activity"]["work_count"], 0)

            state["loaded"] = True
            self.assertEqual((await pub_client.get("/health")).status, 200)
            self.assertEqual((await pub_client.get("/v1/models")).status, 401)
            self.assertEqual((await pub_client.get("/v1/models", headers=auth)).status, 200)
            after_polls = await (await ctl_client.get("/state")).json()
            self.assertTrue(after_polls["ready"])
            self.assertFalse(after_polls["busy"])
            self.assertEqual(after_polls["activity"]["work_count"], 0)
            self.assertIsNone(after_polls["activity"]["work_idle_seconds"])
            validated_activity(after_polls["activity"])

            # Non-holding drain refuses while a slot is busy, without latching drained=True.
            state["processing"] = True
            busy_drain = await (await ctl_client.post("/drain", json={})).json()
            self.assertTrue(busy_drain["busy"])
            self.assertFalse(busy_drain["drained"])
            self.assertEqual(busy_drain["activity"]["work_count"], 1)
            state["processing"] = False

            # Short inference finishing between polls increments work_count and reports idle age.
            self.assertEqual((await pub_client.post("/v1/chat/completions", headers=auth, json={"messages": []})).status, 200)
            after_infer = await (await ctl_client.get("/state")).json()
            self.assertFalse(after_infer["busy"])
            self.assertEqual(after_infer["activity"]["work_count"], 2)
            self.assertIsInstance(after_infer["activity"]["work_idle_seconds"], int)

    async def test_polystrata_counts_model_switch_and_inference_not_status_polls(self):
        from aiohttp import ClientSession, web as aio_web
        from aiohttp.test_utils import TestClient as AioClient, TestServer

        allowed = sorted(p["id"] for p in POLYSTRATA_GATEWAY.PRESETS.values())
        first_model, second_model = allowed[0], allowed[-1]
        current = {"id": first_model}

        async def api_models(_):
            rows = [{"id": mid, "display_name": mid, "backend": "qwen4", "context": 32768,
                     "status": "loaded" if mid == current["id"] else "available", "multimodal": False}
                    for mid in allowed]
            return aio_web.json_response({"models": rows, "current": current["id"]})

        async def load_model(request):
            body = await request.json()
            current["id"] = body["model"]
            return aio_web.json_response({"ok": True})

        async def poly_health(_):
            return aio_web.json_response({"loaded": True, "api_key": True})

        async def poly_slots(_):
            return aio_web.json_response([{"is_processing": False, "queued_requests": 0}])

        async def poly_v1_models(_):
            return aio_web.json_response({"data": []})

        async def poly_completions(_):
            return aio_web.json_response({"choices": []})

        backend = aio_web.Application()
        backend.add_routes([
            aio_web.get("/health", poly_health),
            aio_web.get("/slots", poly_slots),
            aio_web.get("/api/models", api_models),
            aio_web.post("/api/models/load", load_model),
            aio_web.get("/v1/models", poly_v1_models),
            aio_web.post("/v1/chat/completions", poly_completions),
        ])
        upstream = TestServer(backend)
        await upstream.start_server()
        self.addAsyncCleanup(upstream.close)

        session = ClientSession()
        self.addAsyncCleanup(session.close)
        auth = {"Authorization": "Bearer secret-key"}
        with patch.object(POLYSTRATA_GATEWAY, "BACKEND", str(upstream.make_url("/")).rstrip("/")):
            gateway = POLYSTRATA_GATEWAY.Gateway(session, "secret-key")
            public = aio_web.Application()
            public.router.add_get("/health", gateway.health)
            public.router.add_get("/api/models", gateway.models)
            public.router.add_post("/api/models/load", gateway.load)
            public.router.add_get("/v1/models", gateway.relay)
            public.router.add_post("/v1/chat/completions", gateway.relay)
            control = aio_web.Application()
            control.router.add_get("/state", gateway.control)

            pub_client = AioClient(TestServer(public))
            ctl_client = AioClient(TestServer(control))
            await pub_client.start_server()
            await ctl_client.start_server()
            self.addAsyncCleanup(pub_client.close)
            self.addAsyncCleanup(ctl_client.close)

            await pub_client.get("/health")
            await pub_client.get("/api/models", headers=auth)
            await pub_client.get("/v1/models", headers=auth)
            # Selecting the already-loaded model performs no switch and is not counted.
            same = await pub_client.post("/api/models/load", headers=auth, json={"model": first_model})
            self.assertEqual(same.status, 200)
            idle_state = await (await ctl_client.get("/state")).json()
            self.assertEqual(idle_state["activity"]["work_count"], 0)

            if second_model != first_model:
                switched = await pub_client.post("/api/models/load", headers=auth, json={"model": second_model})
                self.assertEqual(switched.status, 202)
                await gateway.switch_task
                after_switch = await (await ctl_client.get("/state")).json()
                self.assertEqual(after_switch["activity"]["work_count"], 1)

            infer = await pub_client.post("/v1/chat/completions", headers=auth, json={"messages": []})
            self.assertEqual(infer.status, 200)
            after_infer = await (await ctl_client.get("/state")).json()
            self.assertGreaterEqual(after_infer["activity"]["work_count"], 1)
            validated_activity(after_infer["activity"])

    async def test_studio_and_comfyui_ignore_non_work_requests_and_track_jobs(self):
        STUDIO_LIFECYCLE.drained = False
        STUDIO_LIFECYCLE.inflight = 0
        STUDIO_LIFECYCLE.work_inflight = 0
        STUDIO_LIFECYCLE.idle_since = None
        STUDIO_LIFECYCLE.work_count = 0
        STUDIO_LIFECYCLE.last_work_end = None
        STUDIO_LIFECYCLE.was_work_busy = False
        queue = {"current": None, "queued": []}
        app_mod = ModuleType("app")
        services_mod = ModuleType("app.services")
        services_mod.queue_service = SimpleNamespace(
            get_queue_snapshot=lambda: queue,
            get_activity=lambda: {"active_users": [], "unknown_running": 0, "unknown_queued": 0},
        )
        app_mod.services = services_mod
        with patch.dict(sys.modules, {"app": app_mod, "app.services": services_mod}):
            async def ok_app(scope, receive, send):
                await send({"type": "http.response.start", "status": 200, "headers": []})

            middleware = STUDIO_LIFECYCLE.AdmissionMiddleware(ok_app)
            sent = []
            async def send(msg):
                sent.append(msg)
            # Status GET and gallery DELETE must never count as GPU generation work.
            await middleware({"type": "http", "method": "GET", "path": "/api/queue"}, None, send)
            await middleware({"type": "http", "method": "POST", "path": "/api/gallery/delete"}, None, send)
            st = STUDIO_LIFECYCLE.state()
            self.assertEqual(st["activity"]["work_count"], 0)
            self.assertIsNone(st["activity"]["work_idle_seconds"])

            # Enqueue + finish a generation job between polls.
            STUDIO_LIFECYCLE.record_work(started=True)
            STUDIO_LIFECYCLE.record_work(finished=True)
            st_after = STUDIO_LIFECYCLE.state()
            self.assertEqual(st_after["activity"]["work_count"], 1)
            self.assertEqual(st_after["activity"]["work_idle_seconds"], 0)
            validated_activity(st_after["activity"])

        # ComfyUI QueueLifecycle tracks queued prompts and ignores status reads.
        import threading
        prompt_queue = SimpleNamespace(
            mutex=threading.RLock(), queue=[], currently_running={},
            put=lambda item: None, get_tasks_remaining=lambda: 0,
        )
        server = SimpleNamespace(prompt_queue=prompt_queue, queue_updated=lambda: None)
        comfy = COMFY_LIFECYCLE.QueueLifecycle(server)
        self.assertEqual(comfy.state()["activity"]["work_count"], 0)
        comfy.put((1, "prompt-1"))
        after_put = comfy.state()
        self.assertEqual(after_put["activity"]["work_count"], 1)
        validated_activity(after_put["activity"])

    def test_member_gpu_work_gate_tracks_short_work_and_non_holding_drain(self):
        gate = WorkGate()
        gate.mark_ready()
        with lifecycle_listener(gate, address="127.0.0.1", port=0) as port:
            target = {"probe_url": f"http://127.0.0.1:{port}"}
            initial = probe(target)
            self.assertEqual(initial["activity"]["work_count"], 0)
            with gate.work():
                during = probe(target, "drain")
                self.assertTrue(during["busy"])
                self.assertFalse(during["drained"])
                self.assertEqual(during["activity"]["work_count"], 1)
            finished = probe(target)
            self.assertFalse(finished["busy"])
            self.assertEqual(finished["activity"]["work_count"], 1)
            self.assertIsInstance(finished["activity"]["work_idle_seconds"], int)
            drained = probe(target, "drain")
            self.assertTrue(drained["drained"])
            resumed = probe(target, "resume")
            self.assertFalse(resumed["drained"])


class IdlePolicyAndSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = datetime(2026, 12, 6, 3, 0, tzinfo=timezone.utc)
        self.discord = "123456789012345678"

    def make_env(self, *, auto_return=False, overrides=None, link_discord=True):
        policy = deepcopy(POLICY)
        policy["leases"]["idle"]["auto_return_enabled"] = auto_return
        if overrides:
            for key, value in overrides.items():
                policy["leases"]["idle"][key] = value
        name = f"db-{id(policy)}.sqlite3"
        store = Store(Path(self.tmp.name) / name, policy)
        runtime = ActivityRuntime()
        scheduler = Scheduler(store, runtime)
        queue = GpuQueue(store, available=True, builtins=runtime.builtins)
        membership = Membership()
        controls = DiscordLeaseControls(store, membership, "s" * 48)
        client = Mock()
        outbox = Outbox(store, client, controls, portal_origin="https://ai.gnuvil.org")
        if link_discord:
            store.set_notification_preferences(MEMBER, {"lease_events": True, "service_events": False})
            with store.transaction() as db:
                db.execute("INSERT INTO discord_links VALUES (?, ?, ?, ?)",
                           (MEMBER.uid, self.discord, "member1", timestamp(self.now)))
        return store, runtime, scheduler, queue, controls, client, outbox

    def start_lease(self, store, runtime, scheduler, queue, service="builtin:strata", minutes=120, startup_minutes=0):
        with patch("platform_gpu_queue.utcnow", return_value=self.now):
            lease_id = queue.request(MEMBER, service, minutes)
        if startup_minutes:
            runtime.ready = "starting"
            scheduler.tick(self.now)
            runtime.ready = "ready"
            scheduler.tick(self.now + timedelta(minutes=startup_minutes))
        else:
            scheduler.tick(self.now)
            scheduler.tick(self.now)
        with closing(store.connect()) as db:
            db.execute("DELETE FROM discord_outbox")
        return lease_id

    def activity(self, store, lease_id):
        with closing(store.connect()) as db:
            return db.execute("SELECT * FROM gpu_lease_activity WHERE lease_id=?", (lease_id,)).fetchone()

    def lease(self, store, lease_id):
        with closing(store.connect()) as db:
            return db.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()

    def test_policy_validation_enforces_idle_bounds_and_defaults(self):
        legacy = deepcopy(POLICY)
        legacy["leases"].pop("idle", None)
        normalized = validate_policy(legacy)
        self.assertFalse(normalized["leases"]["idle"]["auto_return_enabled"])
        self.assertEqual(normalized["leases"]["idle"]["unused_without_waiters"],
                         {"warn_minutes": 10, "return_minutes": 30})
        self.assertEqual(normalized["leases"]["idle"]["unused_with_waiters"],
                         {"warn_minutes": 10, "return_minutes": 20})
        self.assertEqual(normalized["leases"]["idle"]["idle_without_waiters"],
                         {"warn_minutes": 60, "return_minutes": None})
        self.assertEqual(normalized["leases"]["idle"]["idle_with_waiters"],
                         {"warn_minutes": 20, "return_minutes": 40})

        bad = deepcopy(POLICY)
        bad["leases"]["idle"]["unused_with_waiters"] = {"warn_minutes": 20, "return_minutes": 20}
        with self.assertRaises(ValueError):
            validate_policy(bad)

    def test_v31_migration_preserves_existing_leases_and_resets_ready_clock_to_upgrade_time(self):
        store, _, _, queue, _, _, _ = self.make_env(auto_return=True)
        with patch("platform_gpu_queue.utcnow", return_value=self.now - timedelta(minutes=25)):
            lease_id = queue.request(MEMBER, "builtin:strata", 120)
        old_start = self.now - timedelta(minutes=25)
        with store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', started_at=?, expires_at=? WHERE id=?",
                       (timestamp(old_start), timestamp(old_start + timedelta(minutes=120)), lease_id))
            db.execute("DROP TABLE gpu_lease_activity")
            db.execute("PRAGMA user_version=31")
        with patch("platform_state.utcnow", return_value=self.now):
            migrated = Store(store.path, store.policy)
        with closing(migrated.connect()) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 33)
            row = db.execute("SELECT ready_at, first_used_at FROM gpu_lease_activity WHERE lease_id=?",
                             (lease_id,)).fetchone()
            self.assertEqual(row["ready_at"], timestamp(self.now))
            self.assertIsNone(row["first_used_at"])

    def test_unused_timer_starts_from_ready_and_default_policy_warns_without_auto_returning(self):
        store, runtime, scheduler, queue, _, client, outbox = self.make_env(auto_return=False)
        # Service takes 7 minutes to become ready; unused clock must start at t+7m, not t+0m.
        lease_id = self.start_lease(store, runtime, scheduler, queue, startup_minutes=7)
        scheduler.tick(self.now + timedelta(minutes=16))  # Only 9m since ready.
        self.assertIsNone(self.activity(store, lease_id)["warning_kind"])

        scheduler.tick(self.now + timedelta(minutes=17))  # 10m since ready.
        act = self.activity(store, lease_id)
        self.assertEqual(act["warning_kind"], "unused")
        self.assertIsNone(act["return_at"])
        self.assertTrue(outbox.deliver_one(self.now + timedelta(minutes=17)))
        embed = client.send_dm.call_args.kwargs["embeds"][0]
        self.assertIn("아직 사용되지 않았습니다", embed["title"])
        labels = [b["label"] for b in client.send_dm.call_args.kwargs["buttons"]]
        self.assertIn("계속 사용할게요", labels)
        self.assertIn("지금 반환하기", labels)

        # Even 45 minutes after ready, auto_return_enabled=False never returns the lease.
        scheduler.tick(self.now + timedelta(minutes=52))
        self.assertEqual(self.lease(store, lease_id)["status"], "ready")

    def test_short_work_between_polls_records_usage_and_clears_warnings_automatically(self):
        store, runtime, scheduler, queue, _, client, outbox = self.make_env(auto_return=True)
        lease_id = self.start_lease(store, runtime, scheduler, queue)

        scheduler.tick(self.now + timedelta(minutes=10))
        self.assertEqual(self.activity(store, lease_id)["warning_kind"], "unused")

        # Short inference ran and finished 2 seconds before the next poll (busy=False at poll time).
        runtime.work_count = 1
        runtime.work_idle_seconds = 2
        poll_at = self.now + timedelta(minutes=11)
        scheduler.tick(poll_at)
        act = self.activity(store, lease_id)
        self.assertEqual(act["first_used_at"], timestamp(poll_at - timedelta(seconds=2)))
        self.assertEqual(act["last_used_at"], timestamp(poll_at - timedelta(seconds=2)))
        self.assertIsNone(act["warning_kind"])
        self.assertIsNone(act["return_at"])
        # Undelivered idle notice was cancelled as stale when work began.
        self.assertFalse(outbox.deliver_one(poll_at))
        client.send_dm.assert_not_called()

    def test_unused_without_waiters_warns_at_10m_25m_and_auto_returns_at_30m_with_early_opening_notice(self):
        store, runtime, scheduler, queue, _, client, outbox = self.make_env(auto_return=True)
        store.set_notification_preferences(OTHER, {"lease_events": True, "service_events": False})
        with store.transaction() as db:
            db.execute("INSERT INTO discord_links VALUES (?, ?, ?, ?)",
                       (OTHER.uid, "987654321098765432", "member2", timestamp(self.now)))
        # Next confirmed reservation 95 minutes out: early auto-return at 30m opens a usable gap!
        from platform_state import KST
        booked_time = (self.now + timedelta(hours=2)).astimezone(KST).strftime("%Y-%m-%dT%H:%M")
        with patch("platform_gpu_queue.utcnow", return_value=self.now):
            queue.request(OTHER, "builtin:strata", 60, scheduled_at=booked_time)
        with closing(store.connect()) as db:
            db.execute("DELETE FROM discord_outbox")

        lease_id = self.start_lease(store, runtime, scheduler, queue, minutes=60)

        # 10m: initial confirmation warning with 30m return schedule.
        scheduler.tick(self.now + timedelta(minutes=10))
        self.assertEqual(self.activity(store, lease_id)["warning_kind"], "unused")
        self.assertEqual(self.activity(store, lease_id)["return_at"], timestamp(self.now + timedelta(minutes=30)))
        self.assertTrue(outbox.deliver_one(self.now + timedelta(minutes=10)))
        self.assertIn("아직 사용되지 않았습니다", client.send_dm.call_args.kwargs["embeds"][0]["title"])

        # 25m: 5 minutes before auto-return -> final warning.
        scheduler.tick(self.now + timedelta(minutes=25))
        self.assertEqual(self.activity(store, lease_id)["warning_kind"], "final")
        self.assertTrue(outbox.deliver_one(self.now + timedelta(minutes=25)))
        self.assertIn("자동 반환 5분 전", client.send_dm.call_args.kwargs["embeds"][0]["title"])

        # 30m: graceful auto-return -> draining -> stopping -> completed.
        scheduler.tick(self.now + timedelta(minutes=30))
        self.assertEqual(self.lease(store, lease_id)["status"], "draining")
        self.assertEqual(self.lease(store, lease_id)["reason"], "unused_auto_return")
        scheduler.tick(self.now + timedelta(minutes=30, seconds=5))
        self.assertEqual(self.lease(store, lease_id)["status"], "stopping")
        scheduler.tick(self.now + timedelta(minutes=30, seconds=10))
        self.assertEqual(self.lease(store, lease_id)["status"], "completed")
        self.assertEqual(self.lease(store, lease_id)["reason"], "unused_auto_return")

        # Both the auto-return completion DM and the next reservation's early-opening DM are delivered.
        titles = []
        while outbox.deliver_one(self.now + timedelta(minutes=30, seconds=15)):
            titles.append(client.send_dm.call_args.kwargs["embeds"][0]["title"])
        self.assertTrue(any("미사용으로 GPU 사용권이 자동 반환" in t for t in titles))
        self.assertTrue(any("일찍 반환되어 예약 전에 사용" in t for t in titles))

    def test_unused_with_waiters_warns_at_10m_15m_and_auto_returns_at_20m(self):
        store, runtime, scheduler, queue, _, _, _ = self.make_env(auto_return=True)
        lease_id = self.start_lease(store, runtime, scheduler, queue, minutes=60)
        with patch("platform_gpu_queue.utcnow", return_value=self.now + timedelta(minutes=1)):
            queue.request(OTHER, "builtin:polystrata", 30)

        scheduler.tick(self.now + timedelta(minutes=10))
        self.assertEqual(self.activity(store, lease_id)["warning_kind"], "unused")
        self.assertEqual(self.activity(store, lease_id)["return_at"], timestamp(self.now + timedelta(minutes=20)))

        scheduler.tick(self.now + timedelta(minutes=15))
        self.assertEqual(self.activity(store, lease_id)["warning_kind"], "final")

        scheduler.tick(self.now + timedelta(minutes=20))
        self.assertEqual(self.lease(store, lease_id)["status"], "draining")
        self.assertEqual(self.lease(store, lease_id)["reason"], "unused_auto_return")

    def test_used_then_idle_without_waiters_suggests_at_60m_and_never_auto_returns(self):
        store, runtime, scheduler, queue, _, client, outbox = self.make_env(auto_return=True)
        lease_id = self.start_lease(store, runtime, scheduler, queue, minutes=180)
        runtime.work_count = 1
        runtime.work_idle_seconds = 0
        scheduler.tick(self.now + timedelta(minutes=5))

        # 59m after last use: no warning yet.
        scheduler.tick(self.now + timedelta(minutes=64))
        self.assertIsNone(self.activity(store, lease_id)["warning_kind"])

        # 60m after last use: return suggestion, but return_at is None.
        scheduler.tick(self.now + timedelta(minutes=65))
        act = self.activity(store, lease_id)
        self.assertEqual(act["warning_kind"], "suggest")
        self.assertIsNone(act["return_at"])
        self.assertTrue(outbox.deliver_one(self.now + timedelta(minutes=65)))
        self.assertIn("반환을 권유합니다", client.send_dm.call_args.kwargs["embeds"][0]["title"])

        # Still ready at 150m; original expiry (180m) is respected.
        scheduler.tick(self.now + timedelta(minutes=150))
        self.assertEqual(self.lease(store, lease_id)["status"], "ready")

    def test_used_then_idle_with_waiters_warns_at_20m_35m_and_auto_returns_at_40m(self):
        store, runtime, scheduler, queue, _, _, _ = self.make_env(auto_return=True)
        lease_id = self.start_lease(store, runtime, scheduler, queue, minutes=120)
        runtime.work_count = 1
        runtime.work_idle_seconds = 0
        scheduler.tick(self.now + timedelta(minutes=5))
        with patch("platform_gpu_queue.utcnow", return_value=self.now + timedelta(minutes=6)):
            queue.request(OTHER, "builtin:polystrata", 30)

        scheduler.tick(self.now + timedelta(minutes=25))  # 20m idle
        self.assertEqual(self.activity(store, lease_id)["warning_kind"], "idle")
        self.assertEqual(self.activity(store, lease_id)["return_at"], timestamp(self.now + timedelta(minutes=45)))

        scheduler.tick(self.now + timedelta(minutes=40))  # 35m idle (5m left)
        self.assertEqual(self.activity(store, lease_id)["warning_kind"], "final")

        scheduler.tick(self.now + timedelta(minutes=45))  # 40m idle
        self.assertEqual(self.lease(store, lease_id)["status"], "draining")
        self.assertEqual(self.lease(store, lease_id)["reason"], "idle_auto_return")

    def test_grace_extends_idle_deadline_by_15m_once_until_real_work_and_keeps_lease_expiry(self):
        store, runtime, scheduler, queue, controls, client, outbox = self.make_env(auto_return=True)
        lease_id = self.start_lease(store, runtime, scheduler, queue, minutes=90)
        original_expiry = self.lease(store, lease_id)["expires_at"]

        scheduler.tick(self.now + timedelta(minutes=25))
        self.assertTrue(outbox.deliver_one(self.now + timedelta(minutes=25)))
        buttons = client.send_dm.call_args.kwargs["buttons"]
        keep_button = next(b["custom_id"] for b in buttons if b["label"] == "계속 사용할게요")

        # Confirm via Discord button at t+26m -> grace until t+41m, auto-return moves to t+41m.
        reply = controls.execute(self.discord, "555555555555555555", keep_button, self.now + timedelta(minutes=26))
        self.assertEqual(reply["grace_until"], timestamp(self.now + timedelta(minutes=41)))
        self.assertEqual(reply["return_at"], timestamp(self.now + timedelta(minutes=41)))
        self.assertIn("계속 사용 의사를 확인", action_embed(reply)["title"])
        # Original lease expiry and extension allowance are untouched.
        self.assertEqual(self.lease(store, lease_id)["expires_at"], original_expiry)
        self.assertEqual(self.lease(store, lease_id)["extensions"], 0)

        # At t+30m (original return time), lease stays ready without warning.
        scheduler.tick(self.now + timedelta(minutes=30))
        self.assertEqual(self.lease(store, lease_id)["status"], "ready")
        self.assertIsNone(self.activity(store, lease_id)["warning_kind"])

        # At t+36m (5m before t+41m), final warning fires WITHOUT a second keep button.
        scheduler.tick(self.now + timedelta(minutes=36))
        self.assertEqual(self.activity(store, lease_id)["warning_kind"], "final")
        self.assertTrue(outbox.deliver_one(self.now + timedelta(minutes=36)))
        final_labels = [b["label"] for b in client.send_dm.call_args.kwargs["buttons"]]
        self.assertNotIn("계속 사용할게요", final_labels)
        self.assertIn("지금 반환하기", final_labels)

        # Repeating confirmation without real work is refused by both store and Discord controls.
        with self.assertRaisesRegex(IdleGraceRefused, "실제 작업 없이는"):
            store.keep_lease(MEMBER, lease_id, now=self.now + timedelta(minutes=37))
        second_token = controls.issue(lease_id, self.discord, "keep", self.now + timedelta(minutes=37))
        with self.assertRaisesRegex(ButtonRefused, "실제 작업 없이는"):
            controls.execute(self.discord, "555555555555555556", second_token, self.now + timedelta(minutes=37))

        # Real work occurs at t+38m -> warning clears AND grace allowance resets for future idle episodes!
        runtime.work_count = 1
        runtime.work_idle_seconds = 0
        scheduler.tick(self.now + timedelta(minutes=38))
        self.assertEqual(self.activity(store, lease_id)["grace_count"], 0)
        self.assertIsNone(self.activity(store, lease_id)["warning_kind"])

        # New waiter arrives; 20m after work ends (t+58m), warning fires and 1 grace is available again.
        with patch("platform_gpu_queue.utcnow", return_value=self.now + timedelta(minutes=39)):
            queue.request(OTHER, "builtin:polystrata", 30)
        scheduler.tick(self.now + timedelta(minutes=58))
        self.assertEqual(self.activity(store, lease_id)["warning_kind"], "idle")
        again = store.keep_lease(MEMBER, lease_id, now=self.now + timedelta(minutes=59))
        self.assertEqual(again["grace_until"], timestamp(self.now + timedelta(minutes=74)))

    def test_safety_guards_exclude_jobs_active_work_and_uncertain_status(self):
        store, runtime, scheduler, queue, _, _, _ = self.make_env(auto_return=True)

        # 1. One-off GPU job (mode == "job") is exempt from idle warnings and auto-return.
        job_lease = self.start_lease(store, runtime, scheduler, queue, service="builtin:gpu-smoke", minutes=60)
        with patch("platform_gpu_queue.utcnow", return_value=self.now + timedelta(minutes=1)):
            waiter = queue.request(OTHER, "builtin:polystrata", 30)
        scheduler.tick(self.now + timedelta(minutes=35))
        self.assertEqual(self.lease(store, job_lease)["status"], "ready")
        self.assertIsNone(self.activity(store, job_lease)["warning_kind"])
        queue.cancel(OTHER, waiter)
        with store.transaction() as db:
            db.execute("UPDATE leases SET status='completed', ended_at=? WHERE id=?",
                       (timestamp(self.now + timedelta(minutes=36)), job_lease))

        # 2. Continuous active work (model load / inference / queue busy) never triggers idle or return.
        self.now = self.now + timedelta(hours=1)
        svc_lease = self.start_lease(store, runtime, scheduler, queue, service="builtin:comfyui", minutes=120)
        with patch("platform_gpu_queue.utcnow", return_value=self.now + timedelta(minutes=1)):
            queue.request(OTHER, "builtin:polystrata", 30)
        runtime.busy = True
        runtime.work_count = 1
        scheduler.tick(self.now + timedelta(minutes=45))
        self.assertEqual(self.lease(store, svc_lease)["status"], "ready")
        self.assertIsNone(self.activity(store, svc_lease)["warning_kind"])

        # 3. Uncertain/failed status check at return deadline forbids auto-return and leaves lease ready.
        runtime.busy = False
        runtime.work_idle_seconds = 0
        scheduler.tick(self.now + timedelta(minutes=46))  # last_used_at = t+46m
        scheduler.tick(self.now + timedelta(minutes=66))  # 20m idle with waiter -> warning, return at t+86m
        runtime.begin_error = ControlRefused("probe socket timeout")
        scheduler.tick(self.now + timedelta(minutes=86))
        self.assertEqual(self.lease(store, svc_lease)["status"], "ready")

        # 4. Work starting at the exact moment of begin_idle_return aborts auto-return.
        runtime.begin_error = None
        def work_starts_just_in_time():
            runtime.busy = True
            runtime.work_count += 1
        runtime.begin_hook = work_starts_just_in_time
        scheduler.tick(self.now + timedelta(minutes=87))
        self.assertEqual(self.lease(store, svc_lease)["status"], "ready")
        self.assertIsNone(self.activity(store, svc_lease)["warning_kind"])

    def test_concurrent_grace_confirmation_during_auto_return_probe_resumes_service(self):
        store, runtime, scheduler, queue, controls, _, _ = self.make_env(auto_return=True)
        lease_id = self.start_lease(store, runtime, scheduler, queue, minutes=60)
        scheduler.tick(self.now + timedelta(minutes=10))
        scheduler.tick(self.now + timedelta(minutes=25))

        # User clicks "계속 사용할게요" while begin_idle_return is probing the service.
        def user_confirms_concurrently():
            store.keep_lease(MEMBER, lease_id, now=self.now + timedelta(minutes=30))

        runtime.begin_hook = user_confirms_concurrently
        scheduler.tick(self.now + timedelta(minutes=30))
        self.assertEqual(self.lease(store, lease_id)["status"], "ready")
        self.assertEqual(runtime.resumed, 1)

        # Also test parallel duplicate keep requests from web + Discord: only one succeeds.
        runtime.begin_hook = None
        runtime.work_count = 1
        runtime.work_idle_seconds = 0
        scheduler.tick(self.now + timedelta(minutes=31))
        with patch("platform_gpu_queue.utcnow", return_value=self.now + timedelta(minutes=32)):
            queue.request(OTHER, "builtin:polystrata", 30)
        warn_time = self.now + timedelta(minutes=51)
        scheduler.tick(warn_time)
        token = controls.issue(lease_id, self.discord, "keep", warn_time)

        def via_web():
            try:
                return bool(store.keep_lease(MEMBER, lease_id, now=warn_time))
            except IdleGraceRefused:
                return False

        def via_discord():
            try:
                return bool(controls.execute(self.discord, "555555555555555577", token, warn_time))
            except ButtonRefused:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [f.result() for f in (pool.submit(via_web), pool.submit(via_discord))]
        self.assertEqual(sum(outcomes), 1)
        self.assertEqual(self.activity(store, lease_id)["grace_count"], 1)

    def test_late_waiter_arrival_grants_final_warning_window_instead_of_instant_eviction(self):
        store, runtime, scheduler, queue, _, client, outbox = self.make_env(auto_return=True)
        lease_id = self.start_lease(store, runtime, scheduler, queue, minutes=120)
        runtime.work_count = 1
        runtime.work_idle_seconds = 0
        scheduler.tick(self.now + timedelta(minutes=5))  # last_used_at = t+5m

        # Idle for 45m without waiters -> no warning yet (60m threshold).
        scheduler.tick(self.now + timedelta(minutes=50))
        self.assertIsNone(self.activity(store, lease_id)["warning_kind"])

        # Another member queues at t+50m (already > 40m since last use).
        # Lease must NOT be evicted immediately; owner gets a 5-minute final warning first.
        with patch("platform_gpu_queue.utcnow", return_value=self.now + timedelta(minutes=50)):
            queue.request(OTHER, "builtin:polystrata", 30)
        scheduler.tick(self.now + timedelta(minutes=50))
        self.assertEqual(self.lease(store, lease_id)["status"], "ready")
        self.assertEqual(self.activity(store, lease_id)["warning_kind"], "final")
        self.assertEqual(self.activity(store, lease_id)["return_at"], timestamp(self.now + timedelta(minutes=55)))
        self.assertTrue(outbox.deliver_one(self.now + timedelta(minutes=50)))
        self.assertIn("자동 반환 5분 전", client.send_dm.call_args.kwargs["embeds"][0]["title"])

        scheduler.tick(self.now + timedelta(minutes=55))
        self.assertEqual(self.lease(store, lease_id)["status"], "draining")
        self.assertEqual(self.lease(store, lease_id)["reason"], "idle_auto_return")

    def test_cancelled_waiter_clears_premature_idle_warning_and_allows_later_60m_suggestion_dm(self):
        store, runtime, scheduler, queue, _, client, outbox = self.make_env(auto_return=True)
        lease_id = self.start_lease(store, runtime, scheduler, queue, minutes=120)
        runtime.work_count = 1
        runtime.work_idle_seconds = 0
        scheduler.tick(self.now + timedelta(minutes=5))

        with patch("platform_gpu_queue.utcnow", return_value=self.now + timedelta(minutes=10)):
            waiter = queue.request(OTHER, "builtin:polystrata", 30)
        scheduler.tick(self.now + timedelta(minutes=25))  # 20m idle with waiter -> warning
        self.assertEqual(self.activity(store, lease_id)["warning_kind"], "idle")
        self.assertTrue(outbox.deliver_one(self.now + timedelta(minutes=25)))

        # Waiter cancels at t+27m -> drops back below 60m threshold, clearing warning & warned_at.
        queue.cancel(OTHER, waiter)
        scheduler.tick(self.now + timedelta(minutes=27))
        self.assertIsNone(self.activity(store, lease_id)["warning_kind"])
        self.assertIsNone(self.activity(store, lease_id)["warned_at"])

        # Reaching 60m idle without waiters at t+65m still sends the return-suggestion DM.
        scheduler.tick(self.now + timedelta(minutes=65))
        self.assertEqual(self.activity(store, lease_id)["warning_kind"], "suggest")
        self.assertTrue(outbox.deliver_one(self.now + timedelta(minutes=65)))
        self.assertIn("반환을 권유합니다", client.send_dm.call_args.kwargs["embeds"][0]["title"])

    def test_builtin_companion_drain_rolls_back_if_primary_becomes_busy(self):
        from platform_builtin_gpu import BuiltinRuntime

        store, _, _, queue, _, _, _ = self.make_env(auto_return=True)
        gpu = Mock(COMPOSE=("docker", "compose"))
        gpu_policy = {
            "services": {
                "comfyui": {
                    "mode": "service",
                    "ready_url": "http://127.0.0.1:8188/system_stats",
                    "probe_socket": "/run/gnuvil-comfyui/lifecycle.sock",
                    "companion_probe_sockets": ["/run/gnuvil-studio/lifecycle.sock"],
                    "companions": ["studio"],
                }
            },
            "stop_timeout_seconds": 30,
            "idle_timeout_seconds": 10,
            "idle_memory_mib": 64,
            "ready_timeout_seconds": 120,
        }
        runtime = BuiltinRuntime(store.policy, Mock(), store, gpu, gpu_policy, project="gnuvil", compose={"services": {}})
        with patch("platform_gpu_queue.utcnow", return_value=self.now):
            lease_id = queue.request(MEMBER, "builtin:comfyui", 60)
        proof = {"gpu": "GPU-11111111-2222-3333-4444-555555555555",
                 "targets": {"comfyui": ["a" * 64, "img", "2026-12-06T00:00:00+00:00"],
                             "studio": ["b" * 64, "img2", "2026-12-06T00:00:00+00:00"]}}
        with store.transaction() as db:
            db.execute("UPDATE builtin_gpu_leases SET workload=? WHERE lease_id=?",
                       (json.dumps(proof, sort_keys=True), lease_id))
        runtime._owned_builtin = Mock(return_value=proof)

        # Studio probe is idle on state & drain, but ComfyUI becomes busy right on drain -> Studio is resumed!
        responses = [
            {"ready": True, "busy": False, "drained": False, "activity": {"active_users": [], "work_count": 0}},
            {"ready": True, "busy": False, "drained": False, "activity": {"active_users": [], "work_count": 0}},
            {"ready": True, "busy": False, "drained": True, "activity": {"active_users": [], "work_count": 0}},
            {"ready": True, "busy": True, "drained": False, "activity": {"active_users": [], "work_count": 1}},
            {"ready": True, "busy": False, "drained": False},
            {"ready": True, "busy": True, "drained": False},
        ]
        with patch("platform_builtin_gpu.probe", side_effect=responses) as mocked_probe:
            outcome, sample = runtime.begin_idle_return("builtin:comfyui", lease_id)
            self.assertEqual(outcome, "busy")
            self.assertTrue(sample["busy"])
            actions = [call.args[1] if len(call.args) > 1 else "state" for call in mocked_probe.call_args_list]
            self.assertEqual(actions, ["state", "state", "drain", "drain", "resume", "resume"])


class PortalIdleWarningWebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        policy = deepcopy(POLICY)
        policy["leases"]["idle"]["auto_return_enabled"] = True
        self.token = "t" * 48
        self.dispatcher = Dispatcher(Path(self.tmp.name) / "platform.db", policy, self.token)
        self.runtime = ActivityRuntime()
        self.dispatcher.gpu_runtime = self.runtime
        self.dispatcher.gpu_enabled = True
        self.store = self.dispatcher._get_store()
        self.scheduler = Scheduler(self.store, self.runtime)
        self.client = TestClient(web.app, base_url=web.SETTINGS["public_origin"])
        self.addCleanup(self.client.close)
        self.secret = patch.object(platform_ui, "SECRET", self.token)
        self.secret.start()
        self.addCleanup(self.secret.stop)
        self.socket = patch.object(web, "controller_request", side_effect=self.call)
        self.socket.start()
        self.addCleanup(self.socket.stop)
        web._cache_lock = asyncio.Lock()
        self.owner_headers = {
            "X-Portal-Token": "a" * 48,
            "X-Platform-Identity-Token": self.token,
            "X-Authentik-Uid": MEMBER.uid,
            "X-Authentik-Groups": "gnuvil-members",
        }
        self.other_headers = {**self.owner_headers, "X-Authentik-Uid": OTHER.uid}

    async def call(self, payload):
        if payload["action"].startswith("platform-"):
            return self.dispatcher.dispatch(payload)
        return {"ok": True, "data": {"services": {}, "metrics": {}}}

    def test_discord_unlinked_member_can_view_warning_confirm_keep_and_release_in_portal(self):
        now = datetime(2026, 12, 6, 6, 0, tzinfo=timezone.utc)
        queue = GpuQueue(self.store, available=True, builtins=self.runtime.builtins)
        with patch("platform_gpu_queue.utcnow", return_value=now):
            lease_id = queue.request(MEMBER, "builtin:polystrata", 60)
        self.scheduler.tick(now)
        self.scheduler.tick(now)
        self.scheduler.tick(now + timedelta(minutes=10))

        with patch("platform_gpu_queue.utcnow", return_value=now + timedelta(minutes=10)):
            page = self.client.get("/platform/queue", headers=self.owner_headers)
            self.assertEqual(page.status_code, 200)
            self.assertIn("미사용 확인이 필요합니다.", page.text)
            self.assertIn("사용 기록 없음", page.text)
            self.assertIn("자동 반환 예정:", page.text)
            self.assertIn("계속 사용할게요", page.text)
            self.assertIn("지금 반환하기", page.text)

            # Non-owners do not see the owner's warning action buttons.
            other_page = self.client.get("/platform/queue", headers=self.other_headers)
            self.assertNotIn("id=\"lease-idle-keep\"", other_page.text)

            # Dashboard summary card also alerts the Discord-unlinked owner.
            summary = self.client.get("/platform/queue-summary", headers=self.owner_headers)
            self.assertIn("현재 사용권에서 응답하기", summary.text)

        csrf = {"Origin": web.SETTINGS["public_origin"], "X-CSRF-Token": self.client.cookies.get(web.COOKIE)}
        with patch("platform_gpu_queue.utcnow", return_value=now + timedelta(minutes=11)), \
             patch("platform_state.utcnow", return_value=now + timedelta(minutes=11)):
            # Non-owner cannot confirm keep.
            self.assertEqual(
                self.client.post("/platform/gpu-idle-keep", headers=self.other_headers | csrf,
                                 data={"lease_id": str(lease_id)}).status_code,
                403,
            )
            kept = self.client.post("/platform/gpu-idle-keep", headers=self.owner_headers | csrf,
                                    data={"lease_id": str(lease_id)})
            self.assertEqual(kept.status_code, 200)
            self.assertIn("계속 사용 의사를 확인했습니다.", kept.text)
            self.assertIn("id=\"lease-idle-grace\"", kept.text)

        # When final warning fires after grace, keep button is disabled and "지금 반환하기" releases safely.
        self.scheduler.tick(now + timedelta(minutes=26))
        with patch("platform_gpu_queue.utcnow", return_value=now + timedelta(minutes=26)), \
             patch("platform_state.utcnow", return_value=now + timedelta(minutes=26)):
            final_page = self.client.get("/platform/queue", headers=self.owner_headers)
            self.assertIn("자동 반환이 임박했습니다.", final_page.text)
            self.assertIn("확인 유예(1회)를 이미 사용했습니다.", final_page.text)
            denied_again = self.client.post("/platform/gpu-idle-keep", headers=self.owner_headers | csrf,
                                            data={"lease_id": str(lease_id)})
            self.assertEqual(denied_again.status_code, 400)
            self.assertIn("실제 작업 없이는 추가 유예를 요청할 수 없습니다.", denied_again.text)

            released = self.client.post("/platform/gpu-release", headers=self.owner_headers | csrf,
                                        data={"lease_id": str(lease_id)})
            self.assertEqual(released.status_code, 200)
            self.assertIn("반환을 요청했습니다.", released.text)


if __name__ == "__main__":
    unittest.main()
