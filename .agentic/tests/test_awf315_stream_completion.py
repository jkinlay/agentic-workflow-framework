"""Real owned children: process exit alone cannot authenticate stdout usage."""
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

import source_only  # noqa: F401
from agentic import ValidationError, safeio
from agentic.canonical import sha256
from agentic.providers.github_review_host import HostDriver
import test_awf315_limiter as fixtures
import test_awf315_usage_tail as tails


RAW = b'\n'.join(json.dumps(event).encode() for event in fixtures.EVENTS)
CASES = (('read-later-turn', b'\n{"type":"turn.started"}\n', True, None),
         ('read-idle', b'', True, None),
         ('decode', b'\n\xff\n', False, None),
         ('eof-exit-zero', b'', False, 100))


class Scratch:
    def __init__(self, prefix):
        self.name = str(Path(tempfile.gettempdir()) / (prefix + uuid.uuid4().hex))
        Path(self.name).mkdir()

    def cleanup(self):
        pass  # Preserve evidence; inherited permissions, no mkdtemp.


@contextmanager
def owned_stdout(test, *, fail):
    original = subprocess.Popen
    children, readers, errors = [], [], []

    class Reader:
        def __init__(self, stream):
            self.stream, self.remaining = stream, len(RAW)
            self.failed, self.eof = False, False

        def read1(self, size):
            if fail and not self.remaining:
                self.failed = True
                raise OSError('synthetic stdout read failure before EOF')
            chunk = self.stream.read1(min(size, self.remaining) if fail else size)
            self.remaining -= len(chunk)
            self.eof |= chunk == b''
            return chunk

        def close(self):
            self.stream.close()

    def launch(*args, **kwargs):
        child = original(*args, **kwargs)
        child.stdout = Reader(child.stdout)
        children.append(child)
        readers.append(child.stdout)
        return child

    with mock.patch.object(safeio.subprocess, 'Popen', side_effect=launch), \
         mock.patch('threading.excepthook', side_effect=lambda args: errors.append(args.exc_value)):
        try:
            yield readers
        finally:
            for child in children:
                # Only handles returned from this fixture's own launches.
                test.assertIsNotNone(child.poll())
                child.wait(timeout=10)
                test.assertEqual(0, child.returncode)
            test.assertTrue(readers)
            test.assertEqual(fail, readers[0].failed)
            test.assertEqual(not fail, readers[0].eof)
            test.assertEqual(int(fail), len(errors))


class LimiterStreamCompletionTests(unittest.TestCase):
    qualification = fixtures.LimiterTests.qualification
    prepare = fixtures.LimiterTests.prepare

    def setUp(self):
        with mock.patch.object(fixtures.tempfile, 'TemporaryDirectory', Scratch):
            fixtures.LimiterTests.setUp(self)

    def test_real_runner_requires_normal_eof_without_read_or_decode_errors(self):
        for name, tail, fail, expected in CASES:
            with self.subTest(case=name):
                self.setUp()
                self.receipt_enabled = True
                self.script.write_text('import sys\nsys.stdin.buffer.read()\n'
                    'sys.stdout.buffer.write(' + repr(RAW + tail) + ')\n'
                    'sys.stdout.buffer.flush()\n', encoding='utf-8')
                plan = self.prepare()
                with owned_stdout(self, fail=fail):
                    outcome = self.limiter.run(plan['attempt_id'], prompt='synthetic', cwd=self.root)
                self.assertEqual(100, outcome['lower_bound_tokens'])
                self.assertEqual(expected, outcome['actual_tokens'])
                self.assertEqual(1000 if expected is None else 0,
                                 outcome['retained_reservation_tokens'])


class ReviewHostStreamCompletionTests(unittest.TestCase):
    setUp = tails.HostUsageTailTests.setUp
    review = tails.HostUsageTailTests.review
    summary = tails.HostUsageTailTests.summary

    def test_real_host_runner_keeps_faulted_prefix_unknown_and_reserved(self):
        for enforced in (False, True):
            for name, tail, fail, expected in CASES:
                with self.subTest(case=name, enforced=enforced):
                    self.setUp()
                    self.value['budgeting'].update(enforcement_enabled=enforced,
                        enforcement_mode='pre_run', max_tokens_per_ticket=4_000_000,
                        max_tokens_per_project=4_000_000)
                    driver = self.review()
                    config = self.root / 'host-policy.json'
                    config.write_text('Fixture host policy')
                    executable = Path(sys.executable)
                    driver.c.update(executables={'codex': dict(path=str(executable),
                        sha256=sha256(executable.read_bytes()))}, _config_path=str(config),
                        config_hash=sha256(config.read_bytes()), command_timeout_seconds=10)
                    program = ('import sys\nsys.stdin.buffer.read()\n'
                        'sys.stdout.buffer.write(' + repr(RAW + tail) + ')\n'
                        'sys.stdout.buffer.flush()\n')
                    driver.run = lambda name, args, **kw: HostDriver.run(driver, name,
                        ['-B', '-c', program], **kw)
                    run = str(uuid.uuid4())
                    with mock.patch.object(driver, '_validated_agent_result',
                             side_effect=ValidationError('Synthetic child supplies no review result')), \
                         mock.patch('agentic.providers.github_review_host.review_qualification.validate_config_qualification'), \
                         mock.patch('agentic.providers.github_review_host.enforce_pinned_awf_skill'), \
                         owned_stdout(self, fail=fail):
                        # The synthetic child supplies telemetry, not a review result.
                        with self.assertRaises(ValidationError):
                            driver.agent('critic', self.candidate, [], run, ['fixture.txt'])
                    with driver.budgeting._ledger()._transaction() as db:
                        row = dict(db.execute('SELECT * FROM model_runs WHERE run_id=?', (run,)).fetchone())
                    self.assertEqual(expected, row['actual_tokens'])
                    summary = self.summary(driver)
                    self.assertEqual(int(expected is None), summary['unknown_runs'])
                    if enforced:
                        self.assertEqual(1_100_000 if expected is None else 0,
                                         summary['unresolved_reserved_tokens'])
                    log = driver.state / 'runs' / run / 'codex.jsonl'
                    if fail:
                        marker = log.with_name(log.name + '.usage-incomplete.json')
                        self.assertEqual(dict(actual_tokens=None, lower_bound_tokens=100),
                                         json.loads(marker.read_text()))
                    restarted = self.review()
                    admission = json.loads(log.with_name('budget-admission.json').read_text())
                    observed = restarted.observe_budget_outcome(admission,
                        dict(session_id=None, success=False))
                    self.assertEqual(expected, observed['actual_tokens'])


if __name__ == '__main__':
    unittest.main()
