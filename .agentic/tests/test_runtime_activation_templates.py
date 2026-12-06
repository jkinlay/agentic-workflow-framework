"""AWF-299: real CPython activation forms and optional script inventory."""
import os
from pathlib import Path
import shlex
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from runtime_fixture_modes import set_runtime_fixture_modes
import venv

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from agentic import ValidationError
from agentic.runtime_reuse import _activation_expected, compare_runtime, relocate_activation


# Literal path-bearing lines observed in CPython, including indentation/quoting.
FORMS = {
    11: {
        'activate': 'VIRTUAL_ENV="<P>"\n    PS1="(<N>) ${PS1:-}"\n    VIRTUAL_ENV_PROMPT="(<N>) "\n',
        'activate.csh': 'setenv VIRTUAL_ENV "<P>"\n    set prompt = "(<N>) $prompt"\n    setenv VIRTUAL_ENV_PROMPT "(<N>) "\n',
        'activate.fish': 'set -gx VIRTUAL_ENV "<P>"\n    set -gx VIRTUAL_ENV_PROMPT "(<N>) "\n        printf "%s%s%s" (set_color 4B8BBE) "(<N>) " (set_color normal)\n',
    },
    12: {
        'activate': "        VIRTUAL_ENV=$(cygpath <Q>)\n        export VIRTUAL_ENV=<Q>\nVIRTUAL_ENV_PROMPT='(<N>) '\n    PS1=\"(\"'(<N>) '\") ${PS1:-}\"\n",
        'activate.csh': 'setenv VIRTUAL_ENV "<P>"\n    set prompt = "(<N>) $prompt"\n    setenv VIRTUAL_ENV_PROMPT "(<N>) "\n',
        'activate.fish': 'set -gx VIRTUAL_ENV "<P>"\n    set -gx VIRTUAL_ENV_PROMPT "(<N>) "\n        printf "%s%s%s" (set_color 4B8BBE) "(<N>) " (set_color normal)\n',
    },
    13: {
        'activate': '        VIRTUAL_ENV=$(cygpath <Q>)\n        export VIRTUAL_ENV=<Q>\nVIRTUAL_ENV_PROMPT=<N>\n    PS1="("<N>") ${PS1:-}"\n',
        'activate.csh': 'setenv VIRTUAL_ENV <Q>\nsetenv VIRTUAL_ENV_PROMPT <N>\n        set prompt = "("<N>") $prompt:q"\n',
        'activate.fish': 'set -gx VIRTUAL_ENV <Q>\nset -gx VIRTUAL_ENV_PROMPT <N>\n        printf "%s(%s)%s " (set_color 4B8BBE) <N> (set_color normal)\n',
    },
}


# Literal batch template lines: legacy prompt decoration and 3.13 indirection.
BATCH_FORMS = (
    (11, 'set VIRTUAL_ENV=__VENV_DIR__\n'
         'set PROMPT=__VENV_PROMPT__%PROMPT%\n'
         'set VIRTUAL_ENV_PROMPT=__VENV_PROMPT__\n'),
    (12, 'set "VIRTUAL_ENV=__VENV_DIR__"\n'
         'set PROMPT=__VENV_PROMPT__%PROMPT%\n'
         'set "VIRTUAL_ENV_PROMPT=__VENV_PROMPT__"\n'),
    (13, 'set "VIRTUAL_ENV=__VENV_DIR__"\n'
         'set "PROMPT=(__VENV_PROMPT__) %PROMPT%"\n'
         'set "VIRTUAL_ENV_PROMPT=__VENV_PROMPT__"\n'),
    (13, 'set "VIRTUAL_ENV=__VENV_DIR__"\n'
         'set "VIRTUAL_ENV_PROMPT=__VENV_PROMPT__"\n'
         'set "PROMPT=(%VIRTUAL_ENV_PROMPT%) %PROMPT%"\n'),
)


def literal(version, name, root):
    return ('# retained\n' + FORMS[version][name].replace('<P>', str(root)).replace(
        '<Q>', shlex.quote(str(root))).replace('<N>', root.name) + '# tail\n').encode()


class ActivationTemplateTests(unittest.TestCase):
    def test_literal_batch_templates_relocate_every_prompt_line(self):
        from test_runtime_activation_paths import assert_batch_prompt_lines
        stage = Path('/fixture with spaces/.venv.staging-' + 'a' * 32)
        final = stage.with_name('.venv')
        for version, template in BATCH_FORMS:
            for ending in ('\n', '\r\n'):
                with self.subTest(version=version, template=template, ending=ending), tempfile.TemporaryDirectory() as raw:
                    source = Path(raw) / 'scripts/nt/activate.bat'
                    source.parent.mkdir(parents=True)
                    source.write_text('@echo off\n' + template + 'rem retained\n', encoding='utf-8', newline='\n')
                    def render(root):
                        prompt = root.name if version >= 13 else '(' + root.name + ') '
                        return ('@echo off\n' + template + 'rem retained\n').replace(
                            '__VENV_DIR__', str(root)).replace('__VENV_PROMPT__', prompt).replace('\n', ending).encode()
                    with patch('agentic.runtime_reuse.venv.__file__', str(Path(raw) / '__init__.py')), \
                            patch('agentic.runtime_reuse.sys.version_info', (3, version)):
                        observed = _activation_expected(render(stage), 'Scripts/activate.bat', stage, final)
                    self.assertEqual(render(final), observed)
                    self.assertNotIn(stage.name.encode(), observed)
                    prompt = final.name if version >= 13 else '(' + final.name + ') '
                    assert_batch_prompt_lines(self, observed.decode(), template, prompt)

    def test_batch_prompt_assertion_rejects_each_missing_or_wrong_assignment(self):
        from test_runtime_activation_paths import assert_batch_prompt_lines
        for version, template in BATCH_FORMS:
            prompt = '.venv' if version >= 13 else '(.venv) '
            expected = template.replace('__VENV_PROMPT__', prompt)
            prompt_lines = [line for line in expected.splitlines()
                            if line.startswith(('set PROMPT=', 'set "PROMPT=',
                                                'set VIRTUAL_ENV_PROMPT=', 'set "VIRTUAL_ENV_PROMPT='))]
            self.assertEqual(2, len(prompt_lines))
            for line in prompt_lines:
                for replacement in ('', line + '-wrong'):
                    with self.subTest(version=version, line=line, replacement=replacement):
                        with self.assertRaises(AssertionError):
                            assert_batch_prompt_lines(self, expected.replace(line, replacement), template, prompt)

    def test_literal_cpython_311_312_313_forms_on_every_platform(self):
        stage = Path('/fixture with spaces/.venv.staging-' + 'a' * 32)
        final = stage.with_name('.venv')
        for version, scripts in FORMS.items():
            for name in scripts:
                for ending in (b'\n', b'\r\n'):
                    with self.subTest(version=version, name=name, ending=ending):
                        self.assertEqual(literal(version, name, final).replace(b'\n', ending),
                            _activation_expected(literal(version, name, stage).replace(b'\n', ending),
                                                 'bin/' + name, stage, final))

    def test_running_stdlib_templates_relocate_exactly(self):
        templates = Path(venv.__file__).parent / 'scripts'
        stage = Path('/fixture with spaces/.venv.staging-' + 'b' * 32)
        final = stage.with_name('.venv')
        checked = []
        for layout in ('common', 'posix', 'nt'):
            for name in ('activate', 'activate.csh', 'activate.fish', 'activate.bat'):
                source = templates / layout / name
                if not source.is_file():
                    continue
                relative = ('Scripts/' if layout == 'nt' or os.name == 'nt' and layout == 'common' else 'bin/') + name
                def render(root):
                    context = SimpleNamespace(env_dir=str(root), env_name=root.name,
                        prompt=root.name if os.sys.version_info >= (3, 13) else '(' + root.name + ') ',
                        bin_name=relative.split('/')[0], env_exe=str(root / relative.split('/')[0] / 'python'),
                        script_path=str(source))
                    return venv.EnvBuilder().replace_variables(source.read_text(encoding='utf-8'), context).encode()
                with self.subTest(source=source):
                    self.assertEqual(render(final), _activation_expected(render(stage), relative, stage, final))
                checked.append(name)
        self.assertIn('activate', checked)

    def test_absent_scripts_preserve_builder_contract(self):
        with tempfile.TemporaryDirectory() as raw:
            stage = Path(raw) / ('.venv.staging-' + 'c' * 32)
            (stage / 'bin').mkdir(parents=True)
            (stage / 'bin/python').write_bytes(b'fixture interpreter')
            relocate_activation(stage, stage.with_name('.venv'))
            self.assertEqual(b'fixture interpreter', (stage / 'bin/python').read_bytes())

    def test_only_present_scripts_are_relocated(self):
        with tempfile.TemporaryDirectory() as raw:
            stage = Path(raw) / ('.venv.staging-' + 'd' * 32)
            (stage / 'bin').mkdir(parents=True)
            path = stage / 'bin/activate'
            path.write_bytes(literal(13, 'activate', stage))
            relocate_activation(stage, stage.with_name('.venv'))
            self.assertEqual(literal(13, 'activate', stage.with_name('.venv')), path.read_bytes())

    def test_present_unknown_script_is_refused(self):
        with tempfile.TemporaryDirectory() as raw:
            stage = Path(raw) / ('.venv.staging-' + 'e' * 32)
            (stage / 'bin').mkdir(parents=True)
            (stage / 'bin/activate').write_bytes(b'unknown template\n')
            with self.assertRaisesRegex(ValidationError, 'RUNTIME_ACTIVATION_TEMPLATE'):
                relocate_activation(stage, stage.with_name('.venv'))

    def test_literal_non_path_differences_refuse_reuse(self):
        for version, scripts in FORMS.items():
            with self.subTest(version=version), tempfile.TemporaryDirectory() as raw:
                stage = Path(raw) / ('.venv.staging-' + 'f' * 32)
                final = stage.with_name('.venv')
                for root in (stage, final):
                    (root / 'bin').mkdir(parents=True)
                    for name in scripts:
                        (root / 'bin' / name).write_bytes(literal(version, name, root))
                    set_runtime_fixture_modes(root)
                self.assertIsNone(compare_runtime(final, stage))
                for name in scripts:
                    path = final / 'bin' / name
                    original = path.read_bytes()
                    path.write_bytes(original + b'echo injected\n')
                    self.assertIsNotNone(compare_runtime(final, stage))
                    path.write_bytes(original)
