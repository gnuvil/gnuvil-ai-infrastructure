"""Versioned service image approvals and SQLite upgrade safety."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC
from platform_state import Store, validate_spec
from platform_api import handle
from test_platform_api import req, SECRET

NEW_IMAGE = "ghcr.io/gnuvil/example:2.0@sha256:" + "b" * 64


class RevisionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "platform.db"
        self.store = Store(self.path, POLICY)
        self.store.register(MEMBER, SPEC)
        self.store.decide(ADMIN, SPEC["id"], True)

    def image(self):
        with self.store.connect() as db:
            return json.loads(db.execute("SELECT spec FROM services WHERE id=?", (SPEC["id"],)).fetchone()[0])["image"]

    def test_owner_requests_approval_and_previous_version_is_preserved(self):
        revision = self.store.request_image_update(MEMBER, SPEC["id"], NEW_IMAGE)
        self.assertEqual(self.image(), SPEC["image"])
        with self.assertRaises(PermissionError):
            self.store.decide_image_update(MEMBER, revision, True)
        self.store.decide_image_update(ADMIN, revision, True)
        self.assertEqual(self.image(), NEW_IMAGE)
        with self.store.connect() as db:
            rows = db.execute("SELECT spec, status FROM service_revisions ORDER BY id").fetchall()
        self.assertEqual([json.loads(row["spec"])["image"] for row in rows], [SPEC["image"], NEW_IMAGE])
        self.assertEqual([row["status"] for row in rows], ["approved", "approved"])
        rollback = self.store.request_image_update(MEMBER, SPEC["id"], SPEC["image"])
        self.store.decide_image_update(ADMIN, rollback, True)
        self.assertEqual(self.image(), SPEC["image"])

    def test_approval_rechecks_current_policy(self):
        self.store.register(MEMBER, {**SPEC, "id": "another-app", "cpus": 2})
        self.store.policy["resources"]["max_cpus"] = 1
        with self.assertRaises(ValueError):
            self.store.decide(ADMIN, "another-app", True)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM services WHERE id='another-app'").fetchone()[0], "pending")

    def test_reject_and_repeat_decision_never_changes_approved_version(self):
        revision = self.store.request_image_update(MEMBER, SPEC["id"], NEW_IMAGE)
        self.store.decide_image_update(ADMIN, revision, False)
        with self.assertRaises(ValueError):
            self.store.decide_image_update(ADMIN, revision, True)
        self.assertEqual(self.image(), SPEC["image"])

    def test_concurrent_admin_decisions_record_only_one(self):
        revision = self.store.request_image_update(MEMBER, SPEC["id"], NEW_IMAGE)
        def approve(_):
            try:
                self.store.decide_image_update(ADMIN, revision, True)
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(approve, range(2))), [False, True])
        self.assertEqual(self.image(), NEW_IMAGE)

    def test_owner_boundary_and_unsafe_images(self):
        with self.assertRaises(PermissionError):
            self.store.request_image_update(OTHER, SPEC["id"], NEW_IMAGE)
        for image in (SPEC["image"], "ghcr.io/a:latest@sha256:" + "b" * 64, "ghcr.io/a:1;id@sha256:" + "a" * 64):
            with self.subTest(image=image), self.assertRaises(ValueError):
                self.store.request_image_update(MEMBER, SPEC["id"], image)

    def test_concurrent_submissions_admit_one_pending_revision(self):
        def submit(_):
            try:
                return self.store.request_image_update(MEMBER, SPEC["id"], NEW_IMAGE) > 0
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(submit, range(2))), [False, True])

    def test_api_owner_and_admin_have_distinct_permissions(self):
        update = handle(self.store, req("platform-update-image", {"id": SPEC["id"], "image": NEW_IMAGE}), SECRET)
        revision = update["revision"]
        with self.assertRaises(PermissionError):
            handle(self.store, req("platform-decide-image", {"revision": revision, "approved": True}), SECRET)
        visible = handle(self.store, req("platform-list", {}), SECRET)["services"][0]
        self.assertEqual(visible["spec"]["image"], SPEC["image"])
        self.assertEqual(visible["revisions"][0]["image"], NEW_IMAGE)
        handle(self.store, req("platform-decide-image", {"revision": revision, "approved": True}, uid="admin", groups="gnuvil-admins"), SECRET)
        self.assertEqual(self.image(), NEW_IMAGE)

    def test_upgrade_from_v1_preserves_service_queue_and_decisions(self):
        path = Path(self.tmp.name) / "v1.db"
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE services (id TEXT PRIMARY KEY, owner_uid TEXT NOT NULL, spec TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL, decided_at TEXT, decided_by TEXT);
            CREATE TABLE leases (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_uid TEXT NOT NULL,
                service_id TEXT NOT NULL, gpu_group TEXT NOT NULL, requested_minutes INTEGER NOT NULL,
                purpose TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT,
                expires_at TEXT, extensions INTEGER NOT NULL DEFAULT 0, ended_at TEXT, reason TEXT);
            PRAGMA user_version=1;
        """)
        spec = json.dumps(validate_spec(SPEC, POLICY))
        db.execute("INSERT INTO services VALUES (?, ?, ?, ?, ?, ?, ?)", (SPEC["id"], MEMBER.uid, spec, "approved", "2026-01-01", "2026-01-02", ADMIN.uid))
        db.execute("INSERT INTO leases(owner_uid, service_id, gpu_group, requested_minutes, purpose, status, created_at) VALUES (?, ?, ?, 60, '', 'queued', '2026-01-03')", (MEMBER.uid, SPEC["id"], SPEC["id"]))
        db.commit()
        db.close()
        upgraded = Store(path, POLICY)
        with upgraded.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 29)
            self.assertEqual(db.execute("SELECT visibility FROM leases").fetchone()[0], "members")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE leases SET visibility='public'")
            self.assertEqual(db.execute("SELECT status FROM leases").fetchone()[0], "failed")
            self.assertEqual(db.execute("SELECT reason FROM leases").fetchone()[0], "legacy_approval_unverified")
            rev = db.execute("SELECT * FROM service_revisions").fetchone()
            self.assertEqual((rev["status"], rev["decided_by"], json.loads(rev["spec"])["image"]), ("approved", ADMIN.uid, SPEC["image"]))


if __name__ == "__main__":
    unittest.main()
