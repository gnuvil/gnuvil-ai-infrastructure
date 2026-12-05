"""Static regression checks for the pinned router patch."""
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

PATH = Path(__file__).resolve().parents[1] / "services" / "llamacpp" / "router-safety.py"
SPEC = importlib.util.spec_from_file_location("router_safety", PATH)
PATCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PATCH)


class RouterSafetyTests(unittest.TestCase):
    def test_missing_or_duplicate_anchor_is_rejected(self):
        for source in ("changed", "old old"):
            with self.assertRaises(SystemExit):
                PATCH.patch_source(source, [("old", "new")], "fixture.cpp")

    def test_replacements_are_exact(self):
        self.assertEqual(PATCH.patch_source("left old right", [("old", "new")], "fixture.cpp"),
                         "left new right")

    def test_failed_second_file_leaves_first_unmodified(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "tools" / "server"
            directory.mkdir(parents=True)
            first = directory / "first.cpp"
            second = directory / "second.cpp"
            first.write_text("old")
            second.write_text("changed")
            previous = PATCH.PATCHES
            try:
                PATCH.PATCHES = {"first.cpp": [("old", "new")], "second.cpp": [("old", "new")]}
                with self.assertRaises(SystemExit):
                    PATCH.patch_sources(root)
                self.assertEqual(first.read_text(), "old")
                self.assertEqual(second.read_text(), "changed")
            finally:
                PATCH.PATCHES = previous
