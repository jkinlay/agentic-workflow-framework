"""AWF-299: final activation paths and narrow POSIX static reuse."""
import os
from pathlib import Path
import shlex
import shutil
import tempfile
import unittest

from runtime_fixture_modes import set_runtime_fixture_modes
from unittest.mock import patch

import test_provision_runtime as provision_tests
from agentic import ValidationError
from agentic.runtime_reuse import compare_runtime


def assert_batch_prompt_lines(case, raw, template, prompt):
    """Require every exact prompt assignment rendered from the builder template."""
    prompt_lines = [line for line in template.splitlines()
                    if line.lstrip().startswith(('set PROMPT=', 'set "PROMPT=',
                                                 'set VIRTUAL_ENV_PROMPT=', 'set "VIRTUAL_ENV_PROMPT='))]
    case.assertTrue(any(line.lstrip().startswith(('set PROMPT=', 'set "PROMPT='))
                        for line in prompt_lines))
    for line in prompt_lines:
        case.assertIn(line.replace('__VENV_PROMPT__', prompt), raw.splitlines())


def posix_scripts(root, version=13):
    """Path-bearing lines from CPython 3.11-3.13, independent of host layout."""
    path, name = shlex.quote(str(root)), shlex.quote(root.name)
    if version == 13:
        bash = [f'        VIRTUAL_ENV=$(cygpath {path})', f'        export VIRTUAL_ENV={path}',
                f'VIRTUAL_ENV_PROMPT={name}', '    PS1="("' + name + '") ${PS1:-}"']
        csh = [f'setenv VIRTUAL_ENV {path}', f'setenv VIRTUAL_ENV_PROMPT {name}',
               '    set prompt = "("' + name + '") $prompt:q"']
        fish = [f'set -gx VIRTUAL_ENV {path}', f'set -gx VIRTUAL_ENV_PROMPT {name}',
                '        printf "%s(%s)%s " (set_color 4B8BBE) ' + name + ' (set_color normal)']
    else:
        prompt = '(' + root.name + ') '
        bash = ([f'VIRTUAL_ENV="{root}"'] if version == 11 else
                [f'    export VIRTUAL_ENV=$(cygpath "{root}")', f'    export VIRTUAL_ENV="{root}"'])
        bash += ['    PS1="' + prompt + '${PS1:-}"', f'    VIRTUAL_ENV_PROMPT="{prompt}"']
        csh = [f'setenv VIRTUAL_ENV "{root}"', '    set prompt = "' + prompt + '$prompt"',
               f'    setenv VIRTUAL_ENV_PROMPT "{prompt}"']
        fish = [f'set -gx VIRTUAL_ENV "{root}"', f'    set -gx VIRTUAL_ENV_PROMPT "{prompt}"',
                f'        printf "%s%s%s" (set_color 4B8BBE) "{prompt}" (set_color normal)']
    return {'bin/activate': bash, 'bin/activate.csh': csh, 'bin/activate.fish': fish}


def write_posix(root, version=13):
    (root / 'bin').mkdir(parents=True)
    for relative, lines in posix_scripts(root, version).items():
        (root / relative).write_bytes(('\n'.join(['# unchanged', *lines, '# tail']) + '\n').encode())
    (root / 'bin/python').write_bytes(b'ELF-independent-interpreter')
    (root / 'pyvenv.cfg').write_bytes(b'home = host\n')
    set_runtime_fixture_modes(root, executables=('bin/python',))


class PosixActivationTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix', 'POSIX lib64 alias contract')
    def test_lib64_alias_is_exact_symmetric_and_never_walked(self):
        from agentic.safeio import Tree
        for left, right in (('link', 'link'), ('link', 'absent'), ('absent', 'link'),
                            ('other', 'link'), ('link', 'other'), ('directory', 'link'),
                            ('link', 'directory')):
            with self.subTest(left=left, right=right), tempfile.TemporaryDirectory() as raw:
                final, stage = Path(raw) / '.venv', Path(raw) / ('.venv.staging-' + 'a' * 32)
                for root, kind in ((final, left), (stage, right)):
                    write_posix(root)
                    (root / 'lib').mkdir()
                    if kind == 'directory':
                        (root / 'lib64').mkdir()
                    elif kind != 'absent':
                        try:
                            (root / 'lib64').symlink_to('lib' if kind == 'link' else 'elsewhere',
                                                      target_is_directory=True)
                        except (OSError, NotImplementedError):
                            self.skipTest('Cannot create symlinks')
                    set_runtime_fixture_modes(root, executables=('bin/python',))
                original = Tree._pin_absolute
                linked_roots = {root for root, kind in ((final, left), (stage, right))
                                if kind in ('link', 'other')}
                def pin(tree, path, create=False):
                    if tree.root in linked_roots:
                        self.assertNotIn('lib64', Path(path).relative_to(tree.root).parts
                                         if Path(path).is_relative_to(tree.root) else ())
                    return original(tree, path, create)
                with patch.object(Tree, '_pin_absolute', pin):
                    reason = compare_runtime(final, stage)
                if left == right == 'link':
                    self.assertIsNone(reason)
                elif 'other' in (left, right):
                    self.assertIn('refused', reason)
                else:
                    self.assertIsNotNone(reason)

    @unittest.skipUnless(os.name == 'posix', 'Real POSIX venv builder contract')
    def test_real_venv_builder_lib64_tree_reuses(self):
        import venv
        from agentic.runtime_reuse import _activation_expected
        with tempfile.TemporaryDirectory() as raw:
            final, stage = Path(raw) / '.venv', Path(raw) / ('.venv.staging-' + 'b' * 32)
            try:
                venv.EnvBuilder(with_pip=False, symlinks=False).create(stage)
            except (OSError, NotImplementedError):
                self.skipTest('Cannot build venv')
            if not (stage / 'lib64').is_symlink():
                self.skipTest('Host venv builder does not create lib64 alias')
            self.assertEqual('lib', os.readlink(stage / 'lib64'))
            from agentic.runtime_reuse import secure_runtime_permissions
            secure_runtime_permissions(stage)
            shutil.copytree(stage, final, symlinks=True)
            # The copy still names the stage; regenerate only activation lines.
            for relative in posix_scripts(stage):
                (final / relative).write_bytes(_activation_expected(
                    (stage / relative).read_bytes(), relative, stage, final))
            self.assertIsNone(compare_runtime(final, stage))

    def test_legacy_windows_batch_templates_relocate_exactly(self):
        from agentic.runtime_reuse import _activation_expected
        stage = Path('/fixture/.venv.staging-' + 'a' * 32)
        final = stage.with_name('.venv')
        for quoted in (False, True):
            def script(root):
                assignments = ['VIRTUAL_ENV=' + str(root), 'PROMPT=(' + root.name + ') %PROMPT%',
                               'VIRTUAL_ENV_PROMPT=(' + root.name + ') ']
                return ('\r\n'.join('set "' + line + '"' if quoted and index != 1 else 'set ' + line
                                    for index, line in enumerate(assignments)) + '\r\n').encode()
            with self.subTest(quoted=quoted):
                self.assertEqual(script(final), _activation_expected(script(stage), 'Scripts/activate.bat', stage, final))

    def test_posix_layout_reuses_only_path_differences(self):
        for version in (11, 12, 13):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as raw:
                final, stage = Path(raw) / '.venv', Path(raw) / ('.venv.staging-' + 'a' * 32)
                write_posix(final, version)
                write_posix(stage, version)
                self.assertIsNone(compare_runtime(final, stage))
                # A path-bearing executable is never a normalization exception.
                (final / 'bin/python').write_bytes(str(final).encode())
                (stage / 'bin/python').write_bytes(str(stage).encode())
                self.assertIn('bin/python', compare_runtime(final, stage))

    def test_posix_extra_file_prevents_reuse(self):
        with tempfile.TemporaryDirectory() as raw:
            final, stage = Path(raw) / '.venv', Path(raw) / ('.venv.staging-' + 'b' * 32)
            write_posix(final)
            write_posix(stage)
            self.assertIsNone(compare_runtime(final, stage))
            (final / 'extra').write_bytes(b'owner')
            self.assertIn('set differs', compare_runtime(final, stage))

    def test_rewrite_posix_fixtures_preserves_every_other_byte_and_uses_safe_writes(self):
        from agentic.runtime_reuse import relocate_activation
        from agentic.safeio import Tree
        for version in (11, 12, 13):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as raw:
                final, stage = Path(raw) / '.venv', Path(raw) / ('.venv.staging-' + 'c' * 32)
                write_posix(stage, version)
                before = {p.relative_to(stage).as_posix(): p.read_bytes()
                          for p in stage.rglob('*') if p.is_file()}
                written = []
                original = Tree.write
                def write(tree, relative, data, **kwargs):
                    written.append(relative)
                    return original(tree, relative, data, **kwargs)
                with patch.object(Tree, 'write', write):
                    relocate_activation(stage, final)
                self.assertEqual(set(posix_scripts(stage, version)), set(written))
                for relative, original_bytes in before.items():
                    observed = (stage / relative).read_bytes()
                    if relative in posix_scripts(stage, version):
                        expected = ('\n'.join(['# unchanged', *posix_scripts(final, version)[relative], '# tail']) + '\n').encode()
                        self.assertEqual(expected, observed)
                        self.assertNotIn(stage.name.encode(), observed)
                    else:
                        self.assertEqual(original_bytes, observed)

    def test_missing_or_unexpected_stage_bytes_refuse_before_any_write(self):
        from agentic.runtime_reuse import relocate_activation
        from agentic.safeio import Tree
        for fault in ('missing', 'unexpected', 'bare-name', 'slash-name', 'backslash-name',
                      'extra-line', 'missing-script'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as raw:
                final, stage = Path(raw) / '.venv', Path(raw) / ('.venv.staging-' + 'd' * 32)
                write_posix(stage)
                if fault == 'missing':
                    (stage / 'bin/activate').write_bytes(b'# unknown template\n')
                elif fault == 'unexpected':
                    (stage / 'pyvenv.cfg').write_bytes(str(stage).encode())
                elif fault in ('bare-name', 'slash-name', 'backslash-name'):
                    prefix = {'bare-name': '', 'slash-name': 'synthetic/',
                              'backslash-name': 'synthetic\\'}[fault]
                    (stage / 'non-activation').write_bytes((prefix + stage.name).encode())
                elif fault == 'extra-line':
                    with (stage / 'bin/activate').open('ab') as stream:
                        stream.write(b'# unstudied ' + str(stage).encode() + b'\n')
                else:
                    # Rename only in this external temporary fixture.
                    (stage / 'bin/activate.csh').rename(stage / 'bin/foreign')
                with patch.object(Tree, 'write', side_effect=AssertionError('premature write')):
                    with self.assertRaisesRegex(ValidationError, 'RUNTIME_ACTIVATION_'):
                        relocate_activation(stage, final)

    def test_non_path_activation_difference_prevents_reuse(self):
        with tempfile.TemporaryDirectory() as raw:
            final, stage = Path(raw) / '.venv', Path(raw) / ('.venv.staging-' + 'e' * 32)
            write_posix(final)
            write_posix(stage)
            for relative in posix_scripts(final):
                original = (final / relative).read_bytes()
                (final / relative).write_bytes(original + b'echo injected\n')
                self.assertIsNotNone(compare_runtime(final, stage))
                (final / relative).write_bytes(original)


class WindowsActivationFormatTests(unittest.TestCase):
    def test_cpython_windows_formats_relocate_exactly_and_preserve_powershell(self):
        import venv
        from test_runtime_activation_templates import literal
        from agentic.runtime_reuse import relocate_activation
        powershell = (Path(venv.__file__).parent / 'scripts/common/Activate.ps1').read_bytes()
        self.assertNotIn(b'__VENV_', powershell)
        self.assertIn(b'$VenvDir = $VenvExecDir.Parent.FullName', powershell)
        self.assertIn(b'$env:VIRTUAL_ENV = $VenvDir', powershell)
        # Batch formats include early unquoted and later quoted patch releases.
        for version, form in ((11, 'unquoted'), (12, 'legacy-quoted'),
                              (13, 'unquoted'), (13, 'modern-quoted')):
            with self.subTest(version=version, form=form), tempfile.TemporaryDirectory() as raw:
                stage = Path(raw) / ('.venv.staging-' + 'a' * 32)
                final = stage.with_name('.venv')
                (stage / 'Scripts').mkdir(parents=True)
                def batch(root):
                    lines = ['VIRTUAL_ENV=' + str(root), 'PROMPT=(' + root.name + ') %PROMPT%',
                             'VIRTUAL_ENV_PROMPT=' + (root.name if form == 'modern-quoted' else '(' + root.name + ') ')]
                    return ('@echo off\r\n' + '\r\n'.join(
                        'set "' + line + '"' if form == 'modern-quoted' or form == 'legacy-quoted' and index != 1
                        else 'set ' + line for index, line in enumerate(lines)) + '\r\nrem retained\r\n').encode()
                (stage / 'Scripts/activate.bat').write_bytes(batch(stage))
                (stage / 'Scripts/activate').write_bytes(literal(version, 'activate', stage))
                (stage / 'Scripts/Activate.ps1').write_bytes(powershell)
                relocate_activation(stage, final)
                self.assertEqual(batch(final), (stage / 'Scripts/activate.bat').read_bytes())
                self.assertEqual(literal(version, 'activate', final), (stage / 'Scripts/activate').read_bytes())
                self.assertEqual(powershell, (stage / 'Scripts/Activate.ps1').read_bytes())
                for script in (stage / 'Scripts').iterdir():
                    self.assertNotIn(stage.name.encode(), script.read_bytes())


class FinalActivationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        provision_tests.CloneRuntimeTests.setUpClass()
        cls.addClassCleanup(provision_tests.CloneRuntimeTests.doClassCleanups)

    def setUp(self):
        self.fixture = provision_tests.CloneRuntimeTests('runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_adoption_transaction_records_final_activation_bytes_before_rename(self):
        from types import SimpleNamespace
        from agentic.adoption_config import ensure_installed_runtime
        from agentic.installer import _runtime_tree_sha256
        from agentic.safeio import Tree
        f = self.fixture
        final = f.root / '.agentic/.venv'
        stage = final.with_name('.venv.staging-' + 'a' * 32)
        recorded = []
        with Tree(f.root) as tree:
            transaction = SimpleNamespace(root=f.root, tree=tree, runtime_root=final,
                previous_identity=None, had_previous=False, stage=stage,
                backup=final.with_name('.venv.backup-' + 'b' * 32),
                record_runtime_creation=lambda: None,
                record_staged_runtime=lambda: recorded.append(_runtime_tree_sha256(stage)))
            result = ensure_installed_runtime(f.root, wheelhouse=f.wheelhouse, transaction=transaction)
        self.assertEqual('REPLACED', result['status'])
        self.assertEqual([_runtime_tree_sha256(final)], recorded)
        self.assertFalse(stage.exists())
        self.assertNotIn(b'.venv.staging-', (final / ('Scripts/activate' if os.name == 'nt' else 'bin/activate')).read_bytes())

    def test_installed_scripts_source_parse_to_final_path_and_prompt(self):
        f = self.fixture
        result = f.provision()
        self.assertEqual(0, result.returncode, result.stderr)
        final = f.root / '.agentic/.venv'
        relatives = (('Scripts/activate', 'Scripts/activate.bat') +
                     (('Scripts/activate.fish',) if (final / 'Scripts/activate.fish').exists() else ()) if os.name == 'nt'
                     else ('bin/activate', 'bin/activate.csh', 'bin/activate.fish'))
        for relative in relatives:
            with self.subTest(relative=relative):
                raw = (final / relative).read_text(encoding='utf-8')
                self.assertNotIn('.venv.staging-', raw)
                if relative.endswith('.bat'):
                    import venv
                    template = Path(venv.__file__).parent / 'scripts/nt/activate.bat'
                    assignment = next(line for line in template.read_text(encoding='utf-8').splitlines()
                                      if line.startswith(('set VIRTUAL_ENV=', 'set "VIRTUAL_ENV=')))
                    self.assertIn(assignment.replace('__VENV_DIR__', str(final)), raw.splitlines())
                    prompt = final.name if os.sys.version_info >= (3, 13) else '(' + final.name + ') '
                    assert_batch_prompt_lines(self, raw, template.read_text(encoding='utf-8'), prompt)
                else:
                    assignment = next(line.strip() for line in raw.splitlines()
                                      if line.strip().startswith(('export VIRTUAL_ENV=', 'VIRTUAL_ENV=',
                                                                  'setenv VIRTUAL_ENV ', 'set -gx VIRTUAL_ENV '))
                                      and 'cygpath' not in line)
                    value = assignment.split('=', 1)[1] if '=' in assignment else assignment.split('VIRTUAL_ENV ', 1)[1]
                    self.assertEqual([str(final)], shlex.split(value))
                    self.assertTrue(any('.venv' in line for line in raw.splitlines() if 'PROMPT=' in line or 'PROMPT ' in line))
        f.assert_valid_runtime()

    def test_stale_activation_is_replaced_then_clean_repeat_reuses(self):
        f = self.fixture
        self.assertEqual(0, f.provision().returncode)
        final = f.root / '.agentic/.venv'
        from agentic.runtime_reuse import _activation_expected
        stale = final.with_name('.venv.staging-' + 'f' * 32)
        prefix = 'Scripts' if os.name == 'nt' else 'bin'
        for name in ('activate', 'activate.fish', 'activate.bat' if os.name == 'nt' else 'activate.csh'):
            relative = prefix + '/' + name
            path = final / relative
            if not path.exists() and os.name == 'nt' and name == 'activate.fish':
                continue
            path.write_bytes(_activation_expected(path.read_bytes(), relative, final, stale))
        result = f.provision()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('Decision: REPLACED', result.stdout)
        result = f.provision()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('Decision: REUSED', result.stdout)


if __name__ == '__main__':
    unittest.main()
