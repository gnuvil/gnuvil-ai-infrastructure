"""Held drain preserves running work while closing new admission."""
from unittest.mock import Mock, patch
import threading
import unittest

from test_portal import comfy_lifecycle
import service_runtime as runtime


class HeldDrainTests(unittest.TestCase):
    def test_comfy_busy_queue_closes_admission_until_explicit_resume(self):
        server = Mock()
        server.prompt_queue.mutex = threading.RLock()
        server.prompt_queue.get_tasks_remaining.return_value = 1
        lifecycle = comfy_lifecycle.QueueLifecycle(server)
        state = lifecycle.state(action="drain", hold=True)
        self.assertTrue(state["busy"])
        self.assertTrue(state["drained"])
        with self.assertRaises(comfy_lifecycle.WorkAdmissionClosed):
            lifecycle.put("new work")
        server.prompt_queue.get_tasks_remaining.return_value = 0
        self.assertEqual((lifecycle.state()["busy"], lifecycle.state()["drained"]), (False, True))
        lifecycle.state(action="resume")
        lifecycle.put("allowed again")
        server.prompt_queue.put.assert_called_once_with("allowed again")

    def test_multiple_services_remain_drained_if_later_probe_fails(self):
        with patch.object(runtime, "probe", side_effect=[{"ready": True, "busy": True, "drained": True}, TimeoutError()]) as probe:
            with self.assertRaises(runtime.ControlRefused):
                runtime.hold_drain_services([{}, {}])
            self.assertEqual([call.args[1] for call in probe.call_args_list], ["drain", "drain"])
            self.assertTrue(all(call.kwargs == {"hold": True} for call in probe.call_args_list))

    def test_busy_waits_and_unknown_or_old_adapter_blocks(self):
        for state, expected in (({"ready": True, "busy": True, "drained": True}, False),
                                ({"ready": True, "busy": False, "drained": True}, True)):
            with patch.object(runtime, "probe", return_value=state):
                self.assertEqual(runtime.hold_drain_services([{}]), expected)
        for state in ({"ready": True, "busy": True, "drained": False},
                      {"ready": False, "busy": True, "drained": True}):
            with patch.object(runtime, "probe", return_value=state), self.assertRaises(runtime.ControlRefused):
                runtime.hold_drain_services([{}])

    def test_empty_service_group_is_never_drained(self):
        with self.assertRaises(runtime.ControlRefused):
            runtime.hold_drain_services([])

    def test_hold_not_allowed_for_resume_or_with_idle_threshold(self):
        spec = {"probe_url": "http://127.0.0.1:1234"}
        with self.assertRaises(ValueError):
            runtime.probe(spec, "resume", hold=True)
        with self.assertRaises(ValueError):
            runtime.probe(spec, "drain", hold=True, min_idle_seconds=1)


if __name__ == "__main__":
    unittest.main()
