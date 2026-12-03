"""Dormant accepted-reader regressions; observations confer no authority."""
from dataclasses import FrozenInstanceError
from contextlib import chdir
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_only  # noqa: E402,F401

from agentic import ValidationError, shared_owner_policy as accepted
from agentic.coding_standards import AcceptedState, Admission, CodingStandardsError
from agentic import coding_standards_policy as policy


RAW = b'Python rules\r\nKeep exact bytes.\r\n'
CONFIG = '.agentic/PROJECT_CONFIG.yaml'
WORKFLOW = '.agentic/workflow.yaml'
STANDARD = 'docs/code-style.md'
REF = 'refs/remotes/origin/main'


def config(path=STANDARD):
    return dict(project=dict(id='12345678-1234-4234-9234-123456789abc'),
                github=dict(host='https://github.com', repository='example/project',
                            repository_id=123, base_branch='main'),
                coding_standards_file=path)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        # Inherited permissions, including on hosts where mkdtemp is owner-only.
        self.temp = Path(tempfile.gettempdir()) / ('awf314-policy-' + uuid.uuid4().hex)
        self.temp.mkdir()
        self.addCleanup(self.cleanup)
        self.git = shutil.which('git')
        self.assertIsNotNone(self.git, 'Native Git is required for these regressions')
        self.root = self.temp / 'project'
        self.root.mkdir()
        self.run_git(self.root, 'init', '-q', '-b', 'main')
        self.run_git(self.root, 'config', 'user.name', 'Fixture')
        self.run_git(self.root, 'config', 'user.email', 'fixture@example.invalid')
        self.run_git(self.root, 'config', 'core.autocrlf', 'false')
        self.run_git(self.root, 'remote', 'add', 'origin', 'https://github.com/example/project.git')
        self.value = config()
        self.write(CONFIG, json.dumps(self.value).encode())
        self.write(WORKFLOW, b'{"version": "fixture"}\n')
        self.write('PROJECT_INSTRUCTIONS.md', b'Project instructions.\r\n')
        self.write(STANDARD, RAW)
        self.commit()

    def cleanup(self):
        # Git creates read-only objects on Windows. Clear only that file
        # attribute in this test's newly created directory; retain its ACLs.
        def retry(function, path, exception):
            error = exception[1]
            if not Path(path).resolve().is_relative_to(self.temp.resolve()):
                raise error
            if not isinstance(error, PermissionError):
                raise error
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            function(path)
        shutil.rmtree(self.temp, onerror=retry)

    def run_git(self, root, *args, input=None):
        result = subprocess.run([self.git, '-C', str(root), *args], input=input,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                check=False, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
        return result.stdout.strip()

    def write(self, path, raw):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    def commit(self, *, publish=True):
        self.run_git(self.root, 'add', '.')
        self.run_git(self.root, 'commit', '-qm', 'Fixture policy')
        commit = self.run_git(self.root, 'rev-parse', 'HEAD').decode()
        if publish:
            self.run_git(self.root, 'update-ref', REF, commit)
            self.run_git(self.root, 'symbolic-ref', 'refs/remotes/origin/HEAD', REF)
        return commit

    def resolve(self, value=None, root=None, **kwargs):
        return policy.resolve_policy(self.root if root is None else root,
                                     self.value if value is None else value, **kwargs)

    def refuse(self, code, **kwargs):
        with self.assertRaises(CodingStandardsError) as caught:
            self.resolve(**kwargs)
        self.assertEqual(caught.exception.code, 'CODING_STANDARDS_' + code)
        return caught.exception

    def test_reads_exact_accepted_bytes_and_pinned_policy(self):
        head = self.run_git(self.root, 'rev-parse', 'HEAD').decode()
        result = self.resolve()
        self.assertEqual(result.admission, Admission.REQUIRE_ACCEPTED)
        self.assertEqual(result.accepted_state, AcceptedState.ENABLED)
        self.assertEqual(result.default_branch_commit, head)
        self.assertEqual(result.default_branch_ref, REF)
        self.assertEqual(result.standard.raw, RAW)
        self.assertEqual(result.standard.content_sha256, hashlib.sha256(RAW).hexdigest())
        self.assertEqual(result.config_sha256, hashlib.sha256((self.root / CONFIG).read_bytes()).hexdigest())
        self.assertEqual(result.workflow_raw, (self.root / WORKFLOW).read_bytes())
        self.assertEqual(result.project_instructions_raw, b'Project instructions.\r\n')
        self.assertEqual(result.blob_oid, self.run_git(self.root, 'rev-parse', 'HEAD:' + STANDARD).decode())
        self.assertFalse(result.execution_authority)
        with self.assertRaises(FrozenInstanceError):
            result.admission = Admission.LEGACY

    def test_working_and_feature_bytes_never_replace_accepted_standard(self):
        self.write(STANDARD, b'Proposed different rules.')
        self.commit(publish=False)
        self.assertEqual(self.resolve().standard.raw, RAW)

    def test_proposed_only_enablement_is_legacy_until_accepted_merge(self):
        self.write(CONFIG, json.dumps(config(None)).encode())
        self.commit()
        result = self.resolve()
        self.assertEqual(result.admission, Admission.LEGACY)
        self.assertEqual(result.accepted_state, AcceptedState.DISABLED)
        self.assertIsNone(result.standard)

    def test_hidden_removal_and_path_change_use_accepted_standard(self):
        for proposal in (config(None), config('docs/new.md')):
            with self.subTest(proposal=proposal):
                self.assertEqual(self.resolve(value=proposal).standard.raw, RAW)

    def test_identity_matched_accepted_removal_clears_host_history(self):
        self.write(CONFIG, json.dumps(config(None)).encode())
        self.commit()
        self.assertEqual(self.resolve(previously_enabled=True).admission, Admission.LEGACY)

    def test_unreadable_default_branch_only_refuses_enabled_use(self):
        self.run_git(self.root, 'symbolic-ref', 'refs/remotes/origin/HEAD',
                     'refs/remotes/origin/missing')
        self.refuse('UNOBSERVED')
        result = self.resolve(value=config(None))
        self.assertEqual(result.admission, Admission.LEGACY_UNOBSERVED)
        self.assertEqual(result.accepted_state, AcceptedState.UNOBSERVED)
        self.refuse('UNOBSERVED', value=config(None), previously_enabled=True)

    def test_missing_ref_and_missing_config_are_not_accepted_disable(self):
        self.run_git(self.root, 'symbolic-ref', '--delete', 'refs/remotes/origin/HEAD')
        self.refuse('UNOBSERVED')
        self.assertEqual(self.resolve(value=config(None)).admission, Admission.LEGACY_UNOBSERVED)
        self.run_git(self.root, 'symbolic-ref', 'refs/remotes/origin/HEAD', REF)
        self.run_git(self.root, 'rm', CONFIG)
        self.commit()
        self.refuse('UNOBSERVED', value=config(None), previously_enabled=True)

    def test_expected_reader_failure_and_unexpected_failure_are_distinct(self):
        with patch.object(accepted, '_default_ref', side_effect=ValidationError('unavailable')):
            self.assertEqual(self.resolve(value=config(None)).admission, Admission.LEGACY_UNOBSERVED)
            self.refuse('UNOBSERVED')
        with patch.object(accepted, '_default_ref', side_effect=RuntimeError('private source text')):
            error = self.refuse('READ_FAILED', value=config(None))
            self.assertNotIn('private source text', str(error))
            self.assertIsNone(error.__cause__)
            self.assertIsNone(error.__context__)

    def test_missing_new_api_never_uses_old_reader(self):
        with patch.object(accepted, '_enclosing_checkouts', None), \
                patch.object(accepted, '_settings') as old:
            self.refuse('READER_UNAVAILABLE')
            self.assertEqual(self.resolve(value=config(None)).admission, Admission.LEGACY_UNOBSERVED)
            self.assertEqual(old.mock_calls, [])

    def test_final_missing_independent_context_keeps_null_legacy(self):
        with patch.object(accepted, 'independent_policy_read', None):
            for root in (None, self.root):
                self.assertEqual(policy.resolve_policy(root, config(None)).admission,
                                 Admission.LEGACY_UNOBSERVED)
            self.refuse('READER_UNAVAILABLE')
            self.refuse('READER_UNAVAILABLE', value=config(None), previously_enabled=True)

    def test_final_spaces_and_unicode_are_accepted(self):
        for path in ('Standards/rules with spaces.md', 'Standards/标准 é.md'):
            with self.subTest(path=path):
                self.write(path, RAW)
                value = config(path)
                self.write(CONFIG, json.dumps(value).encode())
                self.commit()
                result = self.resolve(value=value)
                self.assertEqual(result.standard.path, path)
                self.assertEqual(result.standard.raw, RAW)

    def test_final_oversize_is_refused_before_blob_bytes(self):
        self.write(STANDARD, b'x' * 32769)
        self.commit()
        oid = self.run_git(self.root, 'rev-parse', 'HEAD:' + STANDARD).decode()
        read = accepted._settings._git
        calls = []
        def observe(root, *args, **kwargs):
            calls.append(args)
            return read(root, *args, **kwargs)
        with patch.object(accepted._settings, '_git', side_effect=observe):
            self.refuse('TOO_LARGE')
        self.assertIn(('cat-file', '-s', oid), calls)
        self.assertNotIn(('cat-file', 'blob', oid), calls)

    def test_relative_root_resolves_once_before_git_reads(self):
        with chdir(self.temp):
            self.assertEqual(self.resolve(root=Path('project')).standard.raw, RAW)

    def test_linked_worktree_and_matching_backlink(self):
        linked = self.root / 'linked'
        self.run_git(self.root, 'worktree', 'add', '-qb', 'fixture-linked', str(linked))
        self.assertEqual(self.resolve(root=linked).standard.raw, RAW)
        admin = (linked / '.git').read_text().strip()[len('gitdir: '):]
        (Path(admin) / 'gitdir').write_text(str(self.root / '.git'), encoding='utf-8')
        self.refuse('SCOPE', root=linked)

    def test_subfolder_nested_and_bare_layouts_refuse_enabled_only(self):
        subfolder = self.root / 'subfolder'
        subfolder.mkdir()
        nested = self.root / 'nested'
        nested.mkdir()
        self.run_git(nested, 'init', '-q')
        bare = self.temp / 'bare.git'
        self.run_git(self.root, 'clone', '-q', '--bare', str(self.root), str(bare))
        for root in (subfolder, nested, bare):
            with self.subTest(layout=root.name):
                self.refuse('SCOPE', root=root)
                result = self.resolve(value=config(None), root=root)
                self.assertEqual(result.admission, Admission.LEGACY_UNOBSERVED)

    def test_missing_workflow_and_invalid_standard_refuse(self):
        self.run_git(self.root, 'rm', WORKFLOW)
        self.commit()
        self.refuse('UNOBSERVED')

    def test_missing_invalid_and_executable_standards_refuse(self):
        for raw, code in ((b'\x00private text', 'INVALID'),
                          (b'word ' * 4001, 'TOO_LARGE')):
            self.write(STANDARD, raw)
            self.commit()
            self.refuse(code)
        self.run_git(self.root, 'update-index', '--chmod=+x', STANDARD)
        self.run_git(self.root, 'commit', '-qm', 'Fixture executable')
        self.run_git(self.root, 'update-ref', REF, 'HEAD')
        self.refuse('NONREGULAR')
        self.run_git(self.root, 'rm', '-f', STANDARD)
        self.commit()
        self.refuse('MISSING')

    def test_damaged_accepted_config_keeps_legacy_but_cannot_clear_history(self):
        self.write(CONFIG, b'not: [valid private YAML')
        self.commit()
        self.assertEqual(self.resolve(value=config(None)).admission, Admission.LEGACY_UNOBSERVED)
        self.refuse('UNOBSERVED')
        self.refuse('UNOBSERVED', value=config(None), previously_enabled=True)

    def assert_unusable_accepted_yaml(self, path, raw):
        self.write(CONFIG, json.dumps(config(None)).encode())
        self.write(path, raw)
        self.commit()
        for proposal, history in ((config(None), False), (config(), False),
                                  (config(None), True)):
            with self.subTest(named=proposal['coding_standards_file'], history=history):
                if proposal['coding_standards_file'] is not None or history:
                    self.refuse('UNOBSERVED', value=proposal, previously_enabled=history)
                else:
                    result = self.resolve(value=proposal, previously_enabled=history)
                    self.assertEqual(result.admission, Admission.LEGACY_UNOBSERVED)
                    self.assertEqual(result.accepted_state, AcceptedState.UNOBSERVED)
                    self.assertIsNone(result.standard)
                    self.assertFalse(result.execution_authority)

    def test_accepted_config_sequence_key_is_unusable_policy(self):
        self.assert_unusable_accepted_yaml(CONFIG, b'? [a]\n: b\ncoding_standards_file: null\n')

    def test_accepted_config_invalid_timestamp_is_unusable_policy(self):
        self.assert_unusable_accepted_yaml(CONFIG, b'value: 2026-13-01\ncoding_standards_file: null\n')

    def test_accepted_config_invalid_integer_is_unusable_policy(self):
        self.assert_unusable_accepted_yaml(CONFIG, b'value: !!int invalid\ncoding_standards_file: null\n')

    def test_accepted_workflow_sequence_key_is_unusable_policy(self):
        self.assert_unusable_accepted_yaml(WORKFLOW, b'? [a]\n: b\n')

    def test_unexpected_parser_failures_still_refuse(self):
        self.write(CONFIG, json.dumps(config(None)).encode())
        self.commit()
        parse = policy.load_yaml
        for path in (CONFIG, WORKFLOW):
            raw = (self.root / path).read_bytes()
            def unexpected(data):
                if data == raw:
                    raise RuntimeError('private parser failure')
                return parse(data)
            for proposal, history in ((config(None), False), (config(), False),
                                      (config(None), True)):
                with self.subTest(path=path, named=proposal['coding_standards_file'], history=history), \
                        patch.object(policy, 'load_yaml', side_effect=unexpected):
                    error = self.refuse('READ_FAILED', value=proposal, previously_enabled=history)
                    self.assertNotIn('private', str(error))
                    self.assertIsNone(error.__context__)

    def test_parser_data_exception_types_outside_parser_still_refuse(self):
        for api in ('_default_ref', '_blob', '_origin_url'):
            for error in (TypeError, ValueError):
                with self.subTest(api=api, error=error), \
                        patch.object(accepted, api, side_effect=error('unexpected reader failure')):
                    self.refuse('READ_FAILED', value=config(None))

    def test_project_history_does_not_transfer_to_another_root(self):
        unrelated = self.temp / 'unrelated'
        unrelated.mkdir()
        self.assertEqual(self.resolve(root=unrelated, value=config(None)).admission,
                         Admission.LEGACY_UNOBSERVED)
        self.write(CONFIG, json.dumps(config(None)).encode())
        self.commit()
        proposal = config(None)
        proposal['project']['id'] = 'different-project'
        self.refuse('IDENTITY', value=proposal, previously_enabled=True)

    def test_real_submodule_root_is_not_a_linked_worktree(self):
        submodule = self.root / 'module'
        submodule.mkdir()
        # A submodule-style gitfile has no linked-worktree commondir/backlink.
        # No file transport or external remote is enabled to build the layout.
        admin = self.root / '.git/modules/fixture'
        admin.parent.mkdir()
        self.run_git(submodule, 'init', '-q', '--separate-git-dir', str(admin))
        self.refuse('SCOPE', root=submodule)
        self.assertEqual(self.resolve(root=submodule, value=config(None)).admission,
                         Admission.LEGACY_UNOBSERVED)

    def test_every_required_new_api_is_mandatory_for_enabled_use(self):
        for name in policy._READER_APIS:
            with self.subTest(api=name), patch.object(accepted, name, None):
                self.refuse('READER_UNAVAILABLE')

    def test_proposal_environment_exclusions_never_reach_policy_reads(self):
        value = config()
        value['execution'] = {'child_env_strip_extra': ['PATH', 'SYSTEMROOT']}
        self.write(CONFIG, b'Unreadable working proposal')
        self.assertEqual(self.resolve(value=value).standard.raw, RAW)

    def test_exact_spelling_and_ordinary_ancestors(self):
        original = accepted._git
        for replacement in (b'040000 tree ' + b'a' * 40 + b'\tDocs\n',
                            b'120000 blob ' + b'a' * 40 + b'\tdocs\n',
                            b'160000 commit ' + b'a' * 40 + b'\tdocs\n'):
            def read(root, *args, **kwargs):
                if args == ('ls-tree', '-z', self.head, '--', 'docs'):
                    return replacement.replace(b'\n', b'\0')
                return original(root, *args, **kwargs)
            self.head = self.run_git(self.root, 'rev-parse', 'HEAD').decode()
            with self.subTest(entry=replacement), patch.object(accepted, '_git', side_effect=read):
                self.refuse('NONREGULAR')

    def test_real_symlink_blob_is_refused_without_following(self):
        oid = self.run_git(self.root, 'hash-object', '-w', '--stdin', input=b'outside').decode()
        self.run_git(self.root, 'update-index', '--cacheinfo', '120000,' + oid + ',' + STANDARD)
        self.run_git(self.root, 'commit', '-qm', 'Fixture symlink')
        head = self.run_git(self.root, 'rev-parse', 'HEAD').decode()
        self.run_git(self.root, 'update-ref', REF, head)
        self.refuse('NONREGULAR')

    def test_origin_and_identity_changes_refuse(self):
        for key, changed in (('repository_id', 999), ('repository', 'other/project'),
                             ('base_branch', 'other')):
            value = config()
            value['github'][key] = changed
            with self.subTest(key=key):
                self.refuse('IDENTITY', value=value)
        self.run_git(self.root, 'remote', 'set-url', 'origin', 'https://github.com/other/project.git')
        self.refuse('IDENTITY')

    def test_ref_and_origin_races_refuse(self):
        origin = accepted._origin_url
        calls = []
        def changing(root):
            calls.append(root)
            return origin(root) if len(calls) == 1 else 'https://github.com/other/project.git'
        with patch.object(accepted, '_origin_url', side_effect=changing):
            self.refuse('CHANGED')
        default = accepted._default_ref
        calls.clear()
        def moving(root):
            calls.append(root)
            return default(root) if len(calls) == 1 else ('refs/remotes/origin/other', '')
        with patch.object(accepted, '_default_ref', side_effect=moving):
            self.refuse('CHANGED')

    def test_filters_and_replacements_cannot_change_bytes_or_execute(self):
        self.write('.gitattributes', b'*.md filter=fixture\n')
        self.commit()
        self.run_git(self.root, 'config', 'filter.fixture.required', 'true')
        self.run_git(self.root, 'config', 'filter.fixture.process', 'nonexistent-fixture-driver')
        original = self.run_git(self.root, 'rev-parse', 'HEAD:' + STANDARD).decode()
        replacement = self.run_git(self.root, 'hash-object', '-w', '--stdin', input=b'Forged rules').decode()
        self.run_git(self.root, 'replace', original, replacement)
        self.assertEqual(self.resolve().standard.raw, RAW)

    def test_planted_git_on_path_and_current_directory_never_runs(self):
        planted = self.root / Path(self.git).name
        shutil.copyfile(self.git, planted)
        marker = self.root / 'planted-executed'
        self.write('git.cmd', b'@echo planted>planted-executed\r\n')
        path = os.pathsep.join((str(self.root), '.', os.environ['PATH']))
        original_run = subprocess.run
        commands = []
        def observe(command, **kwargs):
            commands.append(command)
            self.assertNotEqual(Path(command[0]).resolve(), planted.resolve())
            return original_run(command, **kwargs)
        with chdir(self.root), patch.dict(os.environ, {'PATH': path}), \
                patch('subprocess.run', side_effect=observe):
            self.assertEqual(self.resolve().standard.raw, RAW)
        self.assertTrue(commands)
        self.assertFalse(marker.exists())

    def test_invoking_project_cannot_be_lost_through_library_link(self):
        with patch.object(accepted, '_invoked_projects', return_value=iter((self.temp / 'invoker',))):
            self.refuse('SCOPE')

    def test_hidden_removal_retains_actual_invoking_project(self):
        target = self.temp / 'linked-library-target'
        target.mkdir()
        with patch.object(accepted, '_invoked_projects', side_effect=lambda root: iter((self.root,))):
            self.refuse('SCOPE', root=target, value=config(None))

    def test_commit_moving_during_read_refuses(self):
        read = accepted._git
        calls = []
        def changing(root, *args, **kwargs):
            if args[:2] == ('rev-parse', '--verify'):
                calls.append(args)
                if len(calls) > 1:
                    return b'a' * 40 + b'\n'
            return read(root, *args, **kwargs)
        with patch.object(accepted, '_git', side_effect=changing):
            self.refuse('CHANGED')

    def test_blob_failure_sanitizes_contents(self):
        with patch.object(accepted, '_blob', side_effect=ValidationError('PRIVATE RULE BODY')):
            error = self.refuse('UNOBSERVED')
        self.assertNotIn('PRIVATE', str(error))
        self.assertIsNone(error.__context__)


class NoRootTests(unittest.TestCase):
    def test_import_creates_nothing(self):
        script = '''
import sys
sys.path.insert(0, sys.argv[1])
def guard(event, args):
    if event == 'open':
        mode, flags = args[1:3]
        if (isinstance(mode, str) and any(c in mode for c in 'wax+')) or flags & 0x703:
            raise AssertionError('import attempted write')
    if event in ('os.mkdir', 'os.remove', 'os.rename', 'os.rmdir', 'subprocess.Popen', 'socket.connect'):
        raise AssertionError(event)
sys.addaudithook(guard)
import agentic.coding_standards_policy
'''
        result = subprocess.run([sys.executable, '-B', '-c', script,
                                 str(Path(__file__).resolve().parents[1] / 'lib')],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '')

    def test_null_and_absent_without_root_or_history_do_zero_io(self):
        with patch.object(accepted, '_default_ref', side_effect=AssertionError('Git')), \
                patch('pathlib.Path.resolve', side_effect=AssertionError('filesystem')), \
                patch('builtins.open', side_effect=AssertionError('open')), \
                patch('subprocess.run', side_effect=AssertionError('process')):
            for value in ({}, {'coding_standards_file': None}):
                result = policy.resolve_policy(None, value)
                self.assertEqual(result.admission, Admission.LEGACY_UNOBSERVED)
                self.assertIsNone(result.standard)

    def test_named_file_or_host_history_without_root_refuses(self):
        for value, history in ((config(), False), (config(None), True)):
            with self.assertRaises(CodingStandardsError) as caught:
                policy.resolve_policy(None, value, previously_enabled=history)
            self.assertEqual(caught.exception.code, 'CODING_STANDARDS_UNOBSERVED')


if __name__ == '__main__':
    unittest.main()
