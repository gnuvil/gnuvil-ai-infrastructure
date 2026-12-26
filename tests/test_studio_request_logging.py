"""STUDIO_REQUEST_LOG: generation prompts in the console log and the operator request dashboard."""
import os
import sys
from pathlib import Path
from unittest import mock
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/studio/app/backend"))
from app.services import request_logging  # noqa: E402  (standard library only)


class RequestLogSwitchTests(unittest.TestCase):
    def setUp(self):
        request_logging.clear_generation_requests()
        self.addCleanup(request_logging.clear_generation_requests)

    def test_on_by_default_keeps_the_prompt(self):
        with mock.patch.dict(os.environ, {}, clear=True), self.assertLogs("uvicorn.error", "INFO") as logs:
            request_logging.log_generation_request("/api/generate", {"prompt": "a fox in snow"})
            request_logging.associate_generation_with_current_request(7)
        [event] = request_logging.list_generation_requests()
        self.assertEqual((event["payload"]["prompt"], event["generation_id"]), ("a fox in snow", 7))
        self.assertIn("a fox in snow", logs.output[0])

    def test_off_keeps_nothing(self):
        for value in ("off", "OFF", "0", "false", "no", " off "):
            with mock.patch.dict(os.environ, {"STUDIO_REQUEST_LOG": value}), \
                    mock.patch.object(request_logging.logger, "info") as info:
                self.assertEqual(request_logging.log_generation_request("/api/generate", {"prompt": "secret"}),
                                 {"endpoint": "/api/generate"})
                request_logging.associate_generation_with_current_request(8)
                info.assert_not_called()
            self.assertEqual(request_logging.list_generation_requests(), [], value)

    def test_a_long_value_is_cut_for_both_the_feed_and_the_console(self):
        with mock.patch.dict(os.environ, {}, clear=True), self.assertLogs("uvicorn.error", "INFO") as logs:
            request_logging.log_generation_request("/api/generate", {"prompt": "x" * 9000})
        [event] = request_logging.list_generation_requests()
        prompt = event["payload"]["prompt"]
        self.assertTrue(prompt.endswith("…(cut)"))
        self.assertLess(len(prompt), 9000)
        # the console copy is cut as well, so one oversized request cannot flood the log
        self.assertLess(len(logs.output[0]), 9000)

    def test_off_does_not_tag_a_later_logged_request(self):
        with mock.patch.dict(os.environ, {}, clear=True), self.assertLogs("uvicorn.error", "INFO"):
            request_logging.log_generation_request("/api/generate", {"prompt": "first"})
        with mock.patch.dict(os.environ, {"STUDIO_REQUEST_LOG": "off"}):
            request_logging.log_generation_request("/api/generate", {"prompt": "second"})
            request_logging.associate_generation_with_current_request(9)
        [event] = request_logging.list_generation_requests()
        self.assertNotIn("generation_id", event)


if __name__ == "__main__":
    unittest.main()
