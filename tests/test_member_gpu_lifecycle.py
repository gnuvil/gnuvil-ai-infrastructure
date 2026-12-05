"""Exercise admission and the member GPU lifecycle HTTP contract locally."""
import threading
import unittest

import test_platform_state  # Adds scripts to the test path.
from member_gpu_lifecycle import WorkClosed, WorkGate, lifecycle_listener
from service_runtime import hold_drain_services, probe


class MemberGpuLifecycleTests(unittest.TestCase):
    def test_drain_is_latched_even_if_app_becomes_ready_later(self):
        gate = WorkGate()
        self.assertFalse(gate.state()["ready"])
        self.assertTrue(gate.state(drain=True)["drained"])
        gate.mark_ready()
        with self.assertRaises(WorkClosed), gate.work():
            self.fail("work should not enter a drained app")

    def test_controller_waits_for_existing_work_and_rejects_new_work(self):
        gate = WorkGate()
        gate.mark_ready()
        active, finish = threading.Event(), threading.Event()

        def run_job():
            with gate.work():
                active.set()
                finish.wait(3)

        thread = threading.Thread(target=run_job)
        thread.start()
        try:
            self.assertTrue(active.wait(1))
            with lifecycle_listener(gate, address="127.0.0.1", port=0) as port:
                target = {"probe_url": f"http://127.0.0.1:{port}"}
                self.assertTrue(probe(target)["busy"])
                self.assertFalse(hold_drain_services([target]))
                with self.assertRaises(WorkClosed), gate.work():
                    self.fail("new work entered after a controller drain")
                finish.set()
                thread.join(1)
                self.assertTrue(hold_drain_services([target]))
        finally:
            finish.set()
            thread.join(1)
