"""Offline checks with temporary stand-ins for the two Qwen bodies."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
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


class Metadata(TestCase):
    """verify_metadata with stand-ins for the GGUF headers."""
    def check(self, *changed):
        qwen = {"general.architecture": "qwen4exp", "qwen4exp.nextn_predict_layers": 1,
                "tokenizer.ggml.tokens": range(248320)}
        gemma = {"general.architecture": "gemma4", "tokenizer.ggml.tokens": [1], "gemma4.embedding_length": 8,
                 "gemma4.attention.sliding_window": 4}
        draft = {"general.architecture": "gemma4-assistant", "tokenizer.ggml.tokens": [1],
                 "gemma4-assistant.embedding_length_out": 8, "gemma4-assistant.attention.sliding_window": 4}
        files = {"gemma": (gemma, ()), "draft": (draft, ())}
        for name in ("a", "b", "c"):
            files[name] = (dict(qwen, extra=1) if name in changed else qwen, ("t",))

        def reader(name):
            return SimpleNamespace(metadata=files[name][0], tensors=files[name][1], find=lambda prefix: True)
        with patch.dict("sys.modules", gguf_reader=SimpleNamespace(GGUFFile=reader)):
            prepare.verify_metadata(["a", "b", "c"], "gemma", "draft")

    def test_all_qwens_must_match(self):
        self.check()
        for name in ("a", "b", "c"):
            with self.assertRaisesRegex(ValueError, "geometry changed"):
                self.check(name)
