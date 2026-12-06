"""Cancellation and admission tests for AWF-271's owned child process pool."""
from pathlib import Path
import os
import sys
import tempfile
import threading
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from release_shard_pool import shard_results
from release_self_test import run_child
from agentic.child_process import child_env

LEADER = r'''
import os, subprocess, sys, time
from pathlib import Path
home, number = Path(sys.argv[1]), int(sys.argv[2])
pulse = home / ('pulse-' + str(number))
code = 'import sys,time; from pathlib import Path; p=Path(sys.argv[1]);\nwhile True: p.write_text(str(time.monotonic())); time.sleep(0.01)'
child = subprocess.Popen([sys.executable, '-B', '-c', code, str(pulse)], env=dict(os.environ),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
while not all((home / ('pulse-'+str(n))).exists() for n in (0, 1)):
    time.sleep(0.01)
if number == 0:
    print('intentional failure', flush=True)
    sys.exit(7)
time.sleep(30)
'''


class PoolOwnershipTests(unittest.TestCase):
    def work(self):
        path = Path(tempfile.gettempdir()) / ('awf271-owned-' + uuid.uuid4().hex[:8])
        path.mkdir()
        return path

    def test_failure_terminates_both_leaders_and_their_descendants_and_drains_queue(self):
        home = self.work()
        started = []
        def execute(index, cancelled):
            started.append(index)
            done = run_child([sys.executable, '-B', '-c', LEADER, str(home), str(index)],
                             cwd=home, env=child_env(), timeout=10, log_path=home/f'child-{index}.log',
                             cancel_event=cancelled)
            if done.returncode:
                raise RuntimeError('intentional failure')
            return index
        with self.assertRaisesRegex(RuntimeError, 'intentional failure'):
            with shard_results(6, 2, execute) as results:
                list(results)
        self.assertEqual([0, 1], sorted(started))
        pulses = [home / f'pulse-{index}' for index in (0, 1)]
        before = [p.read_bytes() for p in pulses]
        time.sleep(0.15)
        self.assertEqual(before, [p.read_bytes() for p in pulses], 'a descendant survived cancellation')
        self.assertIn(b'intentional failure', (home/'child-0.log').read_bytes())

    def test_bound_and_order_are_independent_of_completion_order(self):
        for jobs in (1, 2, 3):
            active, maximum = 0, 0
            lock = threading.Lock()
            barrier = threading.Barrier(jobs)
            def execute(index, cancelled):
                nonlocal active, maximum
                with lock:
                    active += 1
                    maximum = max(maximum, active)
                barrier.wait(timeout=10)
                with lock:
                    active -= 1
                return index
            with shard_results(6, jobs, execute) as results:
                self.assertEqual(list(range(6)), list(results))
            self.assertEqual(jobs, maximum)
            self.assertEqual(0, active)

    def test_consumer_failure_cancels_owned_children_before_returning(self):
        home = self.work()
        ready = threading.Event()
        def execute(index, cancelled):
            if index == 0:
                ready.wait(timeout=10)
                return index
            ready.set()
            return run_child([sys.executable, '-B', '-c', 'import time; time.sleep(30)'],
                             cwd=home, env=child_env(), timeout=10,
                             log_path=home/'waiting.log', cancel_event=cancelled)
        with self.assertRaisesRegex(ValueError, 'consumer'):
            with shard_results(2, 2, execute) as results:
                self.assertEqual(0, next(results))
                raise ValueError('consumer')


if __name__ == '__main__':
    unittest.main()
