"""Replayed completions poison totals without inflating diagnostic usage."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

import source_only  # noqa: F401
from agentic.budgeting import codex_jsonl_usage
from agentic.providers.codex_token_limiter import _CodexEvents
from agentic.providers.github_review_host import HostDriver


class ReplayUsageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.gettempdir()) / ('awf315-replay-' + uuid.uuid4().hex)
        self.root.mkdir()
        adapter = Path(__file__).resolve().parents[1] / 'adapters/reference_controller_adapter.py'
        self.watcher = runpy.run_path(str(adapter))['_SubprocessRunner']._WATCHER

    def watcher_usage(self, raw, enforced):
        directory = self.root / uuid.uuid4().hex
        directory.mkdir()
        spec = dict(argv=[sys.executable, '-B', '-c',
            'import sys; sys.stdout.buffer.write(' + repr(raw) + ')'],
            cwd=str(directory), env=dict(os.environ), stdin='', timeout=10,
            max_output_bytes=1024*1024, max_stderr_bytes=1024*1024,
            config_source='synthetic', launch_nonce='synthetic',
            handoff_path=str(directory / 'handoff.json'),
            startup_proof_path=str(directory / 'startup.json'),
            terminal_proof_path=str(directory / 'terminal.json'),
            budget_accounting=True, budget_enforcement=enforced)
        path = directory / 'spec.json'
        path.write_text(json.dumps(spec))
        result = subprocess.run([sys.executable, '-B', '-c', self.watcher, str(path)],
            capture_output=True, timeout=20)
        self.assertEqual(0, result.returncode, (result.stdout, result.stderr))
        proof = json.loads(Path(spec['terminal_proof_path']).read_text())
        return {key: proof[key] for key in ('actual_tokens', 'lower_bound_tokens')}

    def test_replay_agrees_across_shared_host_limiter_and_watcher(self):
        thread = dict(type='thread.started', thread_id='synthetic-thread')
        started = dict(type='turn.started')
        first = dict(type='turn.completed', usage=dict(input_tokens=70, output_tokens=30))
        second = dict(type='turn.completed', usage=dict(input_tokens=11, output_tokens=9))
        reordered = dict(usage=dict(output_tokens=30, input_tokens=70), type='turn.completed')
        malformed = dict(type='turn.completed', usage=dict(input_tokens=True, output_tokens=30))
        distinct = dict(first, id='distinct-completion')
        cases = (
            ('adjacent', [thread, started, first, first], 100),
            ('repeated', [thread, started, first, first, first], 100),
            ('new-turn', [thread, started, first, started, first], 100),
            ('reordered-keys', [thread, started, first, reordered], 100),
            ('after-other-completion', [thread, started, first, started, second, first], 120),
            ('after-error', [thread, started, first, dict(type='error'), first], 100),
            ('after-unknown', [thread, started, first, dict(type='unrecognized'), first], 100),
            ('first-after-unknown', [thread, dict(type='unrecognized'), started, first, first], 100),
            ('after-malformed', [thread, started, malformed, first, first], 100),
            ('malformed-replay', [thread, started, malformed, malformed], 0),
            ('legacy-no-start', [first, first], 100),
            ('distinct-identity', [thread, started, first, started, distinct, first], 200),
        )
        for name, events, lower in cases:
            for newline in (b'\n', b''):
                raw = b'\n'.join(json.dumps(event).encode() for event in events) + newline
                expected = dict(actual_tokens=None, lower_bound_tokens=lower)
                with self.subTest(case=name, newline=bool(newline), parser='shared'):
                    self.assertEqual(expected, codex_jsonl_usage(raw))
                with self.subTest(case=name, newline=bool(newline), parser='review-host'):
                    driver = HostDriver.__new__(HostDriver)
                    self.assertEqual(expected, driver._observe_usage_tail(self.root / name, raw))
                with self.subTest(case=name, newline=bool(newline), parser='limiter'):
                    limiter = mock.Mock()
                    limiter.journal.read.return_value = dict(plan=dict(reservation_tokens=1000))
                    decoder = _CodexEvents(limiter, 'synthetic-attempt')
                    # Split inside the final event to cover streaming reassembly.
                    decoder.feed('stdout', raw[:-7])
                    decoder.feed('stdout', raw[-7:])
                    self.assertFalse(decoder.end())
                    observed = limiter.observe.call_args.args[1]
                    self.assertTrue(observed['unknown'])
                    self.assertEqual(lower, observed['counter_tokens'])
                for enforced in (False, True):
                    with self.subTest(case=name, newline=bool(newline), parser='watcher', enforced=enforced):
                        self.assertEqual(expected, self.watcher_usage(raw, enforced))


if __name__ == '__main__':
    unittest.main()
