"""Synthetic host probes; no production contact or engine calls."""
from contextlib import redirect_stdout
import importlib.util
import io
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import test_platform_state  # Adds scripts to the test path.

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/platform-preflight.py"
spec = importlib.util.spec_from_file_location("platform_preflight", SCRIPT)
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


class PreflightTests(TestCase):
    def test_gpu_baseline_requires_one_volta_gpu_and_expected_driver(self):
        with patch.object(preflight.shutil, "which", return_value="/usr/bin/nvidia-smi"), \
             patch.object(preflight, "output", return_value="Tesla V100-PCIE-16GB, 7.0, 16384, 580.12\n") as result:
            self.assertTrue(preflight.gpu_baseline())
            result.return_value += result.return_value
            self.assertFalse(preflight.gpu_baseline())
            result.return_value = "Tesla V100-PCIE-16GB, 7.0, 16384, 590.12"
            self.assertFalse(preflight.gpu_baseline())

    def test_failure_reports_label_without_host_output(self):
        checks = preflight.Checks()

        def fail():
            raise preflight.RuntimeRefused("private engine output")

        report = io.StringIO()
        with redirect_stdout(report):
            checks.run("storage", fail)
            checks.run("next", lambda: True)
        self.assertEqual(report.getvalue().splitlines(), ["FAIL: storage", "PASS: next"])
        self.assertEqual(checks.failed, 1)

    def test_running_container_from_removed_cpu_features_fails_the_check(self):
        with patch.object(preflight, "output", return_value="") as result:
            self.assertTrue(preflight.no_removed_cpu_workloads())
            labels = [call.args[-1] for call in result.call_args_list]
            self.assertEqual(labels, ["label=org.gnuvil.cpu.run", "label=org.gnuvil.member-web"])
            result.return_value = "a" * 64 + "\n"
            self.assertFalse(preflight.no_removed_cpu_workloads())
