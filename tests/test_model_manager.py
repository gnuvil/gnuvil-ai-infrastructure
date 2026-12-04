"""Model management tests use temporary files and mocked HTTP; no model downloads."""
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import model_manager as mm


class ModelManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manager = mm.ModelManager(self.root, require_mount=False)

    def test_only_public_huggingface_repository_urls(self):
        self.assertEqual(mm.parse_repo('https://huggingface.co/org/model'), 'org/model')
        self.assertEqual(mm.parse_repo('https://huggingface.co/org/model/blob/main/model.gguf'), 'org/model')
        self.assertEqual(mm.parse_reference('https://huggingface.co/org/model/blob/main/sub/model.gguf'),
                         ('org/model', 'main', 'sub/model.gguf'))
        for url in ('http://huggingface.co/org/model', 'https://huggingface.co.evil.test/org/model',
                    'https://huggingface.co/org/model?token=secret', 'https://huggingface.co/org/../secret'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                mm.parse_repo(url)
        self.assertFalse(mm.safe_url('https://127.0.0.1/model'))
        self.assertFalse(mm.safe_url('https://hf.co.evil.test/model'))

    def test_download_verifies_content_and_never_exposes_partial(self):
        body = b'GGUF mock contents'
        item = {'name': 'model.gguf', 'size': len(body), 'sha256': hashlib.sha256(body).hexdigest()}
        self.manager.job = {'state': 'downloading', 'bytes': 0}
        with patch.object(mm, 'open_url', return_value=io.BytesIO(body)):
            self.manager._download('org/model', 'a' * 40, item)
        self.assertEqual((self.root / 'model.gguf').read_bytes(), body)
        self.assertEqual(self.manager.job['state'], 'complete')
        self.assertFalse((self.root / '.model.gguf.gnuvil-download').exists())
        (self.root / 'model.gguf').unlink()
        self.manager.job = {'state': 'downloading', 'bytes': 0}
        with patch.object(mm, 'open_url', return_value=io.BytesIO(b'corrupt')):
            self.manager._download('org/model', 'a' * 40, item)
        self.assertEqual(self.manager.job['state'], 'error')
        self.assertFalse((self.root / 'model.gguf').exists())
        self.assertFalse((self.root / '.model.gguf.gnuvil-download').exists())

    def test_listing_and_deletion_ignore_symlinks_and_other_files(self):
        (self.root / 'model.gguf').write_bytes(b'model')
        (self.root / 'outside.txt').write_bytes(b'other')
        (self.root / 'link.gguf').symlink_to(self.root / 'outside.txt')
        self.assertEqual([x['name'] for x in self.manager.list()['files']], ['model.gguf'])
        for name in ('../outside.txt', 'link.gguf', 'outside.txt'):
            with self.assertRaises(ValueError):
                self.manager.delete(name)
        self.manager.delete('model.gguf')
        self.assertEqual((self.root / 'outside.txt').read_bytes(), b'other')
        (self.root / '모델 이름.gguf').write_bytes(b'model')
        self.manager.delete('모델 이름.gguf')
        self.assertFalse((self.root / '모델 이름.gguf').exists())

    def test_catalog_requires_pinned_commit_and_sha256(self):
        body = {'sha': 'a' * 40, 'siblings': [
            {'rfilename': 'good.gguf', 'lfs': {'sha256': 'b' * 64, 'size': 100}},
            {'rfilename': 'bad.gguf', 'size': 100},
            {'rfilename': '../escape.gguf', 'lfs': {'sha256': 'b' * 64, 'size': 100}},
        ]}
        with patch.object(mm, 'open_url', return_value=io.BytesIO(json.dumps(body).encode())):
            self.manager._inspect('org/model')
        self.assertEqual([x['name'] for x in self.manager.catalog], ['good.gguf'])
        self.assertEqual(self.manager.commit, 'a' * 40)

    def test_existing_partial_is_not_deleted_after_failed_download(self):
        partial = self.root / '.model.gguf.gnuvil-download'
        partial.write_bytes(b'existing')
        self.manager.job = {'state': 'downloading'}
        with patch.object(mm, 'open_url', return_value=io.BytesIO(b'x')):
            self.manager._download('org/model', 'a' * 40, {'name': 'model.gguf', 'size': 1, 'sha256': 'a' * 64})
        self.assertEqual(partial.read_bytes(), b'existing')

    def test_existing_model_can_be_deleted_without_touching_active_download(self):
        model = self.root / 'old-model.gguf'
        partial = self.root / '.new-model.gguf.gnuvil-download'
        model.write_bytes(b'old')
        partial.write_bytes(b'download-in-progress')
        self.manager.job = {'state': 'downloading', 'name': 'new-model.gguf', 'bytes': partial.stat().st_size}
        self.manager.delete(model.name)
        self.assertFalse(model.exists())
        self.assertEqual(partial.read_bytes(), b'download-in-progress')
        self.assertEqual(self.manager.job['state'], 'downloading')


if __name__ == '__main__':
    unittest.main()
