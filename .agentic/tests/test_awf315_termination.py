"""EOF counters require observed termination, independently of command success."""
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

import source_only  # noqa: F401
from agentic import ValidationError
from agentic.canonical import sha256
from agentic.providers.codex_token_limiter import _CodexEvents
from agentic.providers.github_review_host import HostDriver
import test_awf315_limiter as fixtures
import test_awf315_usage_tail as tails


RAW = b'\n'.join(json.dumps(event).encode() for event in fixtures.EVENTS)


class WatcherTerminationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.gettempdir()) / ('awf315-termination-' + uuid.uuid4().hex)
        self.root.mkdir()
        adapter = Path(__file__).resolve().parents[1] / 'adapters/reference_controller_adapter.py'
        self.watcher = runpy.run_path(str(adapter))['_SubprocessRunner']._WATCHER

    def replay(self, *, fault=None, error=BrokenPipeError, enforced=False,
               returncode=0, newline=False, drained=True):
        directory = self.root / uuid.uuid4().hex
        directory.mkdir()
        spec = dict(argv=['synthetic'], cwd=str(directory), env={}, stdin='buffered prompt',
            timeout=1, max_output_bytes=1024*1024, max_stderr_bytes=1024*1024,
            config_source='synthetic', launch_nonce='synthetic',
            handoff_path=str(directory / 'handoff.json'),
            startup_proof_path=str(directory / 'startup.json'),
            terminal_proof_path=str(directory / 'terminal.json'),
            budget_accounting=True, budget_enforcement=enforced)
        path = directory / 'spec.json'
        path.write_text(json.dumps(spec))

        class Sink(io.RawIOBase):
            def writable(self):
                return True

            def write(self, data):
                raise error('synthetic buffered flush failure')

        buffered = io.BufferedWriter(Sink())
        stdin = buffered if fault == 'close' else mock.Mock()
        if fault == 'flush':
            def write(data):
                buffered.write(data)
                buffered.flush()
            stdin.write.side_effect = write
            stdin.close.side_effect = buffered.close
        stdout = io.BytesIO(RAW + (b'\n' if newline else b''))
        if not drained:
            stdout = mock.Mock(readline=mock.Mock(
                side_effect=[*RAW.splitlines(keepends=True), OSError('synthetic read')]))
        child = SimpleNamespace(stdin=stdin, stdout=stdout, stderr=io.BufferedReader(io.BytesIO()),
            returncode=returncode, wait=mock.Mock(), kill=mock.Mock())
        if fault == 'wait':
            child.wait.side_effect = error('synthetic wait failure')
        elif fault == 'timeout':
            child.wait.side_effect = [subprocess.TimeoutExpired('synthetic', 1), None]

        class InlineThread:
            def __init__(self, *, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

            def join(self):
                pass

        try:
            with mock.patch.object(sys, 'argv', ['watcher', str(path)]), \
                 mock.patch('subprocess.Popen', return_value=child), \
                 mock.patch('threading.Thread', InlineThread):
                exec(compile(self.watcher, '<synthetic-watcher>', 'exec'), {})
        finally:
            try:
                buffered.close()
            except OSError:
                pass
        return json.loads(Path(spec['terminal_proof_path']).read_text()), child

    def test_stdin_close_or_flush_failure_before_wait_is_unknown(self):
        for fault in ('close', 'flush'):
            for error in (BrokenPipeError, OSError):
                for enforced in (False, True):
                    for newline in (False, True):
                        with self.subTest(fault=fault, error=error, enforced=enforced, newline=newline):
                            proof, child = self.replay(fault=fault, error=error,
                                enforced=enforced, newline=newline, returncode=None)
                            child.wait.assert_not_called()
                            self.assertTrue(proof['terminal'])
                            self.assertEqual('FAILED', proof['status'])
                            self.assertIsNone(proof['returncode'])
                            self.assertEqual(100, proof['lower_bound_tokens'])
                            self.assertIsNone(proof['actual_tokens'])

    def test_wait_failure_or_missing_returncode_is_unknown(self):
        for fault, error, code in (('wait', BrokenPipeError, 0), ('wait', OSError, 0),
                                   (None, OSError, None)):
            for enforced in (False, True):
                for newline in (False, True):
                    with self.subTest(fault=fault, error=error, code=code,
                                      enforced=enforced, newline=newline):
                        proof, child = self.replay(fault=fault, error=error,
                            returncode=code, enforced=enforced, newline=newline)
                        child.wait.assert_called_once()
                        self.assertEqual(100, proof['lower_bound_tokens'])
                        self.assertIsNone(proof['actual_tokens'])

    def test_observed_failure_and_idle_timeout_keep_known_usage(self):
        for fault, code in ((None, 3), ('timeout', -9)):
            for enforced in (False, True):
                with self.subTest(fault=fault, enforced=enforced):
                    proof, child = self.replay(fault=fault, returncode=code, enforced=enforced)
                    self.assertEqual(code, proof['returncode'])
                    self.assertEqual(100, proof['actual_tokens'])
                    self.assertEqual(100, proof['lower_bound_tokens'])
                    self.assertEqual(2 if fault else 1, child.wait.call_count)

    def test_observed_exit_without_stdout_eof_is_unknown(self):
        proof, child = self.replay(drained=False)
        child.wait.assert_called_once()
        self.assertEqual(0, proof['returncode'])
        self.assertEqual(100, proof['lower_bound_tokens'])
        self.assertIsNone(proof['actual_tokens'])


class StandaloneTerminationTests(unittest.TestCase):
    setUp = fixtures.LimiterTests.setUp
    qualification = fixtures.LimiterTests.qualification
    prepare = fixtures.LimiterTests.prepare
    set_new_identity = fixtures.LimiterTests.set_new_identity

    def test_runner_requires_a_returncode_even_after_stdout_eof(self):
        for newline in (False, True):
            with self.subTest(newline=newline):
                self.set_new_identity()
                self.receipt_enabled = True
                plan = self.prepare()
                def replay(*args, **kwargs):
                    kwargs['stream_sink']('stdout', RAW + (b'\n' if newline else b''))
                    return SimpleNamespace(returncode=None)
                with mock.patch('agentic.providers.codex_token_limiter.run_bounded', side_effect=replay):
                    outcome = self.limiter.run(plan['attempt_id'], prompt='synthetic', cwd=self.root)
                self.assertEqual(100, outcome['lower_bound_tokens'])
                self.assertIsNone(outcome['actual_tokens'])
                self.assertEqual(1000, outcome['retained_reservation_tokens'])

    def test_shared_decoder_requires_complete_transport_at_end(self):
        for newline in (False, True):
            with self.subTest(newline=newline):
                limiter = mock.Mock()
                limiter.journal.read.return_value = dict(plan=dict(reservation_tokens=1000))
                decoder = _CodexEvents(limiter, 'synthetic')
                decoder.feed('stdout', RAW + (b'\n' if newline else b''))
                decoder.end(stream_complete=False)
                observation = limiter.observe.call_args.args[1]
                self.assertTrue(observation['unknown'])
                self.assertEqual(100, observation['counter_tokens'])


class ReviewHostTerminationTests(unittest.TestCase):
    setUp = tails.HostUsageTailTests.setUp
    review = tails.HostUsageTailTests.review

    def test_missing_returncode_retains_unknown_usage_across_restart(self):
        driver = self.review()
        config = self.root / 'host-policy.json'
        config.write_text('Fixture host policy')
        executable = Path(sys.executable)
        driver.c.update(executables={'codex': dict(path=str(executable),
            sha256=sha256(executable.read_bytes()))}, _config_path=str(config),
            config_hash=sha256(config.read_bytes()), command_timeout_seconds=10)
        log = self.root / 'codex.jsonl'
        result = SimpleNamespace(stdout=RAW, stderr=b'', returncode=None)
        with mock.patch('agentic.providers.github_review_host.review_qualification.validate_config_qualification'), \
             mock.patch('agentic.providers.github_review_host.enforce_pinned_awf_skill'), \
             mock.patch('agentic.providers.github_review_host.run_bounded', return_value=result):
            with self.assertRaises((ValidationError, TypeError)):
                HostDriver.run(driver, 'codex', ['exec'], log=log)
        marker = log.with_name(log.name + '.usage-incomplete.json')
        self.assertTrue(marker.exists(), 'Missing termination must remain UNKNOWN after restart')
        self.assertEqual(dict(actual_tokens=None, lower_bound_tokens=100),
                         json.loads(marker.read_text()))


if __name__ == '__main__':
    unittest.main()
