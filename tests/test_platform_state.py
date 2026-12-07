"""Offline tests of registration and persistent GPU queue domain rules."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from service_config import load_yaml
from platform_state import Principal, Store, role, timestamp, validate_policy, validate_spec

POLICY = load_yaml(ROOT / "configs/platform-policy.yaml")
MEMBER = Principal("member-1", frozenset({"gnuvil-members"}))
OTHER = Principal("member-2", frozenset({"gnuvil-members"}))
ADMIN = Principal("admin-1", frozenset({"gnuvil-admins"}))
SPEC = {"id": "member-app", "name": "회원 서비스", "image": "ghcr.io/gnuvil/example:1.0@sha256:" + "a" * 64,
        "mode": "service", "gpu": True, "port": 7860}


def attest_gpu(store, service_id):
    with store.connect() as db:
        revision = db.execute("SELECT id FROM service_revisions WHERE service_id=? AND status='approved' ORDER BY id DESC LIMIT 1", (service_id,)).fetchone()[0]
    store.attest_gpu_compatibility(ADMIN, revision, 'Ivy Bridge AVX dependencies reviewed', 'V100 sm_70 CUDA support verified')


class LeaseFairnessTests(unittest.TestCase):
    def ready_lease(self, policy):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = Store(Path(folder.name) / "state.db", policy)
        for owner, service in ((MEMBER, "member-app"), (OTHER, "other-app"), (MEMBER, "second-app")):
            store.register(owner, {**SPEC, "id": service})
            store.decide(ADMIN, service, True)
            attest_gpu(store, service)
        lease = store.request_lease(MEMBER, "member-app", "member-app", 60)
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', started_at=?, expires_at=? WHERE id=?",
                       (timestamp(now), timestamp(now + timedelta(minutes=60)), lease))
        return store, lease, now

    def test_own_queued_request_does_not_block_extension(self):
        store, lease, now = self.ready_lease(POLICY)
        store.request_lease(MEMBER, "second-app", "second-app", 60)
        store.extend(MEMBER, lease, expected_extensions=0, now=now)

    def test_both_policies_refuse_to_delay_a_waiting_member(self):
        store, lease, now = self.ready_lease(POLICY)
        store.request_lease(OTHER, "other-app", "other-app", 60)
        with self.assertRaisesRegex(ValueError, "대기 중이어서"):
            store.extend(MEMBER, lease, expected_extensions=0, now=now)
        relaxed = deepcopy(POLICY)
        relaxed["leases"]["extend_while_others_wait"] = True
        store, lease, now = self.ready_lease(relaxed)
        store.request_lease(OTHER, "other-app", "other-app", 60)
        with self.assertRaisesRegex(ValueError, "예상 시작이 늦어져"):
            store.extend(MEMBER, lease, expected_extensions=0, now=now)

    def test_schedule_protection_allows_unchanged_gap_after_reservation(self):
        policy = deepcopy(POLICY)
        policy["leases"]["extend_while_others_wait"] = True
        store, lease, now = self.ready_lease(policy)
        store.request_lease(OTHER, "other-app", "other-app", 120)
        with store.transaction() as db:
            db.execute("""INSERT INTO leases(owner_uid,service_id,gpu_group,requested_minutes,purpose,status,created_at,scheduled_at)
                          VALUES ('booker','builtin:studio','builtin:studio',60,'','queued',?,?)""",
                       (timestamp(now), timestamp(now + timedelta(minutes=120))))
        self.assertEqual(store.extend(MEMBER, lease, expected_extensions=0, now=now),
                         timestamp(now + timedelta(minutes=90)))

    def test_extension_cannot_use_reserved_shutdown_margin(self):
        policy = deepcopy(POLICY)
        policy["leases"]["extend_while_others_wait"] = True
        store, lease, now = self.ready_lease(policy)
        with store.transaction() as db:
            db.execute("UPDATE leases SET expires_at=? WHERE id=?", (timestamp(now + timedelta(minutes=85)), lease))
            db.execute("""INSERT INTO leases(owner_uid,service_id,gpu_group,requested_minutes,purpose,status,created_at,scheduled_at)
                          VALUES ('booker','builtin:studio','builtin:studio',60,'','queued',?,?)""",
                       (timestamp(now), timestamp(now + timedelta(minutes=120))))
        with self.assertRaisesRegex(ValueError, "GPU 반환 여유 시간"):
            store.extend(MEMBER, lease, expected_extensions=0, now=now)

    def test_schedule_protection_refuses_reduced_flexible_and_until_allocations(self):
        for mode, desired in (("flexible", 60), ("until", 480)):
            with self.subTest(mode=mode):
                policy = deepcopy(POLICY)
                policy["leases"]["extend_while_others_wait"] = True
                store, lease, now = self.ready_lease(policy)
                waiter = store.request_lease(OTHER, "other-app", "other-app", 60)
                with store.transaction() as db:
                    db.execute("UPDATE leases SET duration_mode=?, requested_minutes=?, minimum_minutes=30 WHERE id=?",
                               (mode, desired, waiter))
                    db.execute("""INSERT INTO leases(owner_uid,service_id,gpu_group,requested_minutes,purpose,status,created_at,scheduled_at)
                                  VALUES ('booker','builtin:studio','builtin:studio',60,'','queued',?,?)""",
                               (timestamp(now), timestamp(now + timedelta(minutes=150))))
                with self.assertRaisesRegex(ValueError, "예상 할당 시간이 줄어들어"):
                    store.extend(MEMBER, lease, expected_extensions=0, now=now)
                with store.transaction() as db:
                    self.assertEqual(db.execute("SELECT extensions FROM leases WHERE id=?", (lease,)).fetchone()[0], 0)
                    self.assertFalse(db.execute("SELECT 1 FROM discord_outbox WHERE event='extended'").fetchone())

    def test_fairness_setting_is_optional_boolean_and_defaults_off(self):
        legacy = deepcopy(POLICY)
        del legacy["leases"]["extend_while_others_wait"]
        self.assertFalse(validate_policy(legacy)["leases"]["extend_while_others_wait"])
        legacy["leases"]["extend_while_others_wait"] = "yes"
        with self.assertRaises(ValueError):
            validate_policy(legacy)


class PlatformStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "state.db", POLICY)

    def approved(self):
        self.store.register(MEMBER, SPEC)
        self.store.decide(ADMIN, SPEC["id"], True)
        attest_gpu(self.store, SPEC["id"])

    def test_notification_preferences_survive_reopen_and_v8_migration(self):
        self.approved()
        with self.store.transaction() as db:
            db.execute('DROP TRIGGER IF EXISTS discord_lease_event')
            db.execute('DROP TRIGGER IF EXISTS discord_cpu_event')
            db.execute("DROP TRIGGER IF EXISTS discord_lease_queued")
            db.execute("DROP TRIGGER IF EXISTS discord_lease_progress")
            db.execute("DROP TABLE IF EXISTS discord_lease_reminders")
            db.execute('DROP TABLE IF EXISTS discord_outbox')
            db.execute("DROP TABLE notification_preferences")
            db.execute("DROP TABLE discord_oauth_states")
            db.execute("DROP TABLE discord_links")
            db.execute("DROP TABLE discord_interaction_receipts")
            db.execute("DROP TABLE gpu_compatibility_checks")
            db.execute("DROP TABLE gpu_lease_recovery_events")
            db.execute("DROP TABLE gpu_lease_workloads")
            db.execute('DROP TRIGGER IF EXISTS discord_lease_event')
            db.execute('DROP TRIGGER IF EXISTS discord_cpu_event')
            db.execute('DROP TABLE IF EXISTS discord_outbox')
            db.execute('DROP TABLE IF EXISTS image_downloads')
            db.execute('DROP TABLE IF EXISTS builtin_gpu_leases')
            db.execute('DROP TABLE IF EXISTS member_web_operations')
            db.execute('DROP TABLE IF EXISTS gpu_lease_cleanup')
            db.execute('DROP TABLE IF EXISTS gpu_idle_recovery_events')
            db.execute('DROP TABLE IF EXISTS cpu_run_cleanup')
            db.execute("PRAGMA user_version=8")
        store = Store(self.store.path, POLICY)
        initial = store.notification_preferences(MEMBER)
        self.assertFalse(any(initial.values()))
        settings = {"lease_events": False, "service_events": True}
        store.set_notification_preferences(MEMBER, settings)
        reopened = Store(self.store.path, POLICY)
        self.assertEqual(reopened.notification_preferences(MEMBER), settings)
        self.assertFalse(any(reopened.notification_preferences(OTHER).values()))
        with reopened.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM services WHERE id=?", (SPEC["id"],)).fetchone()[0], "approved")

    def test_exact_roles_and_admin_includes_member(self):
        self.assertEqual(role(ADMIN, POLICY), "admin")
        self.assertEqual(role(MEMBER, POLICY), "member")
        for group in ("not-gnuvil-admins", "gnuvil-admins-extra", "gnuvil-developers"):
            with self.assertRaises(PermissionError):
                role(Principal("someone", frozenset({group})), POLICY)

    def test_defaults_and_jobs(self):
        spec = validate_spec(SPEC, POLICY)
        self.assertEqual((spec["cpus"], spec["memory_mib"], spec["pids"]), (1, 1024, 128))
        job = {**SPEC, "mode": "job", "port": None}
        self.assertIsNone(validate_spec(job, POLICY)["port"])
        with self.assertRaises(ValueError):
            validate_spec({**job, "port": 8000}, POLICY)

    def test_dangerous_fields_images_and_resources_rejected(self):
        for changes in ({"privileged": True}, {"image": "ghcr.io/gnuvil/example:latest@sha256:" + "a" * 64},
                        {"image": "evil.example/a:1@sha256:" + "a" * 64},
                        {"image": "ghcr.io/a:1;touch /tmp/oops@sha256:" + "a" * 64},
                        {"memory_mib": 999999}, {"cpus": True}, {"environment": {"BAD;NAME": "x"}},
                        {"port": 0}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_spec({**SPEC, **changes}, POLICY)

    def test_local_image_requires_full_immutable_id_and_policy(self):
        image = "sha256:" + "f" * 64
        self.assertEqual(validate_spec({**SPEC, "image": image}, POLICY)["image"], image)
        for invalid in ("sha256:abcd", "sha256:" + "F" * 64, "local:1", image + "x"):
            with self.subTest(image=invalid), self.assertRaises(ValueError):
                validate_spec({**SPEC, "image": invalid}, POLICY)
        disabled = deepcopy(POLICY)
        disabled["images"]["allow_local"] = False
        with self.assertRaises(ValueError):
            validate_spec({**SPEC, "image": image}, disabled)

    def test_gpu_compatibility_is_admin_only_and_bound_to_current_revision(self):
        self.store.register(MEMBER, SPEC)
        self.store.decide(ADMIN, SPEC["id"], True)
        with self.assertRaises(PermissionError):
            self.store.attest_gpu_compatibility(MEMBER, 1, 'Ivy Bridge AVX dependencies reviewed', 'V100 sm_70 CUDA support verified')
        with self.assertRaises(ValueError):
            self.store.attest_gpu_compatibility(ADMIN, 1, 'short', 'V100 sm_70 CUDA support verified')
        with self.assertRaises(ValueError):
            self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        attest_gpu(self.store, SPEC["id"])
        self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        revision = self.store.request_image_update(MEMBER, SPEC["id"], 'sha256:' + 'b' * 64)
        self.store.decide_image_update(ADMIN, revision, True)
        with self.assertRaises(ValueError):
            self.store.attest_gpu_compatibility(ADMIN, 1, 'Ivy Bridge AVX dependencies reviewed', 'V100 sm_70 CUDA support verified')
        with self.assertRaises(ValueError):
            self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)

    def test_approval_and_ownership(self):
        self.store.register(MEMBER, SPEC)
        with self.assertRaises(PermissionError):
            self.store.decide(MEMBER, SPEC["id"], True)
        with self.assertRaises(ValueError):
            self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        self.store.decide(ADMIN, SPEC["id"], True)
        with self.assertRaises(PermissionError):
            self.store.request_lease(OTHER, SPEC["id"], SPEC["id"], 60)
        with self.assertRaises(ValueError):
            self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        attest_gpu(self.store, SPEC["id"])
        lease = self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        with self.assertRaises(PermissionError):
            self.store.cancel(OTHER, lease)
        self.store.cancel(MEMBER, lease)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM leases WHERE id=?", (lease,)).fetchone()[0], "cancelled")

    def test_duplicate_requests_and_persistence(self):
        self.approved()
        lease = self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        reopened = Store(Path(self.tmp.name) / "state.db", POLICY)
        with reopened.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM leases WHERE id=?", (lease,)).fetchone()[0], "queued")
            self.assertEqual(json.loads(db.execute("SELECT spec FROM services").fetchone()[0])["image"], SPEC["image"])

    def test_simultaneous_extensions_cannot_exceed_limit(self):
        self.approved()
        lease = self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        now = datetime.now(timezone.utc)
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='ready', started_at=?, expires_at=?, extensions=1 WHERE id=?",
                       (timestamp(now), timestamp(now + timedelta(hours=1)), lease))
        def extend():
            try:
                self.store.extend(MEMBER, lease, expected_extensions=1, now=now)
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(lambda _: extend(), range(2))), [False, True])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT extensions FROM leases WHERE id=?", (lease,)).fetchone()[0], 2)

    def test_active_gpu_constraint_fails_closed(self):
        self.approved()
        first = self.store.request_lease(MEMBER, SPEC["id"], SPEC["id"], 60)
        self.store.register(OTHER, {**SPEC, "id": "other-app"})
        self.store.decide(ADMIN, "other-app", True)
        attest_gpu(self.store, "other-app")
        second = self.store.request_lease(OTHER, "other-app", "other-app", 60)
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='recovery_required' WHERE id=?", (first,))
        with self.assertRaises(sqlite3.IntegrityError), self.store.transaction() as db:
            db.execute("UPDATE leases SET status='starting' WHERE id=?", (second,))

    def test_policy_cannot_swap_groups_or_disable_limits(self):
        for section, key, value in (("roles", "admin_group", "gnuvil-members"),
                                    ("leases", "max_queued_per_member", 0),
                                    ("leases", "durations_minutes", [60, True]),
                                    ("resources", "max_memory_mib", 0)):
            policy = deepcopy(POLICY)
            policy[section][key] = value
            with self.subTest(section=section, key=key), self.assertRaises(ValueError):
                validate_policy(policy)

    def test_concurrent_first_start_migrates_once(self):
        path = Path(self.tmp.name) / "new.db"
        with ThreadPoolExecutor(max_workers=4) as pool:
            stores = list(pool.map(lambda _: Store(path, POLICY), range(4)))
        self.assertEqual(len(stores), 4)
        with self.store.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 27)

    def test_unknown_database_version_rejected(self):
        with self.store.connect() as db:
            db.execute("PRAGMA user_version=99")
        with self.assertRaises(RuntimeError):
            Store(Path(self.tmp.name) / "state.db", POLICY)


if __name__ == "__main__":
    unittest.main()
