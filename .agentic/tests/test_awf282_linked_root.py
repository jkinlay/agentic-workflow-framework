"""AWF-282: canonical CLI roots retain no-follow checks inside the project."""
from contextlib import redirect_stdout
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
            self.assertEqual(str(fixture.dest), json.loads(report.stdout)['root'])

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
        self.assertEqual('REJECTED', value['status'])
        self.assertIn('DIAGNOSTIC_INVALID: Refusing link, reparse point, or wrong file type',
                      value['reason'])
        self.assertIs(value['execution_authority'], False)

    @unittest.skipUnless(os.name == 'nt', 'Windows junction regression')
    def test_windows_junction_parent(self):
        self.exercise_linked_parent()

    @unittest.skipIf(os.name == 'nt', 'POSIX directory symlink regression')
    def test_posix_symlinked_parent(self):
        self.exercise_linked_parent()


if __name__ == '__main__':
    unittest.main()
