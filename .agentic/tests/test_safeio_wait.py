"""Child-exit wakeups without a fixed polling delay (AWF-272)."""
from __future__ import annotations

import os
from pathlib import Path
import statistics
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_only  # noqa: E402,F401

from agentic import ValidationError, safeio


def python(source):
    return [sys.executable, "-B", "-c", source]


class ChildExitWaitTests(unittest.TestCase):
    def test_repeated_fast_children_have_no_fixed_event_poll_delay(self):
        # Measure only the old polling wait, excluding host load, interpreter
        # startup and pipe cleanup. Repetitions and a structural assertion avoid
        # a single fragile end-to-end wall-clock threshold.
        owner = threading.current_thread()
        event_wait = threading.Event.wait
        process_wait = subprocess.Popen.wait
        polling_delays = []
        timed_waits = []
        current_delays = []

        def event_wait_record(event, timeout=None):
            started = time.monotonic()
            try:
                return event_wait(event, timeout)
            finally:
                if threading.current_thread() is owner and timeout == 0.01:
                    current_delays.append(time.monotonic() - started)

        def process_wait_record(process, timeout=None):
            if threading.current_thread() is owner and timeout is not None:
                timed_waits.append(timeout)
            return process_wait(process, timeout=timeout)

        with mock.patch.object(threading.Event, "wait", event_wait_record), \
                mock.patch.object(subprocess.Popen, "wait", process_wait_record):
            for _ in range(24):
                current_delays.clear()
                result = safeio.run_bounded(python("print('ready')"))
                self.assertEqual(0, result.returncode)
                self.assertEqual(("ready" + os.linesep).encode(), result.stdout)
                self.assertEqual(b"", result.stderr)
                self.assertTrue(result.stdout_eof)
                self.assertFalse(result.stdout_read_error)
                self.assertFalse(result.completion_error)
                polling_delays.append(sum(current_delays))
        self.assertLess(statistics.median(polling_delays), 0.005)
        self.assertEqual([0] * 24, polling_delays)
        self.assertTrue(timed_waits, "the child itself must supply the wakeup")
        self.assertTrue(all(0 <= value <= 0.01 for value in timed_waits))

    def test_cancellation_interrupts_a_ready_long_child_promptly(self):
        cancelled = threading.Event()
        observed = []

        def cancel_on_output(channel, chunk):
            if channel == "stdout" and chunk:
                observed.append(time.monotonic())
                cancelled.set()

        started = time.monotonic()
        with self.assertRaisesRegex(ValidationError, "SUBPROCESS_CANCELLED") as raised:
            safeio.run_bounded(
                python("import time; print('ready', flush=True); time.sleep(10)"),
                cancel_event=cancelled, stream_sink=cancel_on_output, timeout=5,
            )
        finished = time.monotonic()
        self.assertEqual(1, len(observed))
        self.assertGreaterEqual(observed[0], started)
        self.assertLess(finished - observed[0], 1)
        self.assertIsNotNone(raised.exception.returncode)
        self.assertFalse(raised.exception.completion_error)

    def test_wait_uses_remaining_deadline_without_raising_timeout(self):
        process_wait = subprocess.Popen.wait
        waits = []

        def record(process, timeout=None):
            if timeout is not None:
                waits.append(timeout)
            return process_wait(process, timeout=timeout)

        with mock.patch.object(subprocess.Popen, "wait", record), \
                self.assertRaisesRegex(ValidationError, "SUBPROCESS_TIMEOUT"):
            safeio.run_bounded(python("import time; time.sleep(10)"), timeout=0.003)
        self.assertTrue(waits)
        self.assertTrue(all(0 <= value <= 0.003 for value in waits))


if __name__ == "__main__":
    unittest.main()
