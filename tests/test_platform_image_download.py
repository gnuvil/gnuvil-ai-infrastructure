"""Image pulls against a simulated Docker CLI; no actual image download."""
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import Mock

from test_platform_state import POLICY, SPEC, MEMBER, OTHER, ADMIN
from test_platform_image import metadata
from platform_image_download import ImageDownloads, ImageDownloadWorker
from platform_state import Store


class DownloadTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'state.db', POLICY)
        self.store.register(MEMBER, SPEC)
        self.store.decide(ADMIN, SPEC['id'], True)
        with self.store.connect() as db:
            self.revision = db.execute('SELECT id FROM service_revisions').fetchone()[0]
        self.downloads = ImageDownloads(self.store)
        self.command = Mock(side_effect=lambda args, **kwargs: '{"DockerRootDir":"/tmp"}' if args[0] == 'info' else '')
        self.inspector = Mock(return_value=metadata(SPEC))
        self.worker = ImageDownloadWorker(self.store, Mock(is_current_member=lambda uid: True), command=self.command,
                    inspector=self.inspector, disk_usage=lambda _: Mock(free=30 * 1024**3), lock_path=Path(self.tmp.name) / 'pull.lock')

    def test_approval_owner_and_digest_verification(self):
        with self.assertRaises(PermissionError): self.downloads.request(OTHER, self.revision)
        self.downloads.request(MEMBER, self.revision)
        with self.assertRaises(ValueError): self.downloads.request(MEMBER, self.revision)
        self.assertEqual(self.downloads.history(OTHER), [])
        self.assertTrue(self.worker.tick())
        result = self.downloads.history(MEMBER)[0]
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['image_id'], metadata(SPEC)['Id'])
        pull = self.command.call_args_list[1].args[0]
        self.assertEqual(pull, ('image', 'pull', '--platform', 'linux/amd64', '--', SPEC['image']))

    def test_unavailable_disk_prevents_download(self):
        self.downloads.request(MEMBER, self.revision)
        self.worker.disk_usage = lambda _: Mock(free=0)
        self.worker.tick()
        self.assertEqual(self.downloads.history(MEMBER)[0]['status'], 'failed')
        self.assertEqual(self.command.call_count, 1)

    def test_uncertain_download_stops_subsequent_requests(self):
        self.downloads.request(MEMBER, self.revision)
        self.inspector.return_value = {**metadata(SPEC), 'RepoDigests': ['ghcr.io/other@sha256:' + 'f'*64]}
        self.worker.tick()
        self.assertEqual(self.downloads.history(MEMBER)[0]['status'], 'recovery_required')
        self.assertFalse(self.worker.tick())
        with self.assertRaises(PermissionError):
            self.worker.clear_uncertain(MEMBER, 1)
        self.worker.clear_uncertain(ADMIN, 1)
        self.assertEqual(self.downloads.history(MEMBER)[0]['status'], 'failed')

    def test_restart_requires_operator_recovery(self):
        self.downloads.request(MEMBER, self.revision)
        with self.store.transaction() as db:
            db.execute("UPDATE image_downloads SET status='downloading'")
        self.worker.recover_after_restart()
        self.assertEqual(self.downloads.history(MEMBER)[0]['status'], 'recovery_required')
        self.assertFalse(self.worker.tick())
