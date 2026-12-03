"""Independent fixed process/pipe review. No models or physical desktop.

Synthetic readers self-limit. Faulty pipe/watchdog callbacks are always released
in finally; only exact locally created Popen/job handles may be stopped.
"""
import io
import subprocess
import sys
import threading
import unittest
from uuid import uuid4

from desktop_pet.agents import AgentError, AgentRequest, AgentService, AgentSettings
from desktop_pet.agents import service as host
from desktop_pet.agents.staged_input import StagedRunInput, StagedInputError


def spawn_sleep():
    process = subprocess.Popen([sys.executable, "-I", "-u", "-c", "import time; print('QA_READY',flush=True);time.sleep(15)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        creationflags=0x08000000 if sys.platform == "win32" else 0)
    if process.stdout.readline().strip() != b"QA_READY":
        process.kill(); process.wait(timeout=2)
        raise AssertionError("Fixed owned reader failed")
    return process


def close_process(process):
    if process.poll() is None: process.kill()
    process.wait(timeout=3)
    for pipe in (process.stdin, process.stdout):
        if not pipe.closed: pipe.close()


class StagedPipeReviewTests(unittest.TestCase):
    def bind(self, process):
        service, cancel = AgentService(), threading.Event()
        handle = service._worker_lifecycle.register(process, "qa-fixed-staged-run", str(uuid4()))
        tree = host._ProcessTree(process)
        service._worker_lifecycle.attach_tree(handle, tree)
        service._worker_handles[process.pid] = handle
        service._processes[process.pid] = cancel, tree
        self.addCleanup(service.shutdown)
        return service, cancel, handle

    def test_partial_io_failure_is_terminal_and_cannot_append_or_commit(self):
        accepted, calls = bytearray(), []
        class Pipe:
            def write(self, raw):
                calls.append(bytes(raw))
                if len(calls) == 1:
                    accepted.extend(bytes(raw)[:3]); return 3
                raise OSError("QA_PRIVATE_WRITER_EXCEPTION")
            def flush(self): pass
        writer = StagedRunInput(Pipe(), stop_owned=lambda: None, cancellation_event=threading.Event())
        writer.start()
        try:
            with self.assertRaisesRegex(StagedInputError, "WORKER_INPUT_WRITE_FAILED") as failed:
                writer.stage(b'{"qa":true}')
            self.assertNotIn("QA_PRIVATE", str(failed.exception))
            count = len(calls)
            with self.assertRaises(StagedInputError): writer.stage(b'"suffix":1}')
            with self.assertRaises(StagedInputError): writer.commit()
            self.assertEqual(len(calls), count)
            self.assertNotIn(b"\n", accepted)
        finally:
            self.assertTrue(writer.close())

    @unittest.skipUnless(sys.platform == "win32", "exact native owned-job proof")
    def test_active_noncooperating_writer_cannot_mint_receipt_or_free_registry(self):
        process = spawn_sleep(); self.addCleanup(close_process, process)
        service, cancel, handle = self.bind(process)
        entered, release, failures = threading.Event(), threading.Event(), []
        class Pipe:
            def write(self, raw): entered.set(); release.wait(5); return len(raw)
            def flush(self): pass
        writer = StagedRunInput(Pipe(), stop_owned=lambda: service._worker_lifecycle.request_stop(handle), cancellation_event=cancel, stage_timeout=.05)
        service._worker_input_writers[handle] = writer
        writer.start()
        def write():
            try: writer.stage(b'{"qa":true}')
            except StagedInputError as failure: failures.append(failure.code)
        thread = threading.Thread(target=write, daemon=True); thread.start()
        try:
            self.assertTrue(entered.wait(1)); process.wait(timeout=2)
            self.assertTrue(thread.is_alive())
            self.assertIsNone(service._settle_worker(handle, timeout_seconds=.05))
            self.assertIsNone(service.worker_closure(handle))
            self.assertIn(process.pid, service._processes)
            self.assertIn(handle, service._worker_input_writers)
            with self.assertRaises(AgentError) as busy:
                service.execute(AgentSettings(), "unused", AgentRequest("Fixed QA task", "agent"),
                                {"api": {"base_url": "https://example.invalid/v1", "model": "fixture"}})
            self.assertEqual(busy.exception.code, "busy")
        finally:
            release.set(); thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertTrue(writer.close())
            receipts = service.reconcile_worker_closures(timeout_seconds=.2)
            self.assertEqual(len(receipts), 1)
            self.assertTrue(service.validate_worker_closure(handle, receipts[0]))
            self.assertFalse(service._processes)
        self.assertEqual(failures, ["WORKER_INPUT_STAGE_TIMEOUT"])

    @unittest.skipUnless(sys.platform == "win32", "exact native owned-job proof")
    def test_unjoined_watchdog_retains_registry_even_after_parent_reaping(self):
        process = spawn_sleep(); self.addCleanup(close_process, process)
        service, cancel, handle = self.bind(process)
        entered, release = threading.Event(), threading.Event()
        def stop():
            entered.set(); release.wait(5)
            service._worker_lifecycle.request_stop(handle)
        writer = StagedRunInput(io.BytesIO(), stop_owned=stop, cancellation_event=cancel)
        service._worker_input_writers[handle] = writer
        writer.start(); writer.stage(b'{}'); cancel.set()
        try:
            self.assertTrue(entered.wait(1))
            self.assertIsNone(service._settle_worker(handle, timeout_seconds=.02))
            self.assertIn(process.pid, service._processes)
            self.assertIn(handle, service._worker_input_writers)
            self.assertIsNone(service.worker_closure(handle))
        finally:
            release.set(); self.assertTrue(writer.close())
            receipts = service.reconcile_worker_closures(timeout_seconds=.2)
            self.assertEqual(len(receipts), 1)
            self.assertTrue(service.validate_worker_closure(handle, receipts[0]))

    @unittest.skipUnless(sys.platform == "win32", "exact native owned-job proof")
    def test_watchdog_stops_only_its_exact_owned_tree(self):
        owned, control = spawn_sleep(), spawn_sleep()
        self.addCleanup(close_process, owned); self.addCleanup(close_process, control)
        service, cancel, handle = self.bind(owned)
        writer = StagedRunInput(owned.stdin, stop_owned=lambda: service._worker_lifecycle.request_stop(handle), cancellation_event=cancel, stage_timeout=.08)
        writer.start()
        try:
            with self.assertRaisesRegex(StagedInputError, "WORKER_INPUT_STAGE_TIMEOUT"):
                writer.stage(b'x' * (8 * 1024 * 1024))
            owned.wait(timeout=2)
            self.assertIsNone(control.poll())
            receipt = service._settle_worker(handle, timeout_seconds=.2)
            self.assertTrue(service.validate_worker_closure(handle, receipt))
        finally:
            self.assertTrue(writer.close())
