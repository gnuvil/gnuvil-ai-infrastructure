"""Studio's built frontend: index.html is rechecked on every visit, hashed assets keep default caching."""
import asyncio
import sys
import tempfile
from pathlib import Path
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from _studio_env import ROOT, backend_on_path, is_missing_studio_dependency  # noqa: E402

backend_on_path()
try:
    from app.main import FrontendFiles
except (ModuleNotFoundError, RuntimeError) as error:
    if not is_missing_studio_dependency(error):
        raise
    FrontendFiles = None


def get(app, path, headers=()):
    """Runs one GET through the ASGI app and returns (status, headers as a lower-case dict)."""
    scope = {
        "type": "http", "method": "GET", "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": b"", "headers": [(k.encode(), v.encode()) for k, v in headers],
        "scheme": "http", "server": ("test", 80), "client": ("test", 1), "http_version": "1.1",
    }
    sent = []
    requested = []

    async def receive():
        # A real client sends its (empty) body once and then stays connected. Starlette watches for a
        # disconnect while it streams, so later calls must wait instead of returning straight away.
        if not requested:
            requested.append(True)
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=10))
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], {k.decode().lower(): v.decode() for k, v in start["headers"]}


@unittest.skipIf(FrontendFiles is None, "requires Studio's dependencies")
class FrontendCacheTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(self.dir.name)
        (root / "assets").mkdir()
        (root / "index.html").write_text("<!doctype html><script src=/assets/index-abc123.js></script>")
        (root / "assets/index-abc123.js").write_text("console.log(1)")
        (root / "favicon.svg").write_text("<svg/>")
        self.app = FrontendFiles(directory=str(root), html=True)

    def tearDown(self):
        self.dir.cleanup()

    def test_page_is_rechecked(self):
        for path in ("/", "/index.html", "/favicon.svg"):
            status, headers = get(self.app, path)
            self.assertEqual((status, headers.get("cache-control")), (200, "no-cache"), path)

    def test_unchanged_page_answers_304_with_no_cache(self):
        _, headers = get(self.app, "/")
        status, again = get(self.app, "/", [("if-none-match", headers["etag"])])
        self.assertEqual((status, again.get("cache-control")), (304, "no-cache"))

    def test_hashed_assets_keep_default_caching(self):
        status, headers = get(self.app, "/assets/index-abc123.js")
        self.assertEqual(status, 200)
        self.assertNotIn("cache-control", headers)


if __name__ == "__main__":
    unittest.main()
