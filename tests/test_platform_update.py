"""Fixed update operations with a local mailbox and injected host actions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

from test_platform_state import ADMIN, MEMBER, POLICY
from platform_api import handle
from platform_state import Store, timestamp
from platform_update import Mailbox, UpdateRefused, Worker, changes_for, gpu_impact

SOURCE, TARGET = "a" * 40, "b" * 40
SECRET = "a" * 48


class PlatformUpdateTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.store = Store(root / "platform.sqlite3", POLICY)
        directory = root / "updates"
        directory.mkdir(mode=0o700)
        self.mailbox = Mailbox(directory)
        self.worker = Worker(root, Path(self.store.path), self.mailbox)

    def test_admin_only_and_request_contains_no_commands(self):
        def request(actor, action, data):
            return handle(self.store, {"action": action, "data": data,
                          "identity": {"uid": actor.uid, "groups": list(actor.groups)[0], "token": SECRET}},
                          SECRET, updater=self.mailbox)

        for action, data in (("platform-update-status", {}), ("platform-update-request", {"operation": "check"})):
            with self.assertRaises(PermissionError):
                request(MEMBER, action, data)
        self.assertTrue(request(ADMIN, "platform-update-request", {"operation": "check"})["ok"])
        with self.assertRaises(ValueError):
            request(ADMIN, "platform-update-request", {"operation": "command", "command": "git status"})
        self.assertEqual(self.mailbox.read()["job"]["actor"], ADMIN.uid)

    def test_concurrent_requests_pin_one_commit_and_interruption_is_persistent(self):
        self.mailbox.save({"check": {"applicable": True, "current": SOURCE, "target": TARGET}})
        with self.assertRaises(UpdateRefused):
            self.mailbox.submit("apply", ADMIN.uid, SOURCE)

        def submit(actor):
            try:
                self.mailbox.submit("apply", actor.uid, TARGET)
                return True
            except UpdateRefused:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(submit, (ADMIN, MEMBER))), 1)
        self.assertEqual(self.mailbox.begin()["job"]["target"], TARGET)
        with self.assertRaises(UpdateRefused):
            with self.mailbox.reservation_admission():
                self.fail("예약을 차단해야 합니다")
        reopened = Mailbox(self.mailbox.directory)
        self.assertIsNone(reopened.begin())
        self.assertEqual(reopened.read()["last"]["status"], "failed")
        with reopened.reservation_admission():
            pass

    def test_update_refuses_unsupported_paths_and_selects_affected_services(self):
        self.assertFalse(any(changes_for(["docs/portal.md"]).values()))
        plan = changes_for(["services/portal/templates/index.html"])
        self.assertTrue(plan["portal"] and plan["build"])
        self.assertFalse(plan["controller"])
        self.assertTrue(changes_for(["scripts/platform_state.py"])["migration"])
        for path in ("ansible/playbook.yaml", "services/comfyui/Dockerfile", "scripts/platform_update.py", "compose.yaml"):
            with self.assertRaises(UpdateRefused):
                changes_for([path])

    def test_gpu_guard_checks_active_and_near_reservations(self):
        starts = datetime.now(timezone.utc) + timedelta(minutes=20)
        with self.store.transaction() as db:
            db.execute("""INSERT INTO leases(owner_uid,service_id,gpu_group,requested_minutes,purpose,status,created_at,scheduled_at)
                VALUES ('member','builtin:studio','builtin:studio',60,'','queued',?,?)""",
                       (timestamp(starts), timestamp(starts)))
        with closing(self.store.connect()) as db:
            self.assertTrue(gpu_impact(db)["near"])
        with patch.object(self.worker, "run") as run:
            with self.assertRaisesRegex(UpdateRefused, "25분"):
                self.worker.check_gpu()
            run.assert_not_called()
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET status='recovery_required'")
        with closing(self.store.connect()) as db:
            self.assertEqual(gpu_impact(db)["active"], "recovery_required")

    def test_worker_persists_safe_failure_and_retains_last_result(self):
        self.mailbox.save({"check": {"applicable": True, "current": SOURCE, "target": TARGET}})
        self.mailbox.submit("apply", ADMIN.uid, TARGET)
        with patch.object(self.worker, "protected"), patch.object(self.worker, "local_head", return_value=SOURCE), \
                patch.object(self.worker, "deploy", side_effect=UpdateRefused("사전 검증 실패")):
            self.worker.work()
        status = self.mailbox.read()
        self.assertEqual(status["last"]["error"], "사전 검증 실패")
        self.assertEqual(status["checkout"], SOURCE)
        self.assertFalse(status["check"]["applicable"])

    def test_portal_apply_skips_gpu_and_restores_on_health_failure(self):
        job = {"source": SOURCE, "target": TARGET, "operation": "apply", "log": []}
        self.worker.data = {"job": job}
        plan = changes_for(["services/portal/templates/index.html"])
        stage = self.mailbox.directory / "stage"
        with patch("platform_update.GPU_LOCK", self.mailbox.directory / "gpu.lock"), \
                patch.object(self.worker, "check_gpu") as gpu, \
                patch.object(self.worker, "build_portal") as build, \
                patch.object(self.worker, "git") as git, \
                patch.object(self.worker, "activate", side_effect=[UpdateRefused("상태 검사 실패"), None]):
            with self.assertRaisesRegex(UpdateRefused, "상태 검사 실패"):
                self.worker.critical_deploy(job, plan, stage)
        gpu.assert_not_called()
        self.assertEqual(build.call_args_list, [call(stage), call(self.worker.root)])
        self.assertEqual(git.call_args_list, [
            call("switch", "--detach", "--no-overwrite-ignore", TARGET),
            call("switch", "--detach", "--no-overwrite-ignore", SOURCE),
        ])
        self.assertEqual(self.mailbox.read()["job"]["phase"], "이전 커밋 복구 완료")

    def test_portal_apply_and_rollback_allow_active_gpu_and_new_reservations(self):
        now = timestamp(datetime.now(timezone.utc))
        with self.store.transaction() as db:
            db.execute("""INSERT INTO leases(owner_uid,service_id,gpu_group,requested_minutes,purpose,status,created_at)
                          VALUES ('member','builtin:studio','builtin:studio',60,'','ready',?)""", (now,))

        for operation, key, flag in (("apply", "check", "applicable"), ("rollback", "rollback", "available")):
            request = {"action": "platform-update-request", "data": {"operation": operation, "expected": TARGET},
                       "identity": {"uid": ADMIN.uid, "groups": list(ADMIN.groups)[0], "token": SECRET}}
            for path, allowed in (("services/portal/app.py", True), ("scripts/service-controller.py", False)):
                with self.subTest(operation=operation, path=path):
                    self.mailbox.save({key: {flag: True, "current": SOURCE, "target": TARGET, "plan": changes_for([path])}})
                    if allowed:
                        self.assertTrue(handle(self.store, request, SECRET, updater=self.mailbox)["ok"])
                        self.assertFalse(self.mailbox.read()["job"]["needs_idle_gpu"])
                        with self.mailbox.reservation_admission():
                            pass
                    else:
                        with self.assertRaisesRegex(UpdateRefused, "활성 GPU 사용권"):
                            handle(self.store, request, SECRET, updater=self.mailbox)
                        self.assertNotIn("job", self.mailbox.read())

    def test_controller_deploy_rechecks_gpu_before_checkout_or_restart(self):
        job = {"source": SOURCE, "target": TARGET, "operation": "apply", "log": []}
        self.worker.data = {"job": job}
        plan = changes_for(["scripts/service-controller.py"])
        with patch("platform_update.GPU_LOCK", self.mailbox.directory / "gpu.lock"), \
                patch.object(self.worker, "check_gpu", side_effect=UpdateRefused("GPU 사용 중")) as gpu, \
                patch.object(self.worker, "git") as git, patch.object(self.worker, "activate") as activate:
            with self.assertRaisesRegex(UpdateRefused, "GPU 사용 중"):
                self.worker.critical_deploy(job, plan, self.mailbox.directory / "stage")
        gpu.assert_called_once()
        git.assert_not_called()
        activate.assert_not_called()

    def test_deploy_uses_private_docker_config_under_protected_checkout_parent(self):
        job = {"source": SOURCE, "target": TARGET, "operation": "apply", "log": []}
        self.worker.data = {"job": job}
        project = self.mailbox.directory / "project"
        project.mkdir()
        self.worker.root = project
        (project / "configs").mkdir()
        for name in ("portal.yaml", "platform-policy.yaml"):
            (project / "configs" / name).write_text("{}")

        def git(*args, **kwargs):
            if args[0] == "ls-remote":
                return f"{TARGET}\trefs/heads/main"
            if args[:2] == ("worktree", "add"):
                (Path(args[3]) / "configs").mkdir(parents=True)
            return ""

        config_paths = []

        def inspect_runtime(job, plan, checkout):
            config = Path(self.worker.env["DOCKER_CONFIG"])
            config_paths.append(config)
            self.assertEqual(config.parent, checkout.parent)
            self.assertEqual(config.parent.parent, project.parent)
            self.assertEqual(config.stat().st_mode & 0o777, 0o700)
            (config / "buildx").mkdir()

        with patch.object(self.worker, "git", side_effect=git), patch.object(self.worker, "local_head", return_value=SOURCE), \
                patch.object(self.worker, "compare", return_value=["services/portal/app.py"]), \
                patch.object(self.worker, "changed_local_inputs", return_value=False), patch.object(self.worker, "run"), \
                patch.object(self.worker, "critical_deploy", side_effect=inspect_runtime):
            self.worker.deploy(job)
        self.assertFalse(config_paths[0].exists())
        self.assertNotIn("DOCKER_CONFIG", self.worker.env)

    def test_status_dir_must_be_private(self):
        os.chmod(self.mailbox.directory, 0o755)
        with self.assertRaises(UpdateRefused):
            Mailbox(self.mailbox.directory)
