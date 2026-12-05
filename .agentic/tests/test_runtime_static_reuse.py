"""AWF-299: authenticate the complete runtime without executing existing bytes."""
import os
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from runtime_fixture_modes import set_runtime_fixture_modes
from unittest.mock import patch

import test_provision_runtime as provision_tests
from agentic import ValidationError
from agentic.runtime_commands import installed_paths


class StaticComparisonTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix', 'POSIX permission bits contract')
    def test_every_file_directory_and_root_mode_must_match(self):
        from agentic.runtime_reuse import compare_runtime
        for relative, mode in (('.', 0o700), ('empty', 0o700), ('nested', 0o700),
                               ('nested/module.py', 0o600), ('python', 0o644)):
            with self.subTest(relative=relative), tempfile.TemporaryDirectory() as raw:
                old, stage = Path(raw) / 'old', Path(raw) / 'stage'
                for root in (old, stage):
                    (root / 'empty').mkdir(parents=True)
                    (root / 'nested').mkdir()
                    for directory in (root, root / 'empty', root / 'nested'):
                        directory.chmod(0o755)
                    (root / 'nested/module.py').write_bytes(b'module')
                    (root / 'nested/module.py').chmod(0o644)
                    (root / 'python').write_bytes(b'executable')
                    (root / 'python').chmod(0o755)
                self.assertIsNone(compare_runtime(old, stage))
                (old / relative).chmod(mode)
                self.assertIsNotNone(compare_runtime(old, stage))
                (stage / relative).chmod(mode)
                self.assertIsNone(compare_runtime(old, stage))

    @unittest.skipUnless(os.name == 'posix', 'POSIX writable runtime contract')
    def test_existing_writable_modes_refuse_even_when_stage_matches(self):
        from agentic.runtime_reuse import compare_runtime
        for relative in ('.', 'empty', 'nested', 'nested/module.py'):
            for writable in (0o020, 0o002):
                with self.subTest(relative=relative, writable=writable), tempfile.TemporaryDirectory() as raw:
                    old, stage = Path(raw) / 'old', Path(raw) / 'stage'
                    for root in (old, stage):
                        (root / 'empty').mkdir(parents=True)
                        (root / 'nested').mkdir()
                        (root / 'nested/module.py').write_bytes(b'module')
                        for path in (root, root / 'empty', root / 'nested', root / 'nested/module.py'):
                            path.chmod(0o755 if path.is_dir() else 0o644)
                    self.assertIsNone(compare_runtime(old, stage))
                    for root in (old, stage):
                        target = root / relative
                        target.chmod((0o755 if target.is_dir() else 0o644) | writable)
                    self.assertIn('writable', compare_runtime(old, stage))

    @unittest.skipUnless(os.name == 'nt', 'Windows empirical normalization contract')
    def test_only_exact_activation_lines_change_and_executables_are_never_normalized(self):
        from agentic.runtime_reuse import _activation_expected, _activation_lines, compare_runtime
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            old, stage = root / '.venv', root / ('.venv.staging-' + 'a' * 32)
            for path in (old, stage):
                (path / 'Scripts').mkdir(parents=True)
                for name in ('activate', 'activate.bat', 'activate.fish'):
                    relative = 'Scripts/' + name
                    lines = _activation_lines(relative, path)
                    (path / relative).write_bytes(('\r\n'.join(['# unchanged', *lines, '# tail']) + '\r\n').encode())
                (path / 'Scripts/python.exe').write_bytes(b'MZ' + str(stage).encode())
            self.assertIsNone(compare_runtime(old, stage))
            exe = old / 'Scripts/python.exe'
            exe.write_bytes(b'MZ' + str(old).encode())
            self.assertIn('Scripts/python.exe', compare_runtime(old, stage))
            exe.write_bytes((stage / 'Scripts/python.exe').read_bytes())
            for name in ('activate', 'activate.bat', 'activate.fish'):
                relative = 'Scripts/' + name
                original = (old / relative).read_bytes()
                for changed in (original + b'echo injected\n', original.replace(b'# tail', str(old).encode()),
                                original.replace(b'VIRTUAL_ENV', b'INJECTED_ENV', 1)):
                    (old / relative).write_bytes(changed)
                    self.assertIsNotNone(compare_runtime(old, stage))
                (old / relative).write_bytes(original)
            # Unknown templates fail closed, rather than widening normalization.
            with self.assertRaises(ValidationError):
                _activation_expected(b'unknown template\n', 'Scripts/activate', stage, old)

    def test_full_file_set_and_all_non_activation_bytes_are_exact(self):
        from agentic.runtime_reuse import compare_runtime
        with tempfile.TemporaryDirectory() as raw:
            old, stage = Path(raw) / 'old', Path(raw) / 'stage'
            old.mkdir()
            stage.mkdir()
            for name in ('pyvenv.cfg', 'python.exe', 'RECORD', 'module.py'):
                (old / name).write_bytes(b'original')
                (stage / name).write_bytes(b'original')
            for fixture in (old, stage):
                set_runtime_fixture_modes(fixture)
            self.assertIsNone(compare_runtime(old, stage))
            for name in ('pyvenv.cfg', 'python.exe', 'RECORD', 'module.py', 'extra'):
                with self.subTest(name=name):
                    (old / name).write_bytes(b'tampered')
                    self.assertIsNotNone(compare_runtime(old, stage))
                    if name == 'extra':
                        (old / name).unlink()
                    else:
                        (old / name).write_bytes(b'original')
            (old / 'module.py').unlink()
            self.assertIsNotNone(compare_runtime(old, stage))
            (old / 'module.py').write_bytes(b'original')
            (old / 'extra-directory').mkdir()
            self.assertIsNotNone(compare_runtime(old, stage))

    @unittest.skipUnless(os.name == 'posix', 'POSIX hand-built writable runtime contract')
    def test_hand_built_group_writable_runtime_refuses_before_byte_comparison(self):
        import stat
        from agentic.runtime_reuse import compare_runtime
        from agentic.safeio import Tree
        for mask in (0o002, 0o022):
            with self.subTest(umask=oct(mask)), tempfile.TemporaryDirectory() as raw:
                old, stage = Path(raw) / 'old', Path(raw) / 'stage'
                previous = os.umask(mask)
                try:
                    for root in (old, stage):
                        (root / 'bin').mkdir(parents=True)
                        (root / 'bin/python').write_bytes(b'interpreter')
                        (root / 'module.py').write_bytes(b'module')
                        set_runtime_fixture_modes(root, executables=('bin/python',))
                finally:
                    os.umask(previous)
                for root in (old, stage):
                    self.assertEqual({'.': 0o755, 'bin': 0o755, 'bin/python': 0o755, 'module.py': 0o644},
                        {relative: stat.S_IMODE((root / relative).stat().st_mode)
                         for relative in ('.', 'bin', 'bin/python', 'module.py')})
                self.assertIsNone(compare_runtime(old, stage))
                (old / 'module.py').chmod(0o664)
                with patch.object(Tree, 'read', side_effect=AssertionError('byte comparison before permission refusal')):
                    self.assertIn('group- or world-writable', compare_runtime(old, stage))
    def test_link_and_junction_targets_are_never_read(self):
        from agentic.runtime_reuse import compare_runtime
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            old, stage, target = (root / name for name in ('old', 'stage', 'owner'))
            for path in (old, stage, target):
                path.mkdir()
            (target / 'sentinel').write_bytes(b'owner data')
            link = old / 'foreign'
            if os.name == 'nt':
                import _winapi
                _winapi.CreateJunction(str(target), str(link))
            else:
                link.symlink_to(target, target_is_directory=True)
            from agentic.safeio import Tree
            original = Tree._pin_absolute
            def pinned(tree, path, create=False):
                self.assertFalse(Path(path).is_relative_to(link), 'followed linked directory')
                self.assertFalse(Path(path).is_relative_to(target), 'followed owner directory')
                return original(tree, path, create)
            with patch.object(Tree, '_pin_absolute', pinned):
                self.assertIsNotNone(compare_runtime(old, stage))
            self.assertEqual(b'owner data', (target / 'sentinel').read_bytes())


class ProvisionStaticReuseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        provision_tests.CloneRuntimeTests.setUpClass()
        cls.addClassCleanup(provision_tests.CloneRuntimeTests.doClassCleanups)

    def setUp(self):
        self.fixture = provision_tests.CloneRuntimeTests('runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_clean_repeat_reuses_identity_and_retains_one_unused_stage_each_time(self):
        f = self.fixture
        self.assertEqual(0, f.provision().returncode)
        runtime = f.root / '.agentic/.venv'
        identity = runtime.stat().st_ino
        inventory = {p.relative_to(runtime): (p.read_bytes(), p.stat().st_mtime_ns)
                     for p in runtime.rglob('*') if p.is_file()}
        retained = set()
        for _ in range(2):
            result = f.provision()
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn('Decision: REUSED', result.stderr)
            self.assertIn('Decision: REUSED', result.stdout)
            self.assertEqual(identity, runtime.stat().st_ino)
            self.assertEqual(inventory, {p.relative_to(runtime): (p.read_bytes(), p.stat().st_mtime_ns)
                                         for p in runtime.rglob('*') if p.is_file()})
            current = set(runtime.parent.glob('.venv.unused-stage-*'))
            self.assertEqual(1, len(current - retained))
            f.assert_cleanup_warning(result.stderr, next(iter(current - retained)))
            retained = current
            self.assertFalse(list(runtime.parent.glob('.venv.backup-*')))
            self.assertFalse(list(runtime.parent.glob('.venv.staging-*')))
        from agentic.runtime_commands import command_catalog, render_doctor
        from agentic.providers.github_status import project_status, render_status
        for report, render in ((command_catalog(f.root), render_doctor),
                               (project_status(f.root), render_status)):
            self.assertEqual({'REUSED'}, {row['status'] for row in report['runtime_provision']})
            for path in retained:
                f.assert_cleanup_warning(render(report), path)

    def test_planted_payloads_are_replaced_without_execution(self):
        f = self.fixture
        for fault in ('wrapper', 'sitecustomize', 'pth', 'cfg', 'extra', 'activation', 'missing', 'link'):
            with self.subTest(fault=fault):
                self.assertEqual(0, f.provision().returncode)
                runtime = f.root / '.agentic/.venv'
                identity = runtime.stat().st_ino
                marker = Path(f.temp.name) / ('sentinel-' + fault)
                site = next(runtime.rglob('attrs/__init__.py')).parent.parent
                payload = 'import pathlib; pathlib.Path(' + repr(str(marker)) + ').write_text("executed")\n'
                if fault == 'wrapper':
                    if os.name == 'nt':
                        compiler = Path(os.environ['WINDIR']) / 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
                        self.assertTrue(compiler.is_file(), 'Offline Windows C# compiler required for sentinel PE')
                        source, executable = Path(f.temp.name) / 'wrapper.cs', Path(f.temp.name) / 'wrapper.exe'
                        source.write_text('class Wrapper { static void Main() { System.IO.File.WriteAllText(' +
                                          json.dumps(str(marker)) + ', "executed"); } }')
                        built = subprocess.run([str(compiler), '/nologo', '/out:' + str(executable), str(source)],
                                               capture_output=True, text=True, timeout=30,
                                               env={**os.environ, 'TEMP': f.temp.name, 'TMP': f.temp.name})
                        self.assertEqual(0, built.returncode, built.stdout + built.stderr)
                        # Prove the exact planted PE would write the sentinel.
                        subprocess.run([str(executable)], check=True, timeout=30)
                        self.assertEqual('executed', marker.read_text())
                        marker.unlink()
                        installed_paths(f.root)[1].write_bytes(executable.read_bytes())
                    else:
                        installed_paths(f.root)[1].write_text('#!/bin/sh\necho executed > ' +
                            __import__('shlex').quote(str(marker)) + '\nexit 99\n')
                elif fault in ('sitecustomize', 'pth'):
                    (site / ('sitecustomize.py' if fault == 'sitecustomize' else 'evil.pth')).write_text(payload)
                elif fault == 'cfg':
                    cfg = runtime / 'pyvenv.cfg'
                    cfg.write_bytes(cfg.read_bytes() + b'# changed\n')
                    (site / 'sitecustomize.py').write_text(payload)
                elif fault == 'activation':
                    script = runtime / ('Scripts/activate' if os.name == 'nt' else 'bin/activate')
                    script.write_bytes(script.read_bytes() + b'echo tampered\n')
                elif fault == 'missing':
                    next(runtime.rglob('attrs/__init__.py')).unlink()
                elif fault == 'link':
                    target = Path(f.temp.name) / 'owner-target'
                    target.mkdir()
                    (target / 'sentinel.py').write_text(payload)
                    if os.name == 'nt':
                        import _winapi
                        _winapi.CreateJunction(str(target), str(runtime / 'foreign'))
                    else:
                        (runtime / 'foreign').symlink_to(target, target_is_directory=True)
                else:
                    (runtime / 'extra').write_text(payload)
                before_backups = set(runtime.parent.glob('.venv.backup-*'))
                result = f.provision()
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertIn('Decision: REPLACED', result.stderr)
                self.assertNotEqual(identity, runtime.stat().st_ino)
                self.assertFalse(marker.exists())
                backups = set(runtime.parent.glob('.venv.backup-*')) - before_backups
                self.assertEqual(1, len(backups))
                backup = backups.pop()
                self.assertEqual(identity, backup.stat().st_ino)
                f.assert_cleanup_warning(result.stderr, backup)
                f.assert_valid_runtime()
                self.assertFalse(marker.exists())

    def test_result_reuse_never_validates_or_executes_existing_interpreter(self):
        from agentic import adoption_config as adoption
        f = self.fixture
        first = adoption.ensure_installed_runtime(f.root, wheelhouse=f.wheelhouse, runtime_only=True)
        self.assertEqual('REPLACED', first['status'])
        existing = installed_paths(f.root)[1]
        original = adoption._validate_runtime
        def validate(interpreter, *args):
            self.assertNotEqual(existing, interpreter)
            return original(interpreter, *args)
        original_run = subprocess.run
        def run(command, *args, **kwargs):
            self.assertNotEqual(existing.resolve(), Path(command[0]).resolve())
            return original_run(command, *args, **kwargs)
        with patch.object(adoption, '_validate_runtime', side_effect=validate) as validated, \
                patch.object(adoption.subprocess, 'run', side_effect=run):
            second = adoption.ensure_installed_runtime(f.root, wheelhouse=f.wheelhouse, runtime_only=True)
        self.assertEqual('REUSED', second['status'])
        self.assertEqual(1, validated.call_count)
        self.assertEqual(1, len(second['transaction_cleanup_failures']))

    def test_result_refusal_and_retained_stage_status(self):
        from agentic.adoption_config import ensure_installed_runtime
        from agentic.runtime_commands import command_catalog
        f = self.fixture
        with patch('agentic.adoption_config._validate_runtime', side_effect=ValidationError('refused stage')):
            with self.assertRaisesRegex(ValidationError, 'refused stage'):
                ensure_installed_runtime(f.root, wheelhouse=f.wheelhouse, runtime_only=True)
        self.assertEqual('REFUSED', command_catalog(f.root)['runtime_provision'][0]['status'])
        result = f.provision(Path(f.temp.name) / 'missing')
        self.assertEqual(2, result.returncode)
        self.assertIn('Decision: REFUSED', result.stderr)


if __name__ == '__main__':
    unittest.main()
