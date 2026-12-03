"""Dormant proposal validation and sanitized, non-authoritative CLI reports."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_only  # noqa: E402,F401
from agentic import ValidationError, cli, configuration
from agentic.canonical import canonical, load
from agentic.coding_standards import AcceptedState, CodingStandardsError, inspect_blob
from agentic.coding_standards_policy import AcceptedStandardsPolicy
from agentic.contracts import Contracts
from agentic.lifecycle import definition

ROOT = Path(__file__).resolve().parents[2]
FIELD = 'coding_standards_file'
PATH = 'private-fixture/style.md'
# Exact source bytes from the assigned pre-slice HEAD; never refresh from HEAD.
SOURCES = {
    'configuration': ('d7fcad045d74dd50deb62495c7c4dd7a0ceedbf6779982ee241140b06aa3472f',
                      '8f627574421394b40cbdb9852f6dd6f38ff34d78', 20957),
    'cli': ('d05ce869d80ee13ed0466c0a164f0a50471917c3c3e550554c3383c18df907c7',
            '5c9e606bf9f0f2110595ffbb3616c98cdcc6276e', 45421),
}


def baseline(name):
    digest, blob, length = SOURCES[name]
    raw = (ROOT / '.agentic/tests/fixtures/history/blobs' / digest).read_bytes()
    assert len(raw) == length and hashlib.sha256(raw).hexdigest() == digest
    assert hashlib.sha1(b'blob ' + str(length).encode() + b'\0' + raw).hexdigest() == blob
    module = types.ModuleType('agentic._awf314_baseline_' + name)
    module.__package__ = 'agentic'
    exec(compile(raw, '<pre-slice-' + name + '>', 'exec'), module.__dict__)
    return module


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.outer = Path(tempfile.gettempdir()) / ('awf314-config-' + uuid.uuid4().hex)
        self.outer.mkdir()
        self.addCleanup(shutil.rmtree, self.outer)
        self.root = self.outer / 'project'
        (self.root / '.agentic').mkdir(parents=True)
        self.config = load(ROOT / '.agentic/examples/PROJECT_CONFIG.yaml')
        self.workflow = definition()
        self.contracts = Contracts(ROOT / '.agentic/schemas')
        self.config[FIELD] = PATH
        self.write(PATH, b'Never expose private-fixture content.\r\n')
        self.save()

    def write(self, path, raw):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    def save(self):
        self.write('.agentic/PROJECT_CONFIG.yaml', canonical(self.config))
        self.write('.agentic/workflow.yaml', canonical(self.workflow))

    def inspect(self, module=configuration, rooted=True):
        return module.inspect_config(self.config, self.workflow, self.contracts,
                                     project_root=self.root if rooted else None)

    def assert_rejected(self):
        report = self.inspect()
        self.assertEqual('REJECTED', report['status'])
        self.assertTrue(any(item['path'] == '$.' + FIELD for item in report['unresolved']))
        text = json.dumps(report)
        for secret in (PATH, str(self.outer), 'private-fixture content', 'credential-marker'):
            self.assertNotIn(secret, text)
        return report

    def test_valid_proposal_checks_only_local_bytes_and_never_enrolls(self):
        before = deepcopy(self.config)
        with patch('agentic.coding_standards_policy.resolve_policy',
                   side_effect=AssertionError('Validation must not enroll or resolve authority')):
            report = self.inspect()
        self.assertEqual('ACCEPTED', report['status'])
        self.assertFalse(report['execution_authority'])
        self.assertEqual(before, self.config)
        self.assertEqual('ACCEPTED', self.inspect(rooted=False)['status'])

    def test_invalid_types_and_path_forms_are_sanitized(self):
        for value in (True, 12, [], {'credential-marker': 'secret'}, '', '/credential-marker',
                      '../credential-marker', 'a/../credential-marker', 'a\\credential-marker',
                      'https://user:credential-marker@example.invalid/style', '.agentic/rules.md',
                      'AGENTS.md', '.git/config', 'x' * 513, 'bad\0credential-marker'):
            with self.subTest(kind=type(value).__name__):
                self.config[FIELD] = value
                self.assert_rejected()

    def test_missing_directory_and_outside_project_are_rejected(self):
        for value in ('missing.md', 'private-fixture', '../outside.md', str(self.outer / 'outside.md')):
            self.config[FIELD] = value
            self.assert_rejected()

    def test_size_word_and_encoding_limits(self):
        for raw in (b'x' * 32769, b'x ' * 4001, b'', b'\xff', b'\0secret',
                    b'version https://git-lfs.github.com/spec/v1\n'):
            self.write(PATH, raw)
            self.assert_rejected()
        for raw in (b'x' * 32768, b'x ' * 4000):
            self.write(PATH, raw)
            self.assertEqual('ACCEPTED', self.inspect()['status'])

    def test_symlink_or_junction_ancestor_is_never_followed(self):
        outside = self.outer / 'outside'
        outside.mkdir()
        (outside / 'style.md').write_bytes(b'private-fixture content')
        link = self.root / 'linked'
        if os.name == 'nt':
            result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(outside)],
                                    capture_output=True, timeout=30)
            self.assertEqual(0, result.returncode, result.stderr)
        else:
            link.symlink_to(outside, target_is_directory=True)
        self.config[FIELD] = 'linked/style.md'
        with patch('agentic.coding_standards.inspect_blob',
                   side_effect=AssertionError('Linked content must not be read')):
            self.assert_rejected()

    def test_symlink_leaf_is_rejected(self):
        # Junctions cover native Windows without requiring symlink privileges;
        # the leaf no-follow refusal is exercised with the same safeio boundary.
        with patch('agentic.safeio.Tree.read', side_effect=ValidationError('credential-marker')):
            self.assert_rejected()

    def accepted(self, state):
        return AcceptedStandardsPolicy(accepted_state=state,
            standard=inspect_blob('accepted-private/style.md', '100644', b'Accepted private text.')
            if state is AcceptedState.ENABLED else None)

    def command(self, name, *, module=cli, accepted=None, human=False, failure=False, supplied=None,
                unavailable_modules=(), reader_error=None):
        self.save()
        args = ['--root', str(self.root), name]
        if name in ('status', 'doctor') and not human:
            args += ['--json']
        if supplied is not None:
            args += ['--config', str(supplied)]
        out, err = io.StringIO(), io.StringIO()
        status = {'line': 'AWF fixture', 'project_state': None, 'warnings': [],
                  'execution_authority': False, 'next_action': 'fixture'}
        with patch.object(module, 'verify_installed', return_value='f' * 64,
                          side_effect=ValidationError('Fixture integrity refusal') if failure else None), \
                patch.object(module, 'Contracts', return_value=self.contracts), \
                patch('agentic.operating_status.with_operating', side_effect=lambda r, c, o: o), \
                patch('agentic.providers.github_status.project_status', return_value=status), \
                patch('agentic.providers.github_status.render_status',
                      side_effect=lambda o: '\n'.join([o['line'], *o['warnings']])), \
                patch('agentic.jira_owner_visibility.jira_owner_warnings', return_value=[]), \
                patch('agentic.coding_standards_policy.resolve_policy',
                      return_value=accepted or self.accepted(AcceptedState.DISABLED),
                      side_effect=reader_error) as reader, \
                redirect_stdout(out), redirect_stderr(err):
            mask = (patch.dict(sys.modules, {name: None for name in unavailable_modules})
                    if unavailable_modules else nullcontext())
            with mask:
                code = module.main(args)
        return (code, out.getvalue(), err.getvalue()), reader

    def test_absent_outputs_survive_optional_component_failures(self):
        self.config.pop(FIELD)
        previous = baseline('cli')
        core, policy = 'agentic.coding_standards', 'agentic.coding_standards_policy'
        cases = [((core,), None), ((policy,), None), ((core, policy), None),
                 ((), ValidationError('credential-marker')),
                 ((), CodingStandardsError('CODING_STANDARDS_READ_FAILED', 'credential-marker'))]
        for missing, error in cases:
            for name in ('validate-config', 'verify-installation', 'doctor', 'status'):
                with self.subTest(missing=missing, error=type(error).__name__, name=name):
                    expected, _ = self.command(name, module=previous,
                        unavailable_modules=missing, reader_error=error)
                    actual, _ = self.command(name, unavailable_modules=missing, reader_error=error)
                    self.assertEqual(expected, actual)

    def test_unavailable_validator_rejects_proposal_without_leaking_exception(self):
        with patch.dict(sys.modules, {'agentic.coding_standards': None}):
            self.assert_rejected()

    def test_all_commands_distinguish_accepted_and_proposed_without_leaks(self):
        for state in (AcceptedState.ENABLED, AcceptedState.DISABLED, AcceptedState.UNOBSERVED):
            for name in ('validate-config', 'verify-installation', 'doctor', 'status'):
                for human in ((False, True) if name in ('doctor', 'status') else (False,)):
                    with self.subTest(state=state, name=name, human=human):
                        result, reader = self.command(name, accepted=self.accepted(state), human=human)
                        text = result[1] + result[2]
                        self.assertIn('CODING_STANDARDS_PROPOSED', text)
                        self.assertIn('CODING_STANDARDS_ACCEPTED_' + state.value, text)
                        self.assertIn('not authority', text)
                        for secret in (PATH, 'accepted-private', 'Accepted private text', 'private-fixture content'):
                            self.assertNotIn(secret, text)
                        reader.assert_called_once()
                        self.assertNotIn(FIELD, reader.call_args.args[1])

    def test_local_removal_does_not_hide_accepted_setting(self):
        self.config.pop(FIELD)
        for name in ('validate-config', 'verify-installation', 'doctor', 'status'):
            result, _ = self.command(name, accepted=self.accepted(AcceptedState.ENABLED))
            self.assertIn('CODING_STANDARDS_ACCEPTED_ENABLED', result[1] + result[2])
            self.assertNotIn('CODING_STANDARDS_PROPOSED', result[1] + result[2])

    def test_real_accepted_reader_keeps_default_bytes_independent_of_proposal(self):
        import test_awf314_coding_standards_policy as fixtures
        fixture = fixtures.ReaderTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config = deepcopy(self.config)
        fixture.run_git(fixture.root, 'remote', 'set-url', 'origin',
                        config['github']['host'] + '/' + config['github']['repository'] + '.git')
        fixture.write(fixtures.CONFIG, canonical(config))
        fixture.write(fixtures.WORKFLOW, canonical(self.workflow))
        fixture.write(PATH, b'Accepted private text.')
        fixture.commit()
        warnings = cli._coding_standards_warnings(fixture.root)
        self.assertIn('matches the accepted setting', json.dumps(warnings))
        config[FIELD] = '/credential-marker'
        fixture.write(fixtures.CONFIG, canonical(config))
        fixture.write(PATH, b'\xff')
        warnings = cli._coding_standards_warnings(fixture.root)
        text = json.dumps(warnings)
        self.assertIn('CODING_STANDARDS_ACCEPTED_ENABLED', text)
        self.assertIn('differs from the accepted setting', text)
        for secret in (PATH, 'credential-marker', 'Accepted private text', str(fixture.root)):
            self.assertNotIn(secret, text)
        config.pop(FIELD)
        fixture.write(fixtures.CONFIG, canonical(config))
        self.assertIn('CODING_STANDARDS_ACCEPTED_ENABLED',
                      json.dumps(cli._coding_standards_warnings(fixture.root)))

    def test_accepted_reader_errors_are_unobserved_and_sanitized(self):
        with patch('agentic.coding_standards_policy.resolve_policy',
                   side_effect=ValidationError('credential-marker: private-fixture content')):
            warnings = cli._coding_standards_warnings(self.root)
        text = json.dumps(warnings)
        self.assertIn('CODING_STANDARDS_ACCEPTED_UNOBSERVED', text)
        self.assertNotIn('credential-marker', text)
        self.assertNotIn('private-fixture content', text)

    def test_invalid_proposal_and_integrity_refusal_keep_sanitized_diagnostics(self):
        self.config[FIELD] = '/credential-marker'
        for name in ('validate-config', 'verify-installation', 'doctor', 'status'):
            result, _ = self.command(name, failure=True, accepted=self.accepted(AcceptedState.ENABLED))
            text = result[1] + result[2]
            self.assertIn('CODING_STANDARDS_PROPOSED', text)
            self.assertIn('CODING_STANDARDS_ACCEPTED_ENABLED', text)
            self.assertNotIn('credential-marker', text)

    def test_external_config_has_no_unrelated_accepted_policy_association(self):
        supplied = self.outer / 'supplied.json'
        supplied.write_bytes(canonical(self.config))
        result, reader = self.command('validate-config', supplied=supplied)
        reader.assert_not_called()
        self.assertIn('CODING_STANDARDS_ACCEPTED_UNOBSERVED', result[1] + result[2])

    def test_absent_and_null_outputs_are_byte_identical_to_pre_slice(self):
        previous_cli, previous_config = baseline('cli'), baseline('configuration')
        for null in (False, True):
            self.config.pop(FIELD, None)
            if null:
                self.config[FIELD] = None
            # Absence is the legacy byte contract; null has equivalent local semantics.
            if not null:
                self.assertEqual(self.inspect(previous_config), self.inspect())
            for name in ('validate-config', 'verify-installation', 'doctor', 'status'):
                for failure in ((False, True) if name in ('validate-config', 'verify-installation') else (False,)):
                    for human in ((False, True) if name in ('doctor', 'status') else (False,)):
                        with self.subTest(null=null, name=name, failure=failure, human=human):
                            expected, _ = self.command(name, module=previous_cli, human=human, failure=failure)
                            actual, _ = self.command(name, human=human, failure=failure)
                            self.assertEqual(expected, actual)


if __name__ == '__main__':
    unittest.main()
