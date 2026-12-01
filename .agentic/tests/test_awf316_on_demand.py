"""Installed on-demand entry: dormant, read-only and legacy-byte preserving."""
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import source_only
from awf316_fixtures import bundle, databases, prediction, attribution, estimate, run


ROOT = Path(__file__).resolve().parents[2]
ENTRY = ROOT / '.agentic/scripts/workflow.py'


class OnDemandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='awf316-demand-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / 'project'
        self.project.mkdir()

    def invoke(self, *args):
        return subprocess.run([sys.executable, '-B', '-I', str(ENTRY), '--root',
                               str(self.project), 'token-report', *map(str, args)],
                              capture_output=True, timeout=60,
                              env=dict(os.environ, AWF_STATE_HOME=str(self.root / 'state')))

    def inputs(self, rows=None):
        ledger, enrollments = databases(self.root, rows=rows)
        args = ['--accounting', 'on', '--ledger', ledger, '--enrollments', enrollments]
        for key, value in (('records', bundle()), ('forecasts', [prediction()]),
                           ('attributions', [attribution()]), ('estimates', [estimate()])):
            path = self.root / (key + '.json')
            path.write_text(json.dumps(value), encoding='utf-8')
            args.extend(['--' + key, path])
        return args

    def test_argument_errors_never_echo_values_in_either_entry(self):
        markers = (str(self.root / 'synthetic-private-input'),
                   'gh' + 'p_' + 'X' * 36, 'synthetic-long-' + 'x' * 8000)
        cases = []
        for marker in markers:
            cases.extend(([option, marker] for option in
                          ('--group-by', '--format', '--accounting', '--unknown')))
            cases.append(['--unknown-' + marker])
        cases.extend([[option] for option in ('--group-by', '--format', '--accounting',
            '--ledger', '--enrollments', '--records', '--forecasts', '--attributions',
            '--estimates', '--worker-root', '--as-of', '--project-root')])
        cases.extend((['--a', markers[0]], [markers[0]]))
        before = self.snapshot()
        for args in cases:
            for route in ('workflow', 'standalone'):
                with self.subTest(option=args[0][:40], route=route):
                    if route == 'workflow':
                        result = self.invoke(*args)
                    else:
                        result = subprocess.run([sys.executable, '-B', '-I',
                            str(ENTRY.with_name('token_report.py')), '--project-root',
                            str(self.project), *args], capture_output=True, timeout=60)
                    self.assertEqual(2, result.returncode)
                    self.assertEqual(b'', result.stdout)
                    self.assertLess(len(result.stderr), 1000)
                    for marker in markers:
                        self.assertNotIn(marker.encode(), result.stderr)
                    self.assertNotIn(str(self.root).encode(), result.stderr)
        self.assertEqual(before, self.snapshot())

    def test_standalone_missing_required_root_has_value_free_error(self):
        result = subprocess.run([sys.executable, '-B', '-I',
            str(ENTRY.with_name('token_report.py'))], capture_output=True, timeout=60)
        self.assertEqual(2, result.returncode)
        self.assertEqual(b'', result.stdout)
        self.assertIn(b'--project-root', result.stderr)
        self.assertNotIn(str(ROOT).encode(), result.stderr)

    def snapshot(self):
        return {p.relative_to(self.root).as_posix(): None if p.is_dir() else p.read_bytes()
                for p in self.root.rglob('*')}

    def test_installed_route_defaults_off_without_creating_state(self):
        before = self.snapshot()
        result = self.invoke()
        self.assertEqual((0, b''), (result.returncode, result.stderr))
        self.assertIn(b'ACCOUNTING_OFF', result.stdout)
        self.assertEqual(before, self.snapshot())

    def test_missing_sources_are_plain_unknown_success_in_both_formats(self):
        before = self.snapshot()
        for supplied in ([], ['--ledger', self.root / 'absent/ledger.sqlite3']):
            for fmt in ('text', 'json'):
                result = self.invoke('--accounting', 'on', '--format', fmt, *supplied)
                self.assertEqual((0, b''), (result.returncode, result.stderr))
                self.assertIn(b'USAGE_SOURCES_UNAVAILABLE', result.stdout)
                self.assertIn(b'Unknown', result.stdout)
                if fmt == 'json':
                    self.assertIsNone(json.loads(result.stdout)['actual_tokens'])
                self.assertFalse((self.root / 'absent').exists())
                self.assertEqual(before, self.snapshot())

    @source_only.skip_unless_source_repo()
    def test_manifest_install_contains_the_dormant_report_command(self):
        from agentic.installer import install
        digest = hashlib.sha256((ROOT / 'MANIFEST.json').read_bytes()).hexdigest()
        install(ROOT, self.project, digest)
        installed = self.project / '.agentic/scripts/workflow.py'
        self.assertEqual(ENTRY.read_bytes(), installed.read_bytes())
        before = self.snapshot()
        result = subprocess.run([sys.executable, '-B', '-I', str(installed),
                                 '--root', str(self.project), 'token-report'],
                                capture_output=True, timeout=60,
                                env=dict(os.environ, AWF_STATE_HOME=str(self.root / 'state')))
        self.assertEqual((0, b''), (result.returncode, result.stderr))
        self.assertIn(b'ACCOUNTING_OFF', result.stdout)
        self.assertEqual(before, self.snapshot())

    def test_all_five_selectors_preserve_existing_report_bytes_and_sources(self):
        args = self.inputs()
        before = self.snapshot()
        for level in ('ticket', 'epic', 'sprint', 'individual', 'project', 'all'):
            for fmt in ('text', 'json'):
                result = self.invoke(*args, '--group-by', level, '--format', fmt)
                standalone = subprocess.run([sys.executable, '-B', '-I',
                    str(ENTRY.with_name('token_report.py')), '--project-root', str(self.project),
                    *map(str, args), '--group-by', level, '--format', fmt],
                    capture_output=True, timeout=60)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual((standalone.returncode, standalone.stdout, standalone.stderr),
                                 (result.returncode, result.stdout, result.stderr))
                self.assertIn(b'100', result.stdout)
        self.assertEqual(before, self.snapshot())

    def test_unknown_usage_is_not_zero_through_workflow(self):
        args = self.inputs(rows=[dict(run(), actual_tokens=None)])
        result = self.invoke(*args, '--format', 'json', '--group-by', 'ticket')
        self.assertEqual(0, result.returncode, result.stderr)
        usage = json.loads(result.stdout)['tickets'][0]['usage']
        self.assertIsNone(usage['actual_tokens'])
        self.assertEqual(1, usage['unknown_run_count'])

    def test_present_but_unsafe_sources_still_refuse(self):
        args = self.inputs()
        Path(str(self.root / 'ledger.sqlite3') + '-wal').write_bytes(b'synthetic')
        before = self.snapshot()
        result = self.invoke(*args)
        self.assertEqual(2, result.returncode)
        self.assertIn(b'USAGE_REPORT_REFUSED', result.stderr)
        self.assertEqual(before, self.snapshot())

    def test_off_never_opens_supplied_sources_or_creates_directories(self):
        spec = importlib.util.spec_from_file_location('awf316_token_entry', ENTRY.with_name('token_report.py'))
        entry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entry)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()), \
                patch('pathlib.Path.open', side_effect=AssertionError('OFF read')), \
                patch('pathlib.Path.mkdir', side_effect=AssertionError('mkdir')), \
                patch('sqlite3.connect', side_effect=AssertionError('database')):
            self.assertEqual(0, entry.main(['--ledger', str(self.root / 'missing')],
                                           default_root=self.project))
        self.assertIn('ACCOUNTING_OFF', out.getvalue())

    @source_only.skip_unless_source_repo()
    def test_standalone_retains_head_help_off_and_refusal_bytes(self):
        if source_only.committed_git_tuple(ROOT) is None:
            self.skipTest(source_only.COMMITTED_GIT_REASON)
        standalone = ENTRY.with_name('token_report.py')
        previous = subprocess.run(['git', '-C', str(ROOT), 'show',
                                   'HEAD:.agentic/scripts/token_report.py'],
                                  check=True, capture_output=True, timeout=30).stdout
        old = self.root / 'standalone-head.py'
        old.write_bytes(previous)
        boot = ('import sys; p=sys.argv.pop(1); sys.argv.pop(0); '
                'exec(compile(open(p,"rb").read(),sys.argv[0],"exec"),'
                '{"__name__":"__main__","__file__":sys.argv[0]})')
        for args in (['--help'], ['--project-root', str(self.project)],
                     ['--project-root', str(self.project), '--accounting', 'on']):
            with self.subTest(args=args):
                results = [subprocess.run([sys.executable, '-B', '-I', '-c', boot,
                            str(source), str(standalone), *args],
                            capture_output=True, timeout=60) for source in (old, standalone)]
                self.assertEqual((results[0].returncode, results[0].stdout, results[0].stderr),
                                 (results[1].returncode, results[1].stdout, results[1].stderr))

    @source_only.skip_unless_source_repo()
    def test_every_existing_command_help_and_safe_reports_match_head_bytes(self):
        if source_only.committed_git_tuple(ROOT) is None:
            self.skipTest(source_only.COMMITTED_GIT_REASON)
        baseline = subprocess.run(['git', '-C', str(ROOT), 'show',
                                   'HEAD:.agentic/scripts/workflow.py'],
                                  check=True, capture_output=True, timeout=30).stdout
        old = self.root / 'baseline.py'
        old.write_bytes(baseline)
        # Both versions see the same root, clock and synthetic host probe.
        # Compare raw result bytes; never normalize captured command output.
        boot = ('import sys; p=sys.argv.pop(1); sys.argv.pop(0); '
                'sys.path.insert(0,' + repr(str(ROOT / '.agentic/lib')) + '); '
                'import agentic.canonical; '
                'agentic.canonical.now_text=lambda: "2026-11-27T00:00:00.000000Z"; '
                'import agentic.host_preflight; '
                'agentic.host_preflight.symlink_privilege=lambda: '
                '("SKIP", "synthetic unavailable probe", "test fixture"); '
                'exec(compile(open(p,"rb").read(),sys.argv[0],"exec"),'
                '{"__name__":"__main__","__file__":sys.argv[0]})')
        def execute(args, previous=False):
            command = [sys.executable, '-B', '-I', '-c', boot,
                       str(old if previous else ENTRY), str(ENTRY)]
            return subprocess.run(command + ['--root', str(ROOT), *args],
                                  capture_output=True, timeout=60)
        help_result = execute(['--help'], True)
        self.assertEqual(0, help_result.returncode, help_result.stderr)
        commands = re.search(rb'\{([^}]+)\}', help_result.stdout).group(1).decode().split(',')
        cases = [['--help'], *[[name, '--help'] for name in commands],
                 ['doctor', '--json'], ['status', '--json'], ['describe']]
        for args in cases:
            with self.subTest(args=args):
                previous, current = execute(args, True), execute(args)
                self.assertEqual((previous.returncode, previous.stdout, previous.stderr),
                                 (current.returncode, current.stdout, current.stderr))


if __name__ == '__main__':
    unittest.main()
