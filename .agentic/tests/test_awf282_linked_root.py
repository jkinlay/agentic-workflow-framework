"""AWF-282: linked roots retain no-follow checks inside the project.

Doctor keeps main's canonical path spelling. Other root fields retain main's
user-supplied Path.absolute() spelling, including genuine Windows 8.3 aliases. Resolve only the trusted root for I/O
and identity; record canonical_root / canonical_path in additional fields,
never in place of that spelling. Each callee derives its I/O root once from
the root it receives; callers cannot supply a second root to redirect I/O.
Descendant links remain refused. Acceptance 3 permits recording both paths.
"""
from contextlib import redirect_stdout
import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_only  # noqa: E402,F401
import test_bootstrap_configuration as fixtures  # noqa: E402
from agentic import cli  # noqa: E402
from agentic.child_process import child_env  # noqa: E402


class RootBoundaryTests(unittest.TestCase):
    def test_selected_root_is_resolved_once_before_dispatch(self):
        selected = Path('selected-parent') / 'project'
        canonical = selected.resolve()
        original = Path.resolve
        resolved = []

        def resolve(path, *args, **kwargs):
            resolved.append(path)
            return original(path, *args, **kwargs)

        out = io.StringIO()
        with patch.object(Path, 'resolve', resolve), patch(
                'agentic.providers.github_status.project_status',
                return_value={'project_state': 'CONFIGURED', 'root': str(canonical)}) as status, redirect_stdout(out):
            code = cli.main(['--root', str(selected), 'status', '--json'])
        self.assertEqual(0, code)
        self.assertEqual([selected], resolved)
        self.assertEqual(canonical, status.call_args.args[0])
        self.assertEqual(str(canonical), json.loads(out.getvalue())['root'])


    def test_evaluator_derives_pinned_policy_io_from_received_root(self):
        from agentic import gates
        selected = (Path('selected-parent') / '..' / 'project').absolute()
        canonical = selected.resolve()
        original = Path.resolve
        resolved = []

        def resolve(path, *args, **kwargs):
            resolved.append(path)
            return original(path, *args, **kwargs)

        with patch.object(Path, 'resolve', resolve), patch(
                'agentic.gates.validate_config'), patch(
                'agentic.shared_owner_policy._refuse_hidden_opt_out',
                side_effect=cli.ValidationError('observed canonical policy root')) as policy:
            with self.assertRaisesRegex(cli.ValidationError, 'observed canonical policy root'):
                gates.evaluate({}, {}, {}, None, '', repository=selected)
        self.assertEqual([selected], resolved)
        self.assertEqual(canonical, policy.call_args.args[1])

    def test_evaluator_cli_carries_received_root_with_canonical_identity(self):
        import tempfile
        import test_cli_intake_assignment as intake
        with tempfile.TemporaryDirectory() as folder:
            runtime, config, bundle, state, *_ = intake.CliIntakeAssignmentTests()._fixture(folder)
            out = io.StringIO()
            with patch('agentic.cli.evaluate', return_value={'status': 'captured'}) as gate, \
                    redirect_stdout(out):
                code = cli.main(['--root', str(runtime), 'evaluate', str(bundle),
                                 '--config', str(config), '--assignment-state', str(state),
                                 '--now', intake.NOW])
            self.assertEqual(0, code)
            self.assertEqual({'status': 'captured'}, json.loads(out.getvalue()))
            self.assertEqual(runtime.absolute(), gate.call_args.kwargs['repository'])
            self.assertNotIn('canonical_repository', gate.call_args.kwargs)
            self.assertEqual(runtime.resolve(), gate.call_args.kwargs['repository'].resolve())

    def test_doctor_default_api_preserves_installed_paths_spelling(self):
        from agentic.runtime_commands import command_catalog, powershell_quote
        literal = Path('literal-project')
        with patch('agentic.runtime_commands.installed_paths', return_value=(
                literal, literal / 'python', literal / 'workflow.py')):
            report = command_catalog(literal)
        self.assertEqual(str(literal), report['root'])
        for command in report['commands']:
            self.assertIn('--root ' + powershell_quote(literal), command['command'])

    def test_doctor_retains_main_spelling_and_canonical_identity(self):
        from agentic.runtime_commands import command_catalog, installed_paths, powershell_quote
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve()
        canonical = base / 'project'
        canonical.mkdir()
        selected = base / 'selected-parent'
        InstalledLinkedRootTests().directory_link(selected, canonical)
        absolute = selected.absolute()
        canonical = selected.resolve()
        with patch('agentic.runtime_commands.installed_paths', wraps=installed_paths) as paths, patch(
                'agentic.runtime_commands.runtime_backup_warnings', return_value=[]) as warnings:
            report = command_catalog(absolute)
        self.assertEqual(absolute, paths.call_args.args[0])
        self.assertEqual(canonical, warnings.call_args.args[0])
        self.assertEqual(str(canonical), report['root'])
        self.assertEqual(str(canonical), report['canonical_root'])
        for command in report['commands']:
            self.assertIn('--root ' + powershell_quote(canonical), command['command'])
        cli.Contracts(Path(cli.__file__).resolve().parents[2] / 'schemas').validate(
            'doctor-output', report)

    def test_handoff_records_both_paths_without_comparing_host_local_paths(self):
        from agentic.handoff import build_snapshot, compare_snapshot
        selected = Path('selected-parent') / '..' / 'project'
        absolute = selected.absolute()
        canonical = selected.resolve()
        with patch('agentic.handoff._accepted_config', return_value=None) as config, patch(
                'agentic.handoff._git', return_value=None) as git:
            snapshot = build_snapshot(absolute, status={'project_state': 'CONFIGURED'})
        self.assertEqual(canonical, config.call_args.args[0])
        self.assertTrue(git.call_args_list)
        self.assertTrue(all(call.args[0] == canonical for call in git.call_args_list))
        self.assertEqual(str(absolute), snapshot['repository']['path']['value'])
        self.assertEqual(str(canonical), snapshot['repository']['canonical_path']['value'])
        self.assertEqual('MATCH', compare_snapshot(snapshot, snapshot)['status'])
        with patch('agentic.handoff._accepted_config', return_value=None), patch(
                'agentic.handoff._git', return_value=None):
            other = build_snapshot(canonical, status={'project_state': 'CONFIGURED'},
                                   now=snapshot['generated_at'])
        self.assertEqual('MATCH', compare_snapshot(snapshot, other)['status'])
        self.assertEqual(snapshot['repository']['canonical_path'],
                         other['repository']['canonical_path'])


class InstalledLinkedRootTests(unittest.TestCase):
    def directory_link(self, link, target):
        if os.name == 'nt':
            done = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)],
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        else:
            try:
                link.symlink_to(target, target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest('directory symlink unavailable: '
                              f'{type(exc).__name__} errno={getattr(exc, "errno", None)}')
        self.assertEqual(target, link.resolve())

    def exercise_linked_parent(self):
        fixture = fixtures.ConfiguredInstallerTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        # Use a canonical real root even on systems with /tmp or /var aliases.
        fixture.base = fixture.base.resolve()
        fixture.source = fixture.base / 'source'
        fixture.dest = fixture.base / 'project'
        wheelhouse = fixture.prepare_runtime_source()
        installed = fixture.perform()
        self.assertEqual('INSTALLED', installed['status'])
        runtime = fixtures.adoption.ensure_installed_runtime(fixture.dest, wheelhouse)
        entry = fixture.dest / '.agentic/scripts/workflow.py'
        interpreter = str(Path(runtime['interpreter']).resolve())
        self.assertTrue(Path(interpreter).is_relative_to(fixture.dest / '.agentic/.venv'))
        alias = fixture.base / 'linked parent'
        self.directory_link(alias, fixture.base)
        linked_root = alias / 'project'
        self.assertNotEqual(fixture.dest, linked_root)
        env = child_env()

        def invoke(root, command, *arguments):
            return subprocess.run([interpreter, '-B', '-I', str(entry), '--root',
                                   str(root), command, *arguments], cwd=fixture.dest,
                                  env=env, capture_output=True, text=True, timeout=60)

        # Each surface must agree with both the real root and the cwd control.
        for root in (fixture.dest, Path('.'), linked_root):
            for command in ('verify-installation', 'validate-config', 'status'):
                with self.subTest(root=str(root), command=command):
                    args = ('--json',) if command == 'status' else ()
                    done = invoke(root, command, *args)
                    self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                    value = json.loads(done.stdout)
                    if command == 'verify-installation':
                        self.assertIs(value['integrity_valid'], True)
                    elif command == 'validate-config':
                        self.assertEqual('ACCEPTED', value['status'])
                    else:
                        self.assertEqual('CONFIGURED', value['project_state'])
            report = invoke(root, 'doctor', '--json')
            self.assertEqual(0, report.returncode, report.stdout + report.stderr)
            value = json.loads(report.stdout)
            self.assertEqual(str(fixture.dest), value.get('canonical_root', value['root']))
            self.assertEqual(root == linked_root, 'canonical_root' in value)
            expected_root = fixture.dest.resolve()
            self.assertEqual(str(expected_root), json.loads(report.stdout)['root'])

        # This link is BELOW the chosen root and points outside the project.
        # Resolving --root must never resolve or authorize this config path.
        outside = fixture.base / 'outside-config'
        outside.mkdir()
        (outside / 'PROJECT_CONFIG.yaml').write_bytes(
            (fixture.dest / '.agentic/PROJECT_CONFIG.yaml').read_bytes())
        internal = fixture.dest / 'linked-config'
        self.directory_link(internal, outside)
        done = invoke(linked_root, 'publication-render', '--input',
                      str(fixture.dest / 'linked-config/PROJECT_CONFIG.yaml'))
        self.assertEqual(2, done.returncode, done.stdout + done.stderr)
        self.assertEqual('', done.stdout)
        value = json.loads(done.stderr)
        if os.name != 'nt' and value['status'] == 'ACCESS_UNAVAILABLE':
            # O_DIRECTORY | O_NOFOLLOW can report a linked directory as ENOTDIR.
            self.assertIn(value['diagnostic']['os_error_code'], (errno.ENOTDIR, errno.ELOOP))
            self.assertIn(internal.name, value['reason'])
            self.assertIn(internal.name, value['diagnostic']['path'])
        else:
            self.assertEqual('REJECTED', value['status'])
            self.assertIn('DIAGNOSTIC_INVALID: Refusing link, reparse point, or wrong file type',
                          value['reason'])
        self.assertIs(value['execution_authority'], False)
        self.assertNotIn((outside / 'PROJECT_CONFIG.yaml').read_text(encoding='utf-8'),
                         done.stdout + done.stderr)

    @unittest.skipUnless(os.name == 'nt', 'Windows junction regression')
    def test_windows_junction_parent(self):
        self.exercise_linked_parent()

    @unittest.skipIf(os.name == 'nt', 'POSIX directory symlink regression')
    def test_posix_symlinked_parent(self):
        self.exercise_linked_parent()


if __name__ == '__main__':
    unittest.main()
