"""AWF-229: manifest Git operations own their deadline and child cleanup."""
from contextlib import redirect_stderr, redirect_stdout
import ctypes
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / '.agentic/lib'))
import manifest_merge_driver as driver
from agentic import ValidationError, safeio


class ManifestTimeoutTests(unittest.TestCase):
    def test_merge_and_sync_use_bounded_git_and_preserve_output(self):
        output, error = io.StringIO(), io.StringIO()
        with (patch.object(time, 'monotonic', return_value=100),
              patch.object(driver, 'run_bounded', create=True,
                           return_value=subprocess.CompletedProcess([], 0, b'out\n', b'err\n')) as run,
              patch.object(driver.subprocess, 'run', side_effect=AssertionError('unowned Git launch')),
              redirect_stdout(output), redirect_stderr(error)):
            self.assertEqual(driver.merge_ref('base'), 0)
            self.assertEqual(driver.sync_ref('base', 'feature'), 0)
        self.assertEqual(len(run.call_args_list), 3)
        for call in run.call_args_list:
            self.assertEqual(call.args[0][0], 'git')
            self.assertEqual(call.kwargs['timeout'], 20)
            self.assertIn('env', call.kwargs)
        self.assertIn('--no-commit', run.call_args_list[0].args[0])
        self.assertIn('--no-edit', run.call_args_list[1].args[0])
        self.assertEqual(run.call_args_list[2].args[0],
                         ['git', 'push', 'origin', '--', 'HEAD:refs/heads/feature'])
        self.assertEqual(output.getvalue(), 'out\n' * 3)
        self.assertEqual(error.getvalue(), 'err\n' * 3)

    def test_failed_merge_never_pushes(self):
        with (patch.object(driver, 'run_bounded', create=True,
                           return_value=subprocess.CompletedProcess([], 7, b'', b'')) as run,
              patch.object(driver.subprocess, 'run', side_effect=AssertionError('unowned Git launch'))):
            self.assertEqual(driver.sync_ref('base', 'feature'), 7)
        self.assertEqual(run.call_count, 1)

    def test_merge_timeout_is_a_controlled_failure_and_never_pushes(self):
        error = io.StringIO()
        with (patch.object(driver, 'run_bounded', create=True,
                           side_effect=ValidationError('SUBPROCESS_TIMEOUT: deadline')) as run,
              patch.object(driver.subprocess, 'run', side_effect=AssertionError('unowned Git launch')),
              redirect_stderr(error)):
            self.assertEqual(driver.main(['--sync-ref', 'base', '--push-branch', 'feature']), 1)
        self.assertEqual(run.call_count, 1)
        self.assertIn('SUBPROCESS_TIMEOUT', error.getvalue())

    def test_push_timeout_is_a_controlled_failure(self):
        error = io.StringIO()
        with (patch.object(driver, 'run_bounded', create=True, side_effect=[
                subprocess.CompletedProcess([], 0, b'', b''),
                ValidationError('SUBPROCESS_TIMEOUT: deadline')]) as run,
              patch.object(driver.subprocess, 'run', side_effect=AssertionError('unowned Git launch')),
              redirect_stderr(error)):
            self.assertEqual(driver.main(['--sync-ref', 'base', '--push-branch', 'feature']), 1)
        self.assertEqual(run.call_count, 2)
        self.assertIn('SUBPROCESS_TIMEOUT', error.getvalue())

    def test_sync_shares_deadline_and_refuses_push_after_budget_exhaustion(self):
        for elapsed, count, code in ((15, 2, 0), (21, 1, 1)):
            with (self.subTest(elapsed=elapsed),
                  patch.object(time, 'monotonic', side_effect=[100, 100 + elapsed]),
                  patch.object(driver, 'run_bounded', create=True,
                               return_value=subprocess.CompletedProcess([], 0, b'', b'')) as run,
                  patch.object(driver.subprocess, 'run', side_effect=AssertionError('unowned Git launch')),
                  redirect_stderr(io.StringIO())):
                self.assertEqual(driver.sync_ref('base', 'feature'), code)
                self.assertEqual(run.call_count, count)
                self.assertEqual(run.call_args_list[0].kwargs['timeout'], 20)
                if count == 2:
                    self.assertEqual(run.call_args_list[1].kwargs['timeout'], 5)

    @unittest.skipUnless(os.name == 'nt', 'Windows Job handle cleanup observation')
    def test_injected_git_timeout_reaps_leader_and_descendant(self):
        # Substitute a real process tree at the Git boundary. Advance the clock
        # only after its descendant is running; startup speed cannot fake a pass.
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.WaitForSingleObject.restype = ctypes.c_uint32
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.restype = ctypes.c_int
        with tempfile.TemporaryDirectory(prefix='awf229-child-') as temporary:
            ready = Path(temporary) / 'ready'
            descendant = ('import os,sys,time\nfrom pathlib import Path\n'
                          'Path(sys.argv[1]).write_text(str(os.getpid()))\n'
                          'while True: time.sleep(1)\n')
            leader = ('import subprocess,sys,time\n'
                      f'subprocess.Popen([sys.executable,"-B","-c",{descendant!r},sys.argv[1]])\n'
                      'while True: time.sleep(1)\n')
            held = []
            handle = []
            real_popen = subprocess.Popen
            real_clock = time.monotonic

            def capture(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                held.append(process)
                return process

            def clock():
                if not handle and ready.exists() and ready.read_text():
                    observed = kernel.OpenProcess(0x00100000, False, int(ready.read_text()))
                    if not observed:
                        raise ctypes.WinError(ctypes.get_last_error())
                    handle.append(observed)
                return real_clock() + (31 if handle else 0)

            def inject(argv, **kwargs):
                self.assertEqual(argv[0], 'git')
                self.assertEqual(kwargs['timeout'], 20)
                return safeio.run_bounded(
                    [sys.executable, '-B', '-c', leader, str(ready)], **kwargs)

            try:
                error = io.StringIO()
                with (patch.object(driver, 'run_bounded', create=True, side_effect=inject) as run,
                      patch.object(driver.subprocess, 'run', side_effect=AssertionError('unowned Git launch')),
                      patch.object(safeio.subprocess, 'Popen', side_effect=capture),
                      patch.object(safeio.time, 'monotonic', side_effect=clock), redirect_stderr(error)):
                    self.assertEqual(driver.main(['--sync-ref', 'base', '--push-branch', 'feature']), 1)
                self.assertEqual(run.call_count, 1, 'timeout must prevent push')
                self.assertIn('SUBPROCESS_TIMEOUT', error.getvalue())
                self.assertEqual(len(held), 1)
                self.assertIsNotNone(held[0].poll(), 'owned leader must be reaped')
                self.assertTrue(held[0].stdout.closed)
                self.assertTrue(held[0].stderr.closed)
                self.assertEqual(len(handle), 1, 'descendant must have started')
                self.assertEqual(kernel.WaitForSingleObject(handle[0], 0), 0,
                                 'descendant handle must be signaled before return')
            finally:
                for value in handle:
                    kernel.CloseHandle(value)


if __name__ == '__main__':
    unittest.main()
