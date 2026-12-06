"""AWF-229: manifest Git operations own their deadline and child cleanup."""
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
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
        with (patch.object(driver, '_inspect_interrupted_repository', return_value=None),
              patch.object(driver, 'run_bounded', create=True,
                           side_effect=ValidationError('SUBPROCESS_TIMEOUT: deadline')) as run,
              patch.object(driver.subprocess, 'run', side_effect=AssertionError('unowned Git launch')),
              redirect_stderr(error)):
            self.assertEqual(driver.main(['--sync-ref', 'base', '--push-branch', 'feature']), 1)
        self.assertEqual(run.call_count, 1)
        self.assertIn('SUBPROCESS_TIMEOUT', error.getvalue())

    def test_push_timeout_is_a_controlled_failure(self):
        error = io.StringIO()
        with (patch.object(driver, '_inspect_interrupted_repository', return_value=None),
              patch.object(driver, 'run_bounded', create=True, side_effect=[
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
                    self.assertEqual(run.call_args_list[0].kwargs['deadline'], 117)
                    self.assertEqual(run.call_args_list[1].kwargs['deadline'], 117)

    def test_absolute_deadline_counts_slow_launch_and_cleanup(self):
        clock = [100.0]
        cleanup = []

        class Process:
            stdin = None
            stdout = io.BytesIO()
            stderr = io.BytesIO()
            returncode = None

            def poll(self):
                return self.returncode

            def kill(self):
                self.returncode = -1

            def wait(self, timeout=None):
                if self.returncode is None:
                    clock[0] += 1
                    raise subprocess.TimeoutExpired(['git'], timeout)
                return self.returncode

        class Thread:
            def __init__(self, **kwargs):
                pass

            def start(self):
                pass

            def join(self, timeout=None):
                clock[0] += min(0.5, timeout or 0)

            def is_alive(self):
                return False

        process = Process()

        def launch(*args, **kwargs):
            clock[0] += 10
            return process

        def tick(*args):
            clock[0] += 1
            return False

        def terminate(owned, job, *, deadline=None):
            cleanup.append(deadline)
            clock[0] += 1
            owned.kill()

        with (patch.object(safeio.time, 'monotonic', side_effect=lambda: clock[0]),
              patch.object(safeio.subprocess, 'Popen', side_effect=launch),
              patch.object(safeio, '_WindowsJob', return_value=SimpleNamespace(
                  creationflags=0, attach_and_resume=lambda p: None, close=lambda: None)),
              patch.object(safeio.threading, 'Thread', Thread),
              patch.object(safeio.threading.Event, 'wait', side_effect=tick),
              patch.object(safeio, '_terminate_owned_tree', side_effect=terminate),
              self.assertRaisesRegex(ValidationError, 'SUBPROCESS_TIMEOUT')):
            safeio.run_bounded(['git'], timeout=20, deadline=120)
        self.assertEqual(cleanup, [120])
        self.assertLessEqual(clock[0], 120, 'launch, run, cleanup share twenty seconds')
        self.assertEqual(process.returncode, -1)
        self.assertTrue(process.stdout.closed)
        self.assertTrue(process.stderr.closed)

    def test_real_git_interruption_reports_incomplete_state_and_never_pushes(self):
        # A real Git merge blocks in a repository-owned driver after corrupting
        # a manifest. The real Git leader and driver are killed by the owned Job.
        with tempfile.TemporaryDirectory(prefix='awf229-git-') as temporary:
            root = Path(temporary)
            held = []
            ready = root / 'ready'
            hook = root / 'block.py'
            hook.write_text('import sys,time\nfrom pathlib import Path\n'
                            'Path("MANIFEST.json").write_bytes(b"{")\n'
                            'Path("ready").write_text("ready")\n'
                            'time.sleep(60)\n', encoding='utf-8')

            def git(*args):
                result = safeio.run_bounded(['git', *driver.MERGE_IDENTITY_CONFIG, *args],
                                            cwd=root, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.decode().strip()

            git('init', '-b', 'main')
            (root / '.gitattributes').write_text('MANIFEST.json merge=block\n')
            (root / 'MANIFEST.json').write_text('base\n')
            git('add', '.')
            git('commit', '-m', 'fixture base')
            base = git('rev-parse', 'HEAD')
            git('checkout', '-b', 'other')
            (root / 'MANIFEST.json').write_text('other\n')
            git('commit', '-am', 'fixture other')
            git('checkout', 'main')
            (root / 'MANIFEST.json').write_text('main\n')
            git('commit', '-am', 'fixture main')
            command = '"' + sys.executable.replace('\\', '/') + '" -B block.py'
            git('config', 'merge.block.driver', command)
            real_clock, real_popen = time.monotonic, subprocess.Popen
            jumped = [False]

            def clock():
                if ready.exists():
                    jumped[0] = True
                # Leave three seconds for read-only recovery inspection.
                return real_clock() + (15 if jumped[0] else 0)

            def capture(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                held.append(process)
                return process

            previous = Path.cwd()
            try:
                os.chdir(root)
                error = io.StringIO()
                with (patch.object(safeio.time, 'monotonic', side_effect=clock),
                      patch.object(safeio.subprocess, 'Popen', side_effect=capture),
                      redirect_stderr(error), redirect_stdout(io.StringIO())):
                    self.assertEqual(driver.sync_ref('other', 'feature'), 1)
                self.assertTrue(jumped[0], 'real Git must reach its merge driver')
                self.assertIn('SUBPROCESS_TIMEOUT', error.getvalue())
                self.assertIn('AWF manifest interrupted state:', error.getvalue())
                self.assertIn('index.lock', error.getvalue())
                self.assertIn('JSONDecodeError', error.getvalue())
                self.assertNotIn('push', [arg for process in held for arg in process.args])
                self.assertTrue(all(process.poll() is not None for process in held))
                self.assertTrue(all(process.stdout.closed and process.stderr.closed for process in held))
                self.assertEqual(git('rev-parse', 'HEAD~1'), base)
                self.assertEqual((root / 'MANIFEST.json').read_bytes(), b'{')
            finally:
                os.chdir(previous)

    def test_expired_absolute_deadline_refuses_launch(self):
        with (patch.object(safeio.time, 'monotonic', return_value=120),
              patch.object(safeio.subprocess, 'Popen') as launch,
              self.assertRaisesRegex(ValidationError, 'SUBPROCESS_TIMEOUT')):
            safeio.run_bounded(['git'], timeout=20, deadline=120)
        launch.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows Job completion race')
    def test_descendant_created_during_termination_is_waited(self):
        # Inject a new Job member at the old enumeration/termination window.
        # It is a held child of this test, attached to the runner's owned Job.
        descendants = []
        jobs = []
        real_job = safeio._WindowsJob
        real_terminate = safeio.kernel.TerminateJobObject
        real_popen = subprocess.Popen

        def job_factory():
            job = real_job()
            jobs.append(job)
            return job

        def terminate(handle, code):
            if not descendants:
                child = real_popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'],
                                   creationflags=jobs[0].creationflags,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, close_fds=True)
                descendants.append(child)
                jobs[0].attach_and_resume(child)
            return real_terminate(handle, code)

        waits = []
        real_wait = safeio.kernel.WaitForSingleObject

        def wait(handle, milliseconds):
            waits.append(handle)
            return real_wait(handle, milliseconds)

        try:
            with (patch.object(safeio, '_WindowsJob', side_effect=job_factory),
                  patch.object(safeio.kernel, 'TerminateJobObject', side_effect=terminate),
                  patch.object(safeio.kernel, 'WaitForSingleObject', side_effect=wait)):
                result = safeio.run_bounded([sys.executable, '-B', '-c', 'pass'])
            self.assertEqual(result.returncode, 0)
            self.assertEqual(len(descendants), 1)
            self.assertEqual(real_wait(descendants[0]._handle, 0), 0)
            self.assertGreaterEqual(len(waits), 2, 'late Job member must receive a handle wait')
        finally:
            for child in descendants:
                child.wait(timeout=2)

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
                return real_clock() + (15 if handle else 0)

            def inject(argv, **kwargs):
                self.assertEqual(argv[0], 'git')
                self.assertEqual(kwargs['timeout'], 20)
                return safeio.run_bounded(
                    [sys.executable, '-B', '-c', leader, str(ready)], **kwargs)

            try:
                error = io.StringIO()
                with (patch.object(driver, '_inspect_interrupted_repository', return_value=None),
                      patch.object(driver, 'run_bounded', create=True, side_effect=inject) as run,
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


    @unittest.skipUnless(os.name == 'nt', 'Windows Job notification completeness')
    def test_missing_job_birth_notification_refuses_cleanup(self):
        job = object.__new__(safeio._WindowsJob)
        job._handle, job._port = 123456, 123457
        job._attached, job._drained = True, False
        messages = [(6, 42), (4, 0)]

        def queued(port, message, key, identity, timeout):
            if messages:
                event, pid = messages.pop(0)
                message._obj.value = event
                key._obj.value = 1
                identity._obj.value = pid
                return True
            ctypes.set_last_error(258)
            return False

        def accounting(handle, kind, value, size, returned):
            self.assertEqual(kind, 1)
            value._obj.active_processes = 0
            value._obj.total_processes = 2
            return True

        with (patch.object(safeio.kernel, 'TerminateJobObject', return_value=True),
              patch.object(safeio.kernel, 'GetQueuedCompletionStatus', side_effect=queued),
              patch.object(safeio.kernel, 'QueryInformationJobObject', side_effect=accounting),
              patch.object(safeio.kernel, 'OpenProcess', return_value=123458),
              patch.object(safeio.kernel, 'IsProcessInJob', return_value=True),
              patch.object(safeio.kernel, 'WaitForSingleObject', return_value=0),
              patch.object(safeio.kernel, 'CloseHandle', return_value=True),
              self.assertRaisesRegex(ValidationError, 'SUBPROCESS_TREE_CLEANUP')):
            job.terminate(deadline=time.monotonic() + 2)
        self.assertFalse(job._drained)

    def test_invalid_manifest_reports_exact_inspection_phase(self):
        previous = Path.cwd()
        with tempfile.TemporaryDirectory(prefix='awf229-invalid-') as temporary:
            root = Path(temporary)
            (root / '.git').mkdir()
            (root / 'MANIFEST.json').write_text('null', encoding='utf-8')
            bootstrap = ("import sys,subprocess; "
                         f"sys.path.insert(0, {str(ROOT / 'scripts')!r}); "
                         "import manifest_merge_driver as d; "
                         "d.run_bounded=lambda *a,**k: subprocess.CompletedProcess([],0,b'',b''); "
                         "raise SystemExit(d.main(sys.argv[1:]))")
            try:
                os.chdir(root)
                with (patch.object(driver, 'run_bounded', side_effect=lambda argv, **kw:
                                   subprocess.CompletedProcess([], 0, b'', b'') if argv[0] == 'git'
                                   else safeio.run_bounded([sys.executable, '-B', '-c', bootstrap, *argv[3:]], **kw)),
                      redirect_stderr(io.StringIO())):
                    report = driver._inspect_interrupted_repository(time.monotonic() + 20)
                self.assertEqual(report['index_worktree'], 'CLEAN')
                self.assertEqual(report['manifest'], 'UNVERIFIED')
                self.assertEqual(report['inspection_error']['phase'], 'MANIFEST.json')
                self.assertEqual(report['inspection_error']['type'], 'TypeError')
            finally:
                os.chdir(previous)

    @unittest.skipUnless(os.name == 'nt', 'Windows Job descendant birth during termination')
    def test_grandchild_born_during_termination_receives_a_handle_wait(self):
        with tempfile.TemporaryDirectory(prefix='awf229-late-') as temporary:
            root = Path(temporary)
            trigger, ready = root / 'trigger', root / 'ready'
            grandchild = ('import os,sys,time\nfrom pathlib import Path\n'
                          'Path(sys.argv[1]).write_text(str(os.getpid())+"\\n")\n'
                          'time.sleep(60)\n')
            spawner = ('import subprocess,sys,time\nfrom pathlib import Path\n'
                       'while not Path(sys.argv[1]).exists(): time.sleep(.005)\n'
                       f'subprocess.Popen([sys.executable,"-B","-c",{grandchild!r},sys.argv[2]])\n'
                       'time.sleep(60)\n')
            leader = ('import subprocess,sys\n'
                      f'subprocess.Popen([sys.executable,"-B","-c",{spawner!r},sys.argv[1],sys.argv[2]])\n')
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.GetProcessId.argtypes = [ctypes.c_void_p]
            kernel.GetProcessId.restype = ctypes.c_uint32
            real_terminate = safeio.kernel.TerminateJobObject
            real_wait = safeio.kernel.WaitForSingleObject
            held, born, waited = [], [], []

            def terminate(handle, code):
                try:
                    trigger.write_text('go', encoding='utf-8')
                    limit = time.monotonic() + 2
                    while not born:
                        text = ready.read_text() if ready.exists() else ''
                        if text.endswith('\n'):
                            born.append(int(text))
                            observed = safeio.kernel.OpenProcess(0x00100000, False, born[0])
                            self.assertTrue(observed)
                            held.append(observed)
                            break
                        if time.monotonic() >= limit:
                            self.fail('grandchild did not start during termination')
                        time.sleep(.005)
                finally:
                    result = real_terminate(handle, code)
                return result

            def wait(handle, milliseconds):
                waited.append(kernel.GetProcessId(handle))
                return real_wait(handle, milliseconds)

            try:
                with (patch.object(safeio.kernel, 'TerminateJobObject', side_effect=terminate),
                      patch.object(safeio.kernel, 'WaitForSingleObject', side_effect=wait)):
                    result = safeio.run_bounded(
                        [sys.executable, '-B', '-c', leader, str(trigger), str(ready)])
                self.assertEqual(result.returncode, 0)
                self.assertEqual(len(born), 1)
                self.assertIn(born[0], waited, 'the late real descendant must receive a handle wait')
                self.assertEqual(real_wait(held[0], 0), 0)
            finally:
                for handle in held:
                    try:
                        self.assertEqual(real_wait(handle, 2000), 0)
                    finally:
                        safeio.kernel.CloseHandle(handle)



    def test_slow_manifest_read_is_inside_inspection_deadline(self):
        with tempfile.TemporaryDirectory(prefix='awf229-slow-') as temporary:
            root = Path(temporary)
            (root / '.git').mkdir()
            ready = root / 'reading'
            bootstrap = ("import sys,time,subprocess; from pathlib import Path; "
                         f"sys.path.insert(0, {str(ROOT / 'scripts')!r}); "
                         "import manifest_merge_driver as d; "
                         "d.run_bounded=lambda *a,**k: subprocess.CompletedProcess([],0,b'',b''); "
                         f"d.load_machine=lambda p: (Path({str(ready)!r}).write_text('reading'),time.sleep(10))[1]; "
                         "raise SystemExit(d.main(sys.argv[1:]))")
            real_run = safeio.run_bounded
            held = []
            real_popen = subprocess.Popen

            def capture(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                held.append(process)
                return process

            def run(argv, **kwargs):
                if argv[0] == 'git':
                    return subprocess.CompletedProcess([], 0, b'', b'')
                return real_run([sys.executable, '-B', '-c', bootstrap, *argv[3:]], **kwargs)

            def slow_read(path):
                ready.write_text('reading')
                time.sleep(10)
                raise ValueError('slow read completed')

            previous = Path.cwd()
            try:
                os.chdir(root)
                started = time.monotonic()
                with (patch.object(driver, 'run_bounded', side_effect=run),
                      patch.object(driver, 'load_machine', side_effect=slow_read),
                      patch.object(safeio.subprocess, 'Popen', side_effect=capture),
                      redirect_stderr(io.StringIO())):
                    report = driver._inspect_interrupted_repository(started + 3)
                self.assertLess(time.monotonic() - started, 3.5)
                self.assertTrue(ready.exists(), 'probe must reach the slow manifest read')
                self.assertEqual(report['manifest'], 'UNVERIFIED')
                self.assertEqual(report['incomplete'], 'UNVERIFIED')
                self.assertIn('inspection_error', report)
                self.assertTrue(all(p.poll() is not None for p in held))
            finally:
                os.chdir(previous)

    def test_tree_termination_failure_bounds_all_waits_and_kills_leader(self):
        for explicit in (False, True):
            with self.subTest(explicit_deadline=explicit):
                clock, waits, kills = [100.0], [], []
                class Process:
                    stdin = None
                    stdout = io.BytesIO()
                    stderr = io.BytesIO()
                    returncode = None
                    def poll(self):
                        return self.returncode
                    def kill(self):
                        kills.append(True)
                    def wait(self, timeout=None):
                        waits.append(timeout)
                        if timeout is None:
                            raise AssertionError('unbounded wait after tree termination failure')
                        clock[0] += timeout
                        raise subprocess.TimeoutExpired(['child'], timeout)
                class Thread:
                    def __init__(self, **kwargs):
                        pass
                    def start(self):
                        pass
                    def join(self, timeout=None):
                        self_test.assertIsNotNone(timeout)
                        clock[0] += timeout
                    def is_alive(self):
                        return False
                self_test = self
                def tick(*args):
                    clock[0] += 1
                    return False
                with (patch.object(safeio.time, 'monotonic', side_effect=lambda: clock[0]),
                      patch.object(safeio.subprocess, 'Popen', return_value=Process()),
                      patch.object(safeio, '_WindowsJob', return_value=SimpleNamespace(
                          creationflags=0, attach_and_resume=lambda p: None, close=lambda: None)),
                      patch.object(safeio.threading, 'Thread', Thread),
                      patch.object(safeio.threading.Event, 'wait', side_effect=tick),
                      patch.object(safeio, '_terminate_owned_tree', side_effect=ValidationError('injected cleanup failure')),
                      self.assertRaisesRegex(ValidationError, 'injected cleanup failure')):
                    safeio.run_bounded(['child'], timeout=20, **({'deadline': 120} if explicit else {}))
                self.assertTrue(kills, 'fallback must directly terminate the held leader')
                self.assertTrue(waits)
                self.assertNotIn(None, waits)
                self.assertLessEqual(clock[0], 120)



    def test_real_cleanup_failure_reaps_live_leader_within_deadline(self):
        for explicit in (False, True):
            with self.subTest(explicit_deadline=explicit):
                held = []
                real_popen = subprocess.Popen
                def capture(*args, **kwargs):
                    child = real_popen(*args, **kwargs)
                    held.append(child)
                    return child
                def fail_tree(child, job, **kwargs):
                    self.assertIsNone(child.poll(), 'fault must occur with a live leader')
                    raise ValidationError('injected tree cleanup failure')
                started = time.monotonic()
                with (patch.object(safeio.subprocess, 'Popen', side_effect=capture),
                      patch.object(safeio, '_terminate_owned_tree', side_effect=fail_tree),
                      self.assertRaisesRegex(ValidationError, 'injected tree cleanup failure')):
                    safeio.run_bounded(
                        [sys.executable, '-B', '-c',
                         'import sys,time; print("overflow",flush=True); time.sleep(60)'],
                        timeout=3, stdout_limit=0,
                        **({'deadline': started + 3} if explicit else {}))
                self.assertLess(time.monotonic() - started, 3.5)
                self.assertEqual(len(held), 1)
                self.assertIsNotNone(held[0].poll())
                self.assertTrue(held[0].stdout.closed)
                self.assertTrue(held[0].stderr.closed)



    def test_filesystem_inspection_worker_never_launches_a_child(self):
        with tempfile.TemporaryDirectory(prefix='awf229-inspect-') as temporary:
            root = Path(temporary)
            (root / '.git').mkdir()
            (root / 'MANIFEST.json').write_bytes(driver.render_machine({
                'format': 'awf-manifest-1', 'template_version': '1.9.6', 'files': {}}))
            (root / 'MANIFEST.md').write_bytes(driver.render_advisory('1.9.6', {}))
            previous = Path.cwd()
            try:
                os.chdir(root)
                with (patch.object(driver, 'run_bounded', side_effect=AssertionError('nested child escapes POSIX session')) as run,
                      redirect_stderr(io.StringIO())):
                    report = driver._collect_interrupted_repository(time.monotonic() + 20)
                run.assert_not_called()
                self.assertEqual(report['manifest'], 'PAIR_VALID')
                self.assertEqual(report['index_worktree'], 'UNVERIFIED')
            finally:
                os.chdir(previous)


if __name__ == '__main__':
    unittest.main()
