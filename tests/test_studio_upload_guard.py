"""Studio uploads: a caller-chosen name must not leave UPLOADS_DIR, and the size is capped."""
import io
import sys
import tempfile
from pathlib import Path
from unittest import mock
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from fastapi import HTTPException
    from starlette.datastructures import UploadFile
    from app.services import uploads
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    HTTPException = UploadFile = uploads = None


def upload(filename, content):
    return UploadFile(io.BytesIO(content), filename=filename)


@unittest.skipIf(uploads is None, "requires Studio's FastAPI and multipart dependencies")
class UploadNameTests(unittest.TestCase):
    def test_directory_parts_are_dropped(self):
        # The reported hole: "../app.db" reached UPLOADS_DIR/.. and wrote outside the folder.
        self.assertEqual(uploads.safe_name("../app.db", "upload.png"), "app.db")
        self.assertEqual(uploads.safe_name("/etc/passwd", "upload.png"), "passwd")
        self.assertEqual(uploads.safe_name("a/b/c.png", "upload.png"), "c.png")

    def test_a_missing_name_falls_back_to_the_default(self):
        self.assertEqual(uploads.safe_name(None, "upload.png"), "upload.png")
        self.assertEqual(uploads.safe_name("", "mask.png"), "mask.png")

    def test_a_bare_dot_or_dotdot_is_refused(self):
        # Path("..").name is still "..", so shortening alone would not contain it.
        for name in (".", ".."):
            with self.assertRaises(HTTPException) as caught:
                uploads.safe_name(name, "upload.png")
            self.assertEqual(caught.exception.status_code, 400)

    def test_saving_writes_inside_uploads_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            alias = Path(tmp) / "alias"
            target = Path(tmp) / "uploads"
            target.mkdir()
            alias.symlink_to(target, target_is_directory=True)
            with mock.patch.object(uploads, "UPLOADS_DIR", alias):
                path = uploads.save_upload("shot.png", b"data")
            self.assertEqual(path, target.resolve() / "shot.png")
            self.assertEqual(path.read_bytes(), b"data")


@unittest.skipIf(uploads is None, "requires Studio's FastAPI and multipart dependencies")
class UploadSizeTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_oversized_upload_is_refused(self):
        with mock.patch.object(uploads, "MAX_UPLOAD_BYTES", 16):
            with self.assertRaises(HTTPException) as caught:
                await uploads.read_upload(upload("a.png", b"x" * 17), "upload.png")
            self.assertEqual(caught.exception.status_code, 413)

    async def test_a_normal_upload_passes_through(self):
        with mock.patch.object(uploads, "MAX_UPLOAD_BYTES", 1024):
            name, content = await uploads.read_upload(upload("../a.png", b"x" * 10), "upload.png")
        self.assertEqual((name, content), ("a.png", b"x" * 10))


if __name__ == "__main__":
    unittest.main()
