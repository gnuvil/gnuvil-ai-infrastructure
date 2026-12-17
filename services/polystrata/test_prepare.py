"""Offline checks with temporary stand-ins for the two Qwen bodies."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import prepare


class MergedModels(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.source = root / "original"
        self.hashes = {"sc117.gguf": sha256(b"raw").hexdigest(),
                       "multilingual.gguf": sha256(b"adapter").hexdigest(),
                       "sc117.merged.gguf": sha256(b"merged").hexdigest()}
        override = patch.multiple(prepare, DATA=root, QWEN={"sc117": self.source})
        override.start()
        self.addCleanup(override.stop)
        self.body = prepare.merged_path("sc117", self.hashes)
        self.body.parent.mkdir(parents=True)

    def test_reuse_without_source(self):
        self.body.write_bytes(b"merged")
        with patch.object(prepare, "adapted_model") as merge:
            self.assertEqual(prepare.qwen_body("sc117", self.hashes), self.body)
            merge.assert_not_called()

    def test_bad_output_preserved_even_with_matching_local_stamp(self):
        self.body.write_bytes(b"damaged")
        self.body.with_suffix(".sha256").write_text(prepare.digest(self.body))
        self.source.write_bytes(b"raw")
        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            prepare.qwen_body("sc117", self.hashes)
        self.assertEqual(self.body.read_bytes(), b"damaged")

    def test_reject_wrong_source_before_merge(self):
        self.source.write_bytes(b"merged")
        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            prepare.qwen_body("sc117", self.hashes)

    def test_first_merge(self):
        self.source.write_bytes(b"raw")
        with patch.object(prepare, "adapted_model", lambda src, adapter, dest: dest.write_bytes(b"merged")), \
                patch("prepare.shutil.disk_usage") as disk:
            disk.return_value.free = 8 * 2**30
            self.assertEqual(prepare.qwen_body("sc117", self.hashes), self.body)
        self.assertEqual(self.source.read_bytes(), b"raw")
