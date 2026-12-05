"""AWF-270 second-look regressions; source probes never execute their waits."""
import copy
import ast
import json
import unittest
from unittest.mock import patch

import test_real_wait_guard as guard


class SecondLookTests(unittest.TestCase):
    def test_tuple_default_class_and_unresolved_callable_aliases(self):
        probes = (
            ('import time\ns, = (time.sleep,)\ns(1)', 'time.sleep'),
            ('import threading as t\ne=t.Event()\ns, = (e.wait,)\ns(1)', 'threading.Event.wait'),
            ('import threading as t\nw=t.Thread()\ns, = (w.join,)\ns(1)', 'threading.Thread.join'),
            ('import time\ndef f(s=time.sleep):\n s(1)', 'time.sleep'),
            ('import time\ndef f(*, s=time.sleep):\n s(1)', 'time.sleep'),
            ('import time\nclass Box:' '\n clock=time\nBox.clock.sleep(1)', 'time.sleep'),
            ('import time\nclass Box:' '\n clock=time\nbox=Box()\nbox.clock.sleep(1)', 'time.sleep'),
            ('import time\nclass Box:' '\n clock=time\n def f(self):\n  self.clock.sleep(1)', 'time.sleep'),
            ('class Box:' '\n import time as clock\nBox.clock.sleep(1)', 'time.sleep'),
            ('import time\nclass Box:' '\n class Inner:' '\n  clock=time\nBox.Inner.clock.sleep(1)', 'time.sleep'),
            ('import time\ns = choose(time.sleep)\ns(1)', 'time.sleep'),
            ('import time\n[time.sleep][0](1)', 'time.sleep'),
            ('import time\ns={"pause":time.sleep}\ns.get("pause")(1)', 'time.sleep'),
            ('import time\nchoose(time.sleep)(1)', 'time.sleep'),
            ('import threading as t\ne=t.Event()\ns=choose(e.wait)\ns(1)', 'threading.Event.wait'),
            ('import threading as t\nw=t.Thread()\ns=choose(w.join)\ns(1)', 'threading.Thread.join'),
        )
        for source, form in probes:
            with self.subTest(source=source):
                self.assertIn(form, [row['form'] for row in guard.wait_calls(source)])

    def test_clock_only_polling(self):
        for source in (
            'import time\nwhile time.monotonic() < 2:\n pass',
            'import time\nwhile time.perf_counter() < 2:\n pass',
            'import time\nend=time.time()+2\nwhile not ready():\n if time.time()>end: break',
        ):
            with self.subTest(source=source):
                self.assertIn('polling-loop', [row['form'] for row in guard.wait_calls(source)])

    def test_statement_move_needs_review_but_unrelated_line_shift_does_not(self):
        source = 'import time\ndef work():\n time.sleep(1)\n marker()'
        moved = 'import time\ndef work():\n marker()\n time.sleep(1)'
        original = guard.wait_calls(source)[0]
        self.assertNotEqual(original['fingerprint'], guard.wait_calls(moved)[0]['fingerprint'])
        self.assertEqual(original['fingerprint'], guard.wait_calls('\n# unrelated\n' + source)[0]['fingerprint'])

    def test_literal_child_programs_are_inventory(self):
        for source in (
            'import subprocess\nsubprocess.run(["python", "-c", "import time; time.sleep(1)"])',
            'run_bounded([sys.executable, "-c", "import time; time.sleep(1)"])',
            'import subprocess as sp\ncode="import time; time.sleep(1)"\nsp.Popen([sys.executable,"-c",code])',
            'import subprocess\nsubprocess.run("python -c \'import time; time.sleep(1)\'", shell=True)',
            'from agentic.safeio import run_bounded\nr=run_bounded\nr([sys.executable,"-c","import time; time.sleep(1)"])',
        ):
            with self.subTest(source=source):
                self.assertIn('time.sleep', [row['form'] for row in guard.wait_calls(source)])

    def test_fake_reporting_deadlines_are_baseline(self):
        document = json.loads(guard.ALLOWLIST.read_text(encoding='utf-8'))
        path = '.agentic/tests/test_reporting_e4_regressions.py'
        def fake_deadline(row):
            return row['path'] == path and row['function'].startswith('HTTPSDeadlineTests.')
        self.assertFalse([row for row in document['DESIGNED'] if fake_deadline(row)])
        self.assertEqual(4, len([row for row in document['BASELINE'] if fake_deadline(row)]))

    def test_seal_and_json_must_shrink_together_and_cannot_regrow(self):
        document = json.loads(guard.ALLOWLIST.read_text(encoding='utf-8'))
        reduced = copy.deepcopy(document)
        removed = reduced['BASELINE'].pop()
        full_count = len(guard.reviewed_rows(document))
        with self.assertRaises(ValueError):
            guard.reviewed_rows(reduced)
        seal = guard.BASELINE_SEAL - {guard.review_identity('BASELINE', removed)}
        with patch.object(guard, 'BASELINE_SEAL', seal):
            self.assertEqual(full_count - 1,
                             len(guard.reviewed_rows(reduced)))

    def test_restoring_removed_identity_is_refused(self):
        document = json.loads(guard.ALLOWLIST.read_text(encoding='utf-8'))
        removed = document['BASELINE'][-1]
        seal = getattr(guard, 'BASELINE_SEAL', frozenset()) - {guard.review_identity('BASELINE', removed)}
        with patch.object(guard, 'BASELINE_SEAL', seal, create=True), self.assertRaises(ValueError):
            guard.reviewed_rows(document)

    def test_ci_roots_and_existing_child_wait_are_reviewed(self):
        self.assertTrue({'global/awf/tests', 'global/awf-portable/tests'} <= set(guard.TEST_ROOTS))
        runner = ast.parse((guard.ROOT / 'scripts/run_windows_unittests.py').read_text(encoding='utf-8'))
        suites = next(ast.literal_eval(node.value) for node in runner.body if isinstance(node, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == 'SUITES' for target in node.targets))
        self.assertEqual(suites, guard.TEST_ROOTS)
        document = json.loads(guard.ALLOWLIST.read_text(encoding='utf-8'))
        paths = {row['path'] for row in document['BASELINE']}
        self.assertTrue({'.agentic/tests/test_safeio_process.py',
                         'global/awf-portable/tests/test_prepare_release.py',
                         'global/awf-portable/tests/test_updates.py'} <= paths)


if __name__ == '__main__':
    unittest.main()
