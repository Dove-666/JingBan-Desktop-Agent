"""Actual RPC/service prelaunch failure and subsequent fresh-task recovery.

The Node executable becomes unavailable after durable admission, so the
service's prelaunch validation fails. A fresh task can still use the installed
Harness SDK once runtime discovery recovers.
"""
import unittest
from unittest.mock import patch

from PySide6.QtCore import QThreadPool

from tests import test_remote_agent_queue as fixture
from tests.test_remote_controller import spin_until
from desktop_pet.agents.guardian_native import OwnedProcess
from desktop_pet.agents.service import _DSH_VERSION, dsh_installation, node_executable


@unittest.skipUnless(node_executable() is not None and all(
    version == _DSH_VERSION for version in dsh_installation().values()),
    "Pinned official DSH runtime is not installed")
class PrelaunchFailureReviewTests(unittest.TestCase):
    setUpClass = classmethod(fixture.RemoteAgentQueueTests.setUpClass.__func__)
    setUp = fixture.RemoteAgentQueueTests.setUp
    tearDown = fixture.RemoteAgentQueueTests.tearDown
    rpc = fixture.RemoteAgentQueueTests.rpc
    configure = fixture.RemoteAgentQueueTests.configure
    send = fixture.RemoteAgentQueueTests.send
    job = fixture.RemoteAgentQueueTests.job

    def test_actual_validation_failure_without_any_launch_must_not_hold_unknown_slot_forever(self):
        model = self.configure([("write", {"file_path": "b.txt", "content": "B"}),
            ("read", {"file_path": "b.txt"}), fixture.BREPLY])
        self.assertTrue(self.rpc("status")["result"]["agent_available"])
        coordinator = self.chat._agent_queue
        clock = [1000.0]
        coordinator.queue._clock = lambda: clock[0]
        self.chat._set_busy(True)
        first = self.send(fixture.A)
        self.assertEqual("queued", self.job(first).state)
        service = self.chat._agent_service
        with patch.object(service, "execute", wraps=service.execute) as actual_execute, \
             patch.object(OwnedProcess, "create", wraps=OwnedProcess.create) as actual_native:
            with patch("desktop_pet.agents.service.node_executable", return_value=None):
                self.chat._set_busy(False)
                spin_until(lambda: actual_execute.call_count == 1, timeout=8)
                spin_until(lambda: not self.chat.busy and not QThreadPool.globalInstance().activeThreadCount(), timeout=8)
            self.assertEqual(0, actual_native.call_count)
            self.assertIsNone(coordinator._active)
            first_job = self.job(first)
            self.assertEqual("interrupted", first_job.state)
            self.assertIsNotNone(first_job.worker_closed_at)
            self.assertIsNone(first_job.reply_id)
            self.assertFalse(coordinator.effect_barrier())
            row = self.chat.store.read_message(self.cid, first["message_id"])
            self.assertEqual("failed", row["metadata"]["request_status"])
            self.assertEqual("gui_runtime_missing", row["metadata"]["agent_error_code"])
            self.assertEqual([], model.planner_calls)
            self.assertTrue(self.rpc("status")["result"]["agent_available"])
            second = self.send(fixture.B)
            spin_until(lambda: self.job(second).state == "completed", timeout=15)
            spin_until(lambda: not self.chat.busy and not QThreadPool.globalInstance().activeThreadCount(), timeout=8)
            self.assertEqual(2, actual_execute.call_count)
            roots = [call for call in actual_native.call_args_list
                     if any(str(arg).endswith("worker.mjs") for arg in call.args[1])]
            self.assertEqual(1, len(roots))
            self.assertEqual(3, len(model.planner_calls))
            self.assertFalse((self.workspace / "a.txt").exists())
            self.assertEqual("B", (self.workspace / "b.txt").read_text())
            self.assertEqual(fixture.BREPLY, self.chat.store.load_messages(self.cid)[-1]["content"])
            first_job, second_job = self.job(first), self.job(second)
            self.assertEqual("interrupted", first_job.state)
            self.assertIsNone(first_job.reply_id)
            self.assertIsNotNone(second_job.worker_closed_at)
            self.assertFalse(coordinator.effect_barrier())

    def test_actual_rpc_native_attempt_error_preserves_unknown_barrier_and_never_replays(self):
        model = self.configure([])
        coordinator = self.chat._agent_queue
        clock = [1000.0]
        coordinator.queue._clock = lambda: clock[0]
        with patch.object(OwnedProcess,"create",side_effect=OSError("SYNTHETIC_PRIVATE_LAUNCH_ERROR")) as native:
            first = self.send(fixture.A)
            spin_until(lambda: native.call_count == 1, timeout=8)
            spin_until(lambda: not self.chat.busy and not QThreadPool.globalInstance().activeThreadCount(), timeout=8)
            context = coordinator._active
            self.assertIsNotNone(context)
            self.assertIsNotNone(context.attempt)
            self.assertIsNone(context.handle)
            self.assertIsNone(self.chat._agent_service.execution_no_launch(context.attempt))
            clock[0] += 31
            self.chat._pump_agent_queue()
            second = self.send(fixture.B)
            self.chat._pump_agent_queue()
            self.assertEqual("unknown", self.job(first).state)
            self.assertIsNone(self.job(first).worker_closed_at)
            self.assertEqual("queued", self.job(second).state)
            self.assertTrue(coordinator.effect_barrier())
            self.assertEqual(1, native.call_count)
            self.assertEqual([], model.planner_calls)
            self.assertFalse((self.workspace / "a.txt").exists())


if __name__ == "__main__": unittest.main()
