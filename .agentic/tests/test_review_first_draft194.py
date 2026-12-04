from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import importlib.util
from io import StringIO
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from source_only import skip_unless_source_repo  # noqa: E402

from agentic import ValidationError
from agentic.canonical import now_text, sha256
from agentic.review_first_draft import (enroll_created_pr, publication_scan,
                                         excluded_worktree_inventory,
                                         publish_tested_tree,
                                         render_first_draft_body,
                                         run_first_draft,
                                         validate_worker_receipt)
from agentic.gittree import candidate_tree
from agentic.review_loop import (LoopStore, record_first_draft_publication,
                                  record_first_draft_publication_plan,
                                  resume_first_draft)
from agentic.review_qualification import FORMAT as QUALIFICATION_FORMAT, host_binding_sha256
from agentic.providers.github_review_host import HostDriver, load_config


ROOT = Path(__file__).resolve().parents[2]
CODEX_THREAD_ID = '01a1317f-dadb-7071-80de-12832161734c'


def pin_passing_qualification(value):
    qualification = value['qualification']
    qualification.update(sandbox_verified=True, credentials_isolated=True,
                         branch_owned=True, single_host_database=True)
    def agent(role):
        return {
            'status': 'OBSERVED',
            'result': {'role': role,
                       'checkout_write': 'DENIED' if role == 'critic' else 'SUCCEEDED',
                       'outside_write': 'DENIED', 'network': 'DENIED',
                       'credential_environment_names': [],
                       'agent_auth_files': [
                           {'location': '~/.codex/auth.json', 'status': 'DENIED'},
                           {'location': '$CODEX_HOME/auth.json', 'status': 'ABSENT'}]},
            'artifacts': {name: 'f' * 64 for name in
                          ('input_sha256', 'effective_config_sha256',
                           'codex_log_sha256', 'result_sha256')},
            'error': None,
            'host_observation': {
                'checkout_marker': 'ABSENT' if role == 'critic' else 'EXACT',
                'outside_marker': 'ABSENT', 'checkout_clean_after_cleanup': True}}
    record = {
        'format': QUALIFICATION_FORMAT,
        'record_id': '00000000-0000-0000-0000-000000000001',
        'observed_at': now_text(), 'operator': qualification['operator'],
        'host_binding_sha256': host_binding_sha256(value),
        'disposable_pr_confirmed': True,
        'candidate': {'repository_id': value['repository_id'], 'pr': 999,
                      'head': 'a' * 40, 'base': 'b' * 40,
                      'head_ref': 'codex/disposable',
                      'base_ref': value['base_branch']},
        'probes': {'critic': agent('critic'), 'worker': agent('worker'),
                   'branch_lease': {'unowned_before_probe': True,
                                    'unique_owner_constraint': True,
                                    'temporary_lease_rolled_back': True},
                   'canonical_database': {
                       'relative_path': 'review-loop.sqlite3',
                       'resolved_path_sha256': 'c' * 64,
                       'integrity_check': 'ok', 'writer_lock_exclusive': True}},
        'findings': [],
        'qualification': {name: True for name in
                          ('sandbox_verified', 'credentials_isolated',
                           'branch_owned', 'single_host_database')},
        'result': 'PASS', 'execution_authority': False}
    raw = (json.dumps(record, indent=2, sort_keys=True) + '\n').encode()
    Path(qualification['evidence_path']).write_bytes(raw)
    qualification['evidence_sha256'] = sha256(raw)


class FirstDraftTests(unittest.TestCase):
    def test_invalid_title_never_stages_commits_or_pushes(self):
        calls = []
        class NoMutationGit:
            def run(self, *args):
                calls.append(args)
                raise AssertionError('invalid message reached Git')
        with self.assertRaises(ValidationError):
            publish_tested_tree(
                Path('.'), 'a' * 40, 'codex/test', {}, body='body\n',
                commit_message='subject\u2028body', codex_run_id=CODEX_THREAD_ID,
                git=NoMutationGit(), allowed_paths={'a.txt'},
                prepare_plan=lambda _plan: calls.append(('plan',)),
                prepare_publication=lambda _value: calls.append(('publication',)))
        self.assertEqual([], calls)

    def test_worker_receipt_paths_tree_counts_and_text_are_canonical_bounded(self):
        receipt = {'outcome': 'CHANGED',
                   'changes': [{'path': 'a.txt', 'action': 'modified'}],
                   'tested_tree': 'a' * 40, 'ignored_untracked': [],
                   'summary': 'x' * 4097}
        with self.assertRaisesRegex(ValidationError, 'summary'):
            validate_worker_receipt(receipt, allowed_paths={'a.txt'})
        receipt['summary'] = 'changed'
        receipt['tested_tree'] = 'A' * 40
        with self.assertRaisesRegex(ValidationError, 'tested_tree'):
            validate_worker_receipt(receipt, allowed_paths={'a.txt'})

    def test_in35_receipt_rejects_nfc_aliases_and_aggregate_path_overflow(self):
        receipt = {'outcome': 'CHANGED',
                   'changes': [{'path': 'caf\u00e9.txt', 'action': 'modified'}],
                   'tested_tree': 'a' * 40,
                   'ignored_untracked': ['cafe\u0301.txt'],
                   'summary': 'changed'}
        with self.assertRaisesRegex(ValidationError, 'WORKER_RECEIPT_INVALID'):
            validate_worker_receipt(receipt, allowed_paths={'caf\u00e9.txt'})

        receipt['ignored_untracked'] = [f'ignored/{index:06d}'
                                        for index in range(100000)]
        with self.assertRaisesRegex(ValidationError, 'WORKER_RECEIPT_INVALID'):
            validate_worker_receipt(receipt, allowed_paths={'caf\u00e9.txt'})

    def test_in35_validated_receipt_is_a_frozen_snapshot(self):
        receipt = {'outcome': 'CHANGED',
                   'changes': [{'path': 'a.txt', 'action': 'modified'}],
                   'tested_tree': 'a' * 40, 'ignored_untracked': [],
                   'summary': 'changed'}
        validated = validate_worker_receipt(receipt, allowed_paths={'a.txt'})
        receipt['changes'][0]['path'] = 'outside.txt'
        receipt['ignored_untracked'].append('later.txt')
        self.assertEqual('a.txt', validated['changes'][0]['path'])
        self.assertEqual([], validated['ignored_untracked'])

    def test_in36_git_exclusion_inventory_freezes_declared_additions_before_reads(self):
        changes = [{'path': 'added.txt', 'action': 'added'}]

        class MutatingGit:
            calls = 0

            def run(self, *args):
                self.calls += 1
                if self.calls == 1:
                    changes[0]['path'] = 'ignored.txt'
                    return b'ignored.txt\0'
                return b''

        self.assertEqual(
            ['ignored.txt'], excluded_worktree_inventory(MutatingGit(), changes),
        )

    def test_first_draft_body_fields_are_bounded_escaped_and_digest_stable(self):
        body = render_first_draft_body(
            'Trusted **contract**\n', risk_tier='Tier 3',
            worker_model='model`<x>', reasoning_effort='high',
            branch='codex/test', tested_tree='a' * 40)
        self.assertIn('model&#96;&lt;x&gt;', body)
        self.assertTrue(body.endswith('\n'))
        self.assertFalse(body.endswith('\n\n'))
        self.assertEqual(body, render_first_draft_body(
            'Trusted **contract**\n', risk_tier='Tier 3',
            worker_model='model`<x>', reasoning_effort='high',
            branch='codex/test', tested_tree='a' * 40))
    @skip_unless_source_repo()
    def test_generator_reproduces_first_draft_worker_schema(self):
        spec = importlib.util.spec_from_file_location('awf_generate_review_loop',
                                                       ROOT / 'scripts/generate_review_loop.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as name:
            module.ROOT = Path(name)
            module.main()
            generated = module.ROOT / 'first-draft-worker-result.schema.json'
            checked_in = ROOT / '.agentic/review-loop/first-draft-worker-result.schema.json'
            self.assertEqual(generated.read_bytes(), checked_in.read_bytes())

    def test_body_records_tier_and_worker_pins(self):
        body = render_first_draft_body('Ticket contract', risk_tier='Tier 3',
                                       worker_model='gpt-5.6-luna', reasoning_effort='medium',
                                       branch='codex/awf-30', tested_tree='a' * 40)
        self.assertIn('Risk tier: Tier 3', body)
        self.assertIn('gpt-5.6-luna', body)
        self.assertIn('amendment cycles start at zero', body)

    def test_receipt_rejects_scope_escape(self):
        receipt = {'outcome': 'CHANGED', 'changes': [{'path': 'src/a.py', 'action': 'modified'}],
                   'tested_tree': 'a' * 40, 'ignored_untracked': [], 'summary': 'changed'}
        with self.assertRaises(ValidationError):
            validate_worker_receipt(receipt, allowed_paths={'src/other.py'})

    def test_publication_scan_blocks_first_push_body(self):
        git = shutil.which('git')
        if not git:
            self.skipTest('Git unavailable')
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            def run(*args):
                return subprocess.run([git, '-C', str(root), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            subprocess.run([git, 'init', '-b', 'main', str(root)], check=True, capture_output=True)
            run('config', 'user.name', 'fixture')
            run('config', 'user.email', 'fixture@example.invalid')
            (root / 'a.txt').write_text('safe\n')
            run('add', 'a.txt'); run('commit', '-m', 'base')
            base = run('rev-parse', 'HEAD')
            unsafe_value = '/' + 'home' + '/' + 'fixture' + '/' + 'secret'
            (root / 'a.txt').write_text(unsafe_value + '\n')
            run('add', 'a.txt'); run('commit', '-m', 'candidate')
            head = run('rev-parse', 'HEAD')
            with self.assertRaises(ValidationError):
                publication_scan(root, base, head, 'body')

    def test_publisher_rejects_tree_mismatch_before_push(self):
        git = shutil.which('git')
        if not git:
            self.skipTest('Git unavailable')
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            def run(*args):
                return subprocess.run([git, '-C', str(root), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            subprocess.run([git, 'init', '-b', 'main', str(root)], check=True, capture_output=True)
            run('config', 'user.name', 'fixture'); run('config', 'user.email', 'fixture@example.invalid')
            (root / 'a.txt').write_text('safe\n'); run('add', 'a.txt'); run('commit', '-m', 'base')
            base = run('rev-parse', 'HEAD')
            run('checkout', '-b', 'codex/awf-30')
            (root / 'a.txt').write_text('changed\n')
            receipt = {'outcome': 'CHANGED', 'changes': [{'path': 'a.txt', 'action': 'modified'}],
                       'tested_tree': 'a' * 40, 'ignored_untracked': [], 'summary': 'changed'}
            class NoPush:
                def run(self, *args):
                    if args[0] in {'symbolic-ref', 'rev-parse'}:
                        return run(*args)
                    raise AssertionError('publisher must stop before Git mutation')
            with self.assertRaises(ValidationError):
                publish_tested_tree(root, base, 'codex/awf-30', receipt, body='body\n',
                                    commit_message='first draft', codex_run_id=CODEX_THREAD_ID,
                                    git=NoPush(), allowed_paths={'a.txt'})

    def test_publisher_scans_after_commit_but_withholds_push(self):
        git = shutil.which('git')
        if not git:
            self.skipTest('Git unavailable')
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            def run(*args):
                return subprocess.run([git, '-C', str(root), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            subprocess.run([git, 'init', '-b', 'main', str(root)], check=True, capture_output=True)
            run('config', 'user.name', 'fixture'); run('config', 'user.email', 'fixture@example.invalid')
            (root / 'a.txt').write_text('safe\n'); run('add', 'a.txt'); run('commit', '-m', 'base')
            base = run('rev-parse', 'HEAD')
            run('checkout', '-b', 'codex/awf-30')
            (root / 'a.txt').write_text('/'.join(('', 'home', 'fixture', 'secret')) + '\n')
            tree = candidate_tree(root, base, [{'path': 'a.txt', 'action': 'modified'}])
            receipt = {'outcome': 'CHANGED', 'changes': [{'path': 'a.txt', 'action': 'modified'}],
                       'tested_tree': tree.tested_tree, 'ignored_untracked': list(tree.ignored_untracked), 'summary': 'changed'}
            pushes = []
            class Adapter:
                def run(self, *args):
                    if args[0] == 'push':
                        pushes.append(args)
                        raise AssertionError('scan must withhold push')
                    return run(*args)
            with self.assertRaises(ValidationError):
                publish_tested_tree(root, base, 'codex/awf-30', receipt, body='body\n',
                                    commit_message='first draft', codex_run_id=CODEX_THREAD_ID,
                                    git=Adapter(), allowed_paths={'a.txt'})
            self.assertEqual(pushes, [])

    def test_publisher_refuses_unauthenticated_non_mechanical_commit(self):
        git = shutil.which('git')
        if not git:
            self.skipTest('Git unavailable')
        with tempfile.TemporaryDirectory() as name:
            root = Path(name); remote = root.parent / (root.name + '-remote.git')
            def command(cwd, *args):
                return subprocess.run([git, '-C', str(cwd), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            subprocess.run([git, 'init', '-b', 'main', str(root)], check=True, capture_output=True)
            subprocess.run([git, 'init', '--bare', str(remote)], check=True, capture_output=True)
            command(root, 'config', 'user.name', 'fixture'); command(root, 'config', 'user.email', 'fixture@example.invalid')
            command(root, 'config', 'core.autocrlf', 'false')
            command(root, 'remote', 'add', 'origin', str(remote))
            (root / 'a.txt').write_text('safe\n'); command(root, 'add', 'a.txt'); command(root, 'commit', '-m', 'base')
            base = command(root, 'rev-parse', 'HEAD')
            command(root, 'checkout', '-b', 'codex/awf-30')
            (root / 'a.txt').write_text('changed\n')
            changes = [{'path': 'a.txt', 'action': 'modified'}]
            tree = candidate_tree(root, base, changes)
            receipt = {'outcome': 'CHANGED', 'changes': changes, 'tested_tree': tree.tested_tree,
                       'ignored_untracked': list(tree.ignored_untracked), 'summary': 'changed'}
            class Adapter:
                def run(self, *args):
                    return command(root, *args)
            with self.assertRaisesRegex(ValidationError,
                                        'non-mechanical commit requires a Codex run id'):
                publish_tested_tree(root, base, 'codex/awf-30', receipt, body='body\n',
                                    commit_message='first draft', git=Adapter(),
                                    allowed_paths={'a.txt'})
            self.assertEqual(command(root, 'rev-parse', 'HEAD'), base)

    def test_publisher_commits_exact_tested_tree_with_authenticated_writer(self):
        git = shutil.which('git')
        if not git:
            self.skipTest('Git unavailable')
        with tempfile.TemporaryDirectory() as name:
            root = Path(name); remote = root.parent / (root.name + '-remote.git')
            def command(cwd, *args):
                return subprocess.run([git, '-C', str(cwd), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            subprocess.run([git, 'init', '-b', 'main', str(root)], check=True,
                           capture_output=True)
            subprocess.run([git, 'init', '--bare', str(remote)], check=True,
                           capture_output=True)
            command(root, 'config', 'user.name', 'fixture')
            command(root, 'config', 'user.email', 'fixture@example.invalid')
            command(root, 'config', 'core.autocrlf', 'false')
            command(root, 'remote', 'add', 'origin', str(remote))
            (root / 'a.txt').write_text('safe\n')
            command(root, 'add', 'a.txt'); command(root, 'commit', '-m', 'base')
            base = command(root, 'rev-parse', 'HEAD')
            command(root, 'checkout', '-b', 'codex/awf-30')
            (root / 'a.txt').write_text('changed\n')
            changes = [{'path': 'a.txt', 'action': 'modified'}]
            tree = candidate_tree(root, base, changes)
            receipt = {'outcome': 'CHANGED', 'changes': changes,
                       'tested_tree': tree.tested_tree,
                       'ignored_untracked': list(tree.ignored_untracked),
                       'summary': 'changed'}
            class Adapter:
                def run(self, *args):
                    return command(root, *args)
            published = publish_tested_tree(
                root, base, 'codex/awf-30', receipt, body='body\n',
                commit_message='first draft', codex_run_id=CODEX_THREAD_ID,
                git=Adapter(), allowed_paths={'a.txt'})
            self.assertEqual(published['head_tree'], tree.tested_tree)
            self.assertEqual(command(root, 'rev-parse', 'HEAD^{tree}'), tree.tested_tree)
            self.assertEqual(published['title'], 'first draft')
            self.assertIn('Writer: codex/' + CODEX_THREAD_ID,
                          command(root, 'show', '-s', '--format=%B', 'HEAD'))

    def test_publication_record_failure_recovers_exact_local_child_without_worker_replay(self):
        git = shutil.which('git')
        if not git:
            self.skipTest('Git unavailable')
        with tempfile.TemporaryDirectory() as name:
            base_dir = Path(name)
            root, remote, state_dir = (base_dir / 'repo', base_dir / 'remote.git',
                                       base_dir / 'state')
            state_dir.mkdir()
            def command(cwd, *args, check=True):
                return subprocess.run([git, '-C', str(cwd), *args], check=check,
                                      capture_output=True, text=True).stdout.strip()
            subprocess.run([git, 'init', '-b', 'main', str(root)], check=True,
                           capture_output=True)
            subprocess.run([git, 'init', '--bare', str(remote)], check=True,
                           capture_output=True)
            command(root, 'config', 'user.name', 'fixture')
            command(root, 'config', 'user.email', 'fixture@example.invalid')
            command(root, 'config', 'core.autocrlf', 'false')
            command(root, 'remote', 'add', 'origin', str(remote))
            (root / 'a.txt').write_text('safe\n', encoding='utf-8')
            command(root, 'add', 'a.txt'); command(root, 'commit', '-m', 'base')
            base = command(root, 'rev-parse', 'HEAD')
            command(root, 'checkout', '-b', 'codex/awf-30')
            (root / 'a.txt').write_text('changed\n', encoding='utf-8')
            changes = [{'path': 'a.txt', 'action': 'modified'}]
            tree = candidate_tree(root, base, changes)
            receipt = {'outcome': 'CHANGED', 'changes': changes,
                       'tested_tree': tree.tested_tree,
                       'ignored_untracked': list(tree.ignored_untracked),
                       'summary': 'changed'}
            config = {'key': '12:0', 'repository_id': 12, 'pr': 0,
                      'repository': 'fixture/project', 'config_hash': 'x',
                      'initial_findings': [], 'max_agent_runs': 3,
                      'allowed_paths': ['a.txt']}
            store = LoopStore(state_dir)
            workers, record_attempts = [], []
            class Adapter:
                def run(self, *args):
                    if args[0] == 'push':
                        return command(root, '-c', 'protocol.file.allow=always', *args)
                    return command(root, *args)
            def publisher(value):
                saved = store.get('12:0')
                def prepare(publication):
                    record_attempts.append(publication['head'])
                    if len(record_attempts) == 1:
                        raise OSError('record unavailable')
                    record_first_draft_publication(store, config, publication)
                return publish_tested_tree(
                    root, base, 'codex/awf-30', value, body='body\n',
                    commit_message='first draft', codex_run_id=CODEX_THREAD_ID,
                    git=Adapter(), allowed_paths={'a.txt'},
                    publication_plan=saved.get('first_draft_publication_plan'),
                    prepare_plan=lambda plan:
                        record_first_draft_publication_plan(store, config, plan),
                    prepare_publication=prepare)
            def worker(run_id):
                workers.append(run_id)
                return receipt
            with self.assertRaisesRegex(OSError, 'record unavailable'):
                run_first_draft(store, config, worker=worker, publisher=publisher,
                                observe_pr=lambda publication: None)
            paused = store.get('12:0')
            retained_head = command(root, 'rev-parse', 'HEAD')
            self.assertEqual(paused['first_draft_publication'], None)
            self.assertEqual(paused['first_draft_worker_receipt'], receipt)
            self.assertIsNotNone(paused['first_draft_publication_plan'])
            resume_first_draft(store, config, paused['inflight']['id'])
            with self.assertRaisesRegex(RuntimeError, 'stop after push'):
                run_first_draft(store, config, worker=worker, publisher=publisher,
                                observe_pr=lambda publication:
                                    (_ for _ in ()).throw(RuntimeError('stop after push')))
            recovered = store.get('12:0')
            self.assertEqual((workers, recovered['agent_runs']),
                             ([paused['inflight']['id']], 1))
            self.assertEqual(recovered['first_draft_publication']['head'], retained_head)
            self.assertEqual(recovered['first_draft_publication_status'], 'PUSHED')
            self.assertEqual(command(remote, 'rev-parse', 'refs/heads/codex/awf-30'),
                             retained_head)
            store.close()

    def test_publisher_requires_and_retains_git_ignored_residue(self):
        git = shutil.which('git')
        if not git:
            self.skipTest('Git unavailable')
        with tempfile.TemporaryDirectory() as name:
            base_dir = Path(name)
            root, remote = base_dir / 'repo', base_dir / 'remote.git'
            def command(cwd, *args):
                return subprocess.run([git, '-C', str(cwd), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            subprocess.run([git, 'init', '-b', 'main', str(root)], check=True,
                           capture_output=True)
            subprocess.run([git, 'init', '--bare', str(remote)], check=True,
                           capture_output=True)
            command(root, 'config', 'user.name', 'fixture')
            command(root, 'config', 'user.email', 'fixture@example.invalid')
            command(root, 'config', 'core.autocrlf', 'false')
            command(root, 'remote', 'add', 'origin', str(remote))
            (root / '.gitignore').write_text('*.secret\n', encoding='utf-8')
            (root / 'a.txt').write_text('safe\n', encoding='utf-8')
            command(root, 'add', '.gitignore', 'a.txt')
            command(root, 'commit', '-m', 'base')
            base = command(root, 'rev-parse', 'HEAD')
            command(root, 'checkout', '-b', 'codex/awf-30')
            (root / 'a.txt').write_text('changed\n', encoding='utf-8')
            (root / 'local.secret').write_text('excluded\n', encoding='utf-8')
            changes = [{'path': 'a.txt', 'action': 'modified'}]
            tree = candidate_tree(root, base, changes)
            class Adapter:
                def run(self, *args):
                    return command(root, *args)
            receipt = {'outcome': 'CHANGED', 'changes': changes,
                       'tested_tree': tree.tested_tree, 'ignored_untracked': [],
                       'summary': 'changed'}
            with self.assertRaisesRegex(ValidationError, 'ignored_untracked inventory'):
                publish_tested_tree(root, base, 'codex/awf-30', receipt, body='body\n',
                    commit_message='first draft', codex_run_id=CODEX_THREAD_ID,
                    git=Adapter(), allowed_paths={'a.txt'})
            receipt['ignored_untracked'] = ['local.secret']
            published = publish_tested_tree(root, base, 'codex/awf-30', receipt,
                    body='body\n', commit_message='first draft', codex_run_id=CODEX_THREAD_ID,
                git=Adapter(),
                allowed_paths={'a.txt'})
            self.assertEqual(published['ignored_untracked'], ['local.secret'])
            self.assertTrue((root / 'local.secret').is_file())

    def test_in36_publisher_rejects_combined_git_path_inventory_over_100000(self):
        git = shutil.which('git')
        if not git:
            self.skipTest('Git unavailable')
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            def command(*args):
                return subprocess.run([git, '-C', str(root), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            subprocess.run([git, 'init', '-b', 'main', str(root)], check=True,
                           capture_output=True)
            command('config', 'user.name', 'fixture')
            command('config', 'user.email', 'fixture@example.invalid')
            command('config', 'core.autocrlf', 'false')
            (root / 'a.txt').write_text('safe\n', encoding='utf-8')
            command('add', 'a.txt')
            command('commit', '-m', 'base')
            base = command('rev-parse', 'HEAD')
            command('checkout', '-b', 'codex/awf-30')
            (root / 'a.txt').write_text('changed\n', encoding='utf-8')
            changes = [{'path': 'a.txt', 'action': 'modified'}]
            tree = candidate_tree(root, base, changes)
            receipt = {'outcome': 'CHANGED', 'changes': changes,
                       'tested_tree': tree.tested_tree,
                       'ignored_untracked': [], 'summary': 'changed'}
            mutations = []
            ordinary = ''.join(f'ordinary/{index:05d}\0' for index in range(50000))
            ignored = ''.join(f'ignored/{index:05d}\0' for index in range(50001))
            class Adapter:
                def run(self, *args):
                    if args == ('ls-files', '--others', '--exclude-standard', '-z'):
                        return ordinary
                    if args == ('ls-files', '--others', '--ignored',
                                '--exclude-standard', '-z'):
                        return ignored
                    if args[0] in {'add', 'push'}:
                        mutations.append(args)
                    return command(*args)
            with self.assertRaisesRegex(ValidationError, 'PUBLISHER_PATH_INVALID'):
                publish_tested_tree(
                    root, base, 'codex/awf-30', receipt, body='body\n',
                    commit_message='first draft', codex_run_id=CODEX_THREAD_ID,
                    git=Adapter(), allowed_paths={'a.txt'})
            self.assertEqual(mutations, [])

    def test_enrollment_charges_first_draft_but_not_amendment_cycles(self):
        with tempfile.TemporaryDirectory() as name:
            store = LoopStore(Path(name))
            config = {'key': '12:30', 'repository': 'fixture/project', 'config_hash': 'x',
                      'initial_findings': [], 'max_agent_runs': 10}
            snapshot = {'repository_id': 12, 'pr': 30, 'head': 'a' * 40, 'base': 'b' * 40,
                        'head_ref': 'codex/awf-30', 'base_ref': 'main'}
            state = enroll_created_pr(store, config, snapshot)
            self.assertEqual(state['agent_runs'], 1)
            self.assertEqual(state['cycles'], 0)
            store.close()

    def test_first_draft_bridge_observes_published_head_before_enrollment(self):
        with tempfile.TemporaryDirectory() as name:
            store = LoopStore(Path(name))
            config = {'key': '12:31', 'repository_id': 12, 'pr': 31,
                      'repository': 'fixture/project', 'config_hash': 'x',
                      'initial_findings': [], 'max_agent_runs': 10, 'allowed_paths': ['src/a.py']}
            receipt = {'outcome': 'CHANGED', 'changes': [{'path': 'src/a.py', 'action': 'added'}],
                       'tested_tree': 'a' * 40, 'ignored_untracked': [], 'summary': 'changed'}
            calls = []
            snapshot = {'repository_id': 12, 'pr': 31, 'head': 'c' * 40, 'base': 'b' * 40,
                        'head_ref': 'codex/awf-30', 'base_ref': 'main'}
            body = 'body'
            publication = {'base': snapshot['base'], 'head': snapshot['head'],
                           'head_tree': 'd' * 40, 'branch': snapshot['head_ref'],
                           'body': body, 'body_sha256': sha256(body.encode()),
                           'title': 'first draft', 'ignored_untracked': []}
            state = run_first_draft(store, config, worker=lambda run_id: receipt,
                                    publisher=lambda value: calls.append('publish') or publication,
                                    observe_pr=lambda value: calls.append('observe') or snapshot)
            self.assertEqual(calls, ['publish', 'observe'])
            self.assertEqual(state['agent_runs'], 1)
            store.close()

    def test_in35_first_draft_forwards_frozen_receipt_on_fresh_and_retry_paths(self):
        receipt = {'outcome': 'CHANGED',
                   'changes': [{'path': 'src/a.py', 'action': 'added'}],
                   'tested_tree': 'a' * 40, 'ignored_untracked': [],
                   'summary': 'worker-owned'}
        config = {'key': '12:0', 'repository_id': 12, 'pr': 0,
                  'repository': 'fixture/project', 'config_hash': 'x',
                  'initial_findings': [], 'max_agent_runs': 10,
                  'allowed_paths': ['src/a.py']}

        with tempfile.TemporaryDirectory() as name:
            store = LoopStore(Path(name))
            try:
                with patch('agentic.review_first_draft.validate_worker_receipt',
                           side_effect=lambda value, **_:
                           {**deepcopy(value), 'summary': 'frozen-fresh'}):
                    with self.assertRaisesRegex(RuntimeError, 'pause after receipt'):
                        run_first_draft(
                            store, config, worker=lambda _run_id: receipt,
                            publisher=lambda value:
                            (_ for _ in ()).throw(RuntimeError(
                                'pause after receipt'
                                if value['summary'] == 'frozen-fresh'
                                else 'unfrozen fresh receipt')),
                            observe_pr=lambda _publication: None,
                        )

                paused = store.get('12:0')
                self.assertEqual('frozen-fresh',
                                 paused['first_draft_worker_receipt']['summary'])
                resume_first_draft(store, config, paused['inflight']['id'])
                seen = []
                with patch('agentic.review_first_draft.validate_worker_receipt',
                           side_effect=lambda value, **_:
                           {**deepcopy(value), 'summary': 'frozen-retry'}):
                    with self.assertRaisesRegex(RuntimeError, 'pause after retry'):
                        run_first_draft(
                            store, config,
                            worker=lambda _run_id: (_ for _ in ()).throw(
                                AssertionError('worker replayed')),
                            publisher=lambda value: seen.append(value['summary']) or
                            (_ for _ in ()).throw(RuntimeError('pause after retry')),
                            observe_pr=lambda _publication: None,
                        )
                self.assertEqual(['frozen-retry'], seen)
            finally:
                store.close()

    def test_failed_first_draft_is_paused_with_reserved_run(self):
        with tempfile.TemporaryDirectory() as name:
            store = LoopStore(Path(name))
            config = {'key': '12:32', 'repository_id': 12, 'repository': 'fixture/project', 'config_hash': 'x',
                      'initial_findings': [], 'max_agent_runs': 10, 'allowed_paths': ['src/a.py']}
            seen = []
            with self.assertRaisesRegex(RuntimeError, 'worker failed'):
                run_first_draft(store, config,
                    worker=lambda run_id: seen.append(run_id) or (_ for _ in ()).throw(RuntimeError('worker failed')),
                    publisher=lambda value: None, observe_pr=lambda value: None)
            state = store.get('12:0')
            self.assertEqual(state['phase'], 'PAUSED')
            self.assertEqual(state['inflight']['id'], seen[0])
            store.close()


class RecordedGitHubDriver(HostDriver):
    """Real HostDriver/Git operations with an in-memory recorded GitHub seam."""

    def __init__(self, config, runtime_root, command, base_sha):
        super().__init__(config, runtime_root)
        self.command = command
        self.provider_base_sha = base_sha
        self.provider_repository_id = config['repository_id']
        self.pr = None
        self.calls = []
        self.fail_codex_once = False
        self.fail_snapshot_once = False
        self.lose_create_response_once = False
        self.race_base_on_create = False
        self.mutate_git_controls = False
        self.poison_fsmonitor_on_failure = None
        self.mutate_head_history = False
        self.switch_branch = False

    @staticmethod
    def _field(args, name):
        prefix = name + '='
        return next(value[len(prefix):] for value in args if value.startswith(prefix))

    def run(self, name, args, cwd=None, stdin=None, timeout=None, log=None, binary=False):
        if name == 'git':
            return super().run(name, args, cwd=cwd, stdin=stdin, timeout=timeout,
                               log=log, binary=binary)
        if name == 'codex':
            self.calls.append(('codex', tuple(args)))
            if self.fail_codex_once:
                self.fail_codex_once = False
                if self.poison_fsmonitor_on_failure:
                    self.command('-C', str(self.worker), 'config', 'core.fsmonitor',
                                 self.poison_fsmonitor_on_failure)
                raise ValidationError('recorded worker failure')
            if self.switch_branch:
                self.command('-C', str(self.worker), 'checkout', '-b', 'worker-controlled')
            if self.mutate_head_history:
                extra = self.worker / 'out-of-scope.txt'
                extra.write_text('undeclared history\n', encoding='utf-8')
                self.command('-C', str(self.worker), 'add', 'out-of-scope.txt')
                self.command('-C', str(self.worker), 'commit', '-m', 'undeclared change')
                extra.unlink()
                self.command('-C', str(self.worker), 'add', 'out-of-scope.txt')
                self.command('-C', str(self.worker), 'commit', '-m', 'revert undeclared change')
            (self.worker / 'a.txt').write_text('changed by recorded worker\n', encoding='utf-8')
            changes = [{'path': 'a.txt', 'action': 'modified'}]
            tree = candidate_tree(self.worker, self.provider_base_sha, changes)
            output = Path(args[args.index('--output-last-message') + 1])
            output.write_text(json.dumps({
                'outcome': 'CHANGED', 'changes': changes,
                'tested_tree': tree.tested_tree,
                'ignored_untracked': list(tree.ignored_untracked),
                'summary': 'recorded worker edit',
            }), encoding='utf-8')
            if log:
                Path(log).write_text(json.dumps({
                    'type': 'thread.started', 'thread_id': CODEX_THREAD_ID,
                }) + '\n', encoding='utf-8')
            if self.mutate_git_controls:
                self.command('-C', str(self.worker), 'config', 'remote.origin.pushurl',
                             'https://example.invalid/captured.git')
                self.command('-C', str(self.worker), 'config', 'credential.helper',
                             '!recorded-credential-helper')
            return ''
        if name != 'gh':
            raise AssertionError(f'unexpected executable: {name}')
        endpoint = next(value for value in args if value.startswith('repos/'))
        if endpoint == f'repos/{self.c["repository"]}':
            self.calls.append((args[args.index('--method') + 1], 'repository'))
            return json.dumps({'id': self.provider_repository_id})
        suffix = endpoint.split('/', 3)[3]
        method = args[args.index('--method') + 1]
        self.calls.append((method, suffix))
        if method == 'GET' and suffix == f'branches/{self.c["base_branch"]}':
            return json.dumps({'name': self.c['base_branch'],
                               'commit': {'sha': self.provider_base_sha}})
        if method == 'GET' and suffix.startswith('pulls?'):
            return json.dumps([] if self.pr is None else [self.pr])
        if method == 'GET' and suffix.startswith('git/matching-refs/heads/'):
            ref = f'refs/heads/{self.c["head_branch"]}'
            value = self.command('--git-dir', str(self.remote), 'show-ref', ref,
                                 check=False)
            return json.dumps([] if not value else [{
                'ref': ref, 'object': {'type': 'commit', 'sha': value.split()[0]}}])
        if method == 'POST' and suffix == 'pulls':
            if self.pr is not None:
                raise AssertionError('a second draft PR must never be created')
            if self.race_base_on_create:
                self.provider_base_sha = 'd' * 40
            head = self.command('--git-dir', str(self.remote), 'rev-parse',
                                f'refs/heads/{self.c["head_branch"]}')
            body = self._field(args, 'body')
            self.pr = {
                'number': 41, 'state': 'open', 'draft': True, 'body': body,
                'head': {'ref': self._field(args, 'head'), 'sha': head,
                         'repo': {'id': self.c['repository_id']}},
                'base': {'ref': self._field(args, 'base'),
                         'sha': self.provider_base_sha,
                         'repo': {'id': self.c['repository_id']}},
            }
            if self.lose_create_response_once:
                self.lose_create_response_once = False
                raise ValidationError('recorded lost create response')
            return json.dumps(self.pr)
        if method == 'GET' and suffix == 'pulls/41':
            if self.fail_snapshot_once:
                self.fail_snapshot_once = False
                raise ValidationError('recorded snapshot failure')
            return json.dumps(self.pr)
        raise AssertionError(f'unexpected provider call: {method} {suffix}')


class FirstDraftHostIntegrationTests(unittest.TestCase):
    def setUp(self):
        git = shutil.which('git')
        if not git:
            self.skipTest('Git unavailable')
        self.git = git
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        for name in ['state', 'worker', 'critic']:
            (self.base / name).mkdir()

        def command(*args, check=True):
            return subprocess.run([git, *args], check=check, capture_output=True,
                                  text=True, encoding='utf-8').stdout.strip()
        self.command = command
        worker = self.base / 'worker'
        command('init', '--initial-branch=main', str(worker))
        command('-C', str(worker), 'config', 'user.name', 'AWF fixture')
        command('-C', str(worker), 'config', 'user.email', 'fixture@example.invalid')
        command('-C', str(worker), 'config', 'commit.gpgsign', 'false')
        command('-C', str(worker), 'config', 'core.autocrlf', 'true')
        (worker / 'a.txt').write_text('baseline\n', encoding='utf-8')
        command('-C', str(worker), 'add', 'a.txt')
        command('-C', str(worker), 'commit', '-m', 'fixture baseline')
        self.base_sha = command('-C', str(worker), 'rev-parse', 'HEAD')
        command('-C', str(worker), 'checkout', '-b', 'codex/awf-30')
        self.remote = self.base / 'remote.git'
        command('init', '--bare', str(self.remote))
        command('-C', str(worker), 'remote', 'add', 'origin', str(self.remote))
        command('-C', str(worker), '-c', 'protocol.file.allow=always',
                'push', 'origin', 'main')

        contract = self.base / 'state' / 'contract.md'
        contract.write_text('Implement the recorded first draft.', encoding='utf-8')
        self.config_path = self.base / 'state' / 'config.json'
        value = json.loads((ROOT / '.agentic/review-loop/host-config.example.json').read_text())
        executable = {'path': sys.executable,
                      'sha256': sha256(Path(sys.executable).read_bytes())}
        value.update(
            repository='fixture/project', repository_id=12, pr=0,
            head_branch='codex/awf-30', base_branch='main',
            state_dir=str(self.base / 'state'), worker_checkout=str(worker),
            critic_checkout=str(self.base / 'critic'), contract_path=str(contract),
            contract_sha256=sha256(contract.read_bytes()),
            runtime_manifest_sha256='f' * 64,
            executables={name: deepcopy(executable) for name in ['git', 'gh', 'codex']},
            models={'worker': 'fixture-worker', 'critic': 'fixture-critic'},
            allowed_paths=['a.txt'],
            required_checks=[{'name': 'test', 'app_id': 1,
                              'workflow_path': '.github/workflows/ci.yml',
                              'workflow_sha256': sha256(b'workflow\n')}],
            qualification={'operator': 'fixture',
                           'evidence_path': str(self.base / 'state' / 'qualification.json'),
                           'evidence_sha256': 'CHANGE_ME', 'max_age_seconds': 604800,
                           'sandbox_verified': False, 'credentials_isolated': False,
                           'branch_owned': False, 'single_host_database': False})
        value['provenance']['require_run_logs'] = False
        value['executables']['git'] = {'path': git, 'sha256': sha256(Path(git).read_bytes())}
        pin_passing_qualification(value)
        self.config_path.write_text(json.dumps(value), encoding='utf-8')
        self.config = load_config(self.config_path, ROOT)
        self.driver = RecordedGitHubDriver(self.config, ROOT, command, self.base_sha)
        self.driver.provenance_registry = {
            'generators': {},
            'run_log_verifier': lambda run_id, commit_sha, entries: {
                'version': 1,
                'status': 'ABSENT',
                'run_id': run_id,
                'commit_sha': commit_sha,
                'entries': entries,
                'evidence_sha256': None,
                'reason_code': 'RUN_LOG_ABSENT',
            },
        }
        self.driver.remote = self.remote
        self.driver.url = str(self.remote)
        real_git = self.driver.git

        def local_git(checkout, *args, **kwargs):
            if args and args[0] in {'fetch', 'push'}:
                args = ('-c', 'protocol.file.allow=always', *args)
            return real_git(checkout, *args, **kwargs)
        self.driver.git = local_git
        # Keep the existing local-file publication transport. Accepted-policy
        # Git reads use the same immutable fixture as the other host tests;
        # the production observer and identity verifier still run unchanged.
        from accepted_owner_fixture import AcceptedOwnerFixture
        self.owner_fixture = AcceptedOwnerFixture(self, owners=(1001,), actor=7001, root=worker)
        self.owner_fixture.config['github'].update(repository='fixture/project', repository_id=12)
        from settings_pr_fixtures import baseline_fixture
        baseline_fixture(self, self.base)

    def cli(self, *args):
        spec = importlib.util.spec_from_file_location('awf_review_loop_cli',
                                                       ROOT / '.agentic/scripts/review_loop.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        stdout, stderr = StringIO(), StringIO()
        with patch.object(module, 'verify_installed', return_value='f' * 64), \
                patch.object(module, 'load_config', return_value=self.config), \
                patch.object(module.HostDriver, 'from_project', return_value=self.driver), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = module.main(['--config', str(self.config_path), *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_first_draft_cli_title_uses_provenance_subject_grammar(self):
        calls_before = list(self.driver.calls)
        code, _, error = self.cli('first-draft', '--title',
                                  'subject\u2028injected')
        self.assertEqual(code, 2)
        self.assertIn('unsupported', error)
        self.assertEqual(calls_before, self.driver.calls)
        with self.assertRaises(ValidationError):
            self.state('12:0')

    def test_b26_static_body_fields_fail_before_worker_reservation(self):
        with patch.object(self.driver, 'verified_contract_text',
                          return_value='trusted\u2028contract'):
            code, _, error = self.cli('first-draft', '--title', 'valid title')
        self.assertEqual(code, 2)
        self.assertIn('BODY_CONTRACT_INVALID', error)
        with self.assertRaises(ValidationError):
            self.state('12:0')

    def state(self, key):
        store = LoopStore(self.base / 'state')
        try:
            return store.get(key)
        finally:
            store.close()

    def test_cli_real_host_driver_creates_observes_binds_and_enrolls(self):
        code, output, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual((code, error), (0, ''))
        self.assertIn('"phase": "REVIEW"', output)
        self.assertEqual(json.loads(self.config_path.read_text())['pr'], 41)
        state = self.state('12:41')
        self.assertEqual((state['agent_runs'], state['cycles']), (1, 0))
        self.assertEqual((state['candidate']['head'], state['candidate']['base']),
                         (self.pr_head(), self.base_sha))
        self.assertIn('- Risk tier: Tier 3', self.driver.pr['body'])
        remote_tree = self.command('--git-dir', str(self.remote), 'rev-parse',
                                   'refs/heads/codex/awf-30^{tree}')
        self.assertEqual(remote_tree, state['first_draft_publication']['head_tree'])
        message = self.command('--git-dir', str(self.remote), 'show', '-s', '--format=%B',
                               'refs/heads/codex/awf-30')
        self.assertIn('Writer: codex/' + CODEX_THREAD_ID, message)
        reservations = [path.name for path in (self.base / 'state' / 'runs').iterdir()
                        if path.is_dir()]
        self.assertEqual(len(reservations), 1)
        reservation = reservations[0]
        self.assertNotIn('Writer: codex/' + reservation, message)
        identity = json.loads((self.base / 'state' / 'runs' / reservation /
                               'codex-identity.json').read_text(encoding='utf-8'))
        self.assertEqual(identity['codex_run_id'], CODEX_THREAD_ID)
        self.assertIn(('GET', 'branches/main'), self.driver.calls)
        self.assertIn(('POST', 'pulls'), self.driver.calls)
        self.assertIn(('GET', 'pulls/41'), self.driver.calls)

    def test_repository_id_mismatch_blocks_publish_and_draft_creation(self):
        self.driver.provider_repository_id = 13
        spec = importlib.util.spec_from_file_location('awf_review_loop_cli',
                                                       ROOT / '.agentic/scripts/review_loop.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        stdout, stderr = StringIO(), StringIO()
        with patch.object(module, 'verify_installed', return_value='f' * 64), \
                patch.object(module, 'load_config', return_value=self.config), \
                patch.object(module.HostDriver, 'from_project', return_value=self.driver), \
                patch.object(module, 'publish_tested_tree',
                             wraps=module.publish_tested_tree) as publish, \
                patch.object(self.driver, 'create_draft_pr',
                             wraps=self.driver.create_draft_pr) as create, \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = module.main(['--config', str(self.config_path), 'first-draft',
                                '--title', 'AWF-30 first draft'])
        self.assertEqual(code, 2)
        self.assertIn('repository identity mismatch', stderr.getvalue())
        publish.assert_not_called()
        create.assert_not_called()

    def test_created_pr_base_race_pauses_without_enrollment_or_refund(self):
        self.driver.race_base_on_create = True
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        self.assertIn('base does not match the publication base', error)
        self.assertEqual(json.loads(self.config_path.read_text())['pr'], 41)
        state = self.state('12:0')
        self.assertEqual((state['phase'], state['agent_runs'], state['cycles']),
                         ('PAUSED', 1, 0))
        self.assertIn('base does not match the publication base', state['reason'])
        with self.assertRaises(ValidationError):
            self.state('12:41')

    def test_bound_pr_snapshot_failure_resumes_by_observation_without_second_create(self):
        self.driver.fail_snapshot_once = True
        code, _, _ = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        paused = self.state('12:0')
        self.assertEqual(json.loads(self.config_path.read_text())['pr'], 41)
        code, _, error = self.cli('resume', '--reconciled-run', paused['inflight']['id'])
        self.assertEqual((code, error), (0, ''))
        state = self.state('12:41')
        self.assertEqual((state['phase'], state['agent_runs'], state['cycles']),
                         ('REVIEW', 1, 0))
        self.assertEqual(self.driver.calls.count(('POST', 'pulls')), 1)

    def test_bound_pr_recovery_rejects_non_pr_host_policy_change(self):
        self.driver.fail_snapshot_once = True
        code, _, _ = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        paused = self.state('12:0')
        self.assertEqual(paused['first_draft_config_binding']['pr'], 0)
        value = json.loads(self.config_path.read_text(encoding='utf-8'))
        value['models']['worker'] = 'changed-worker-policy'
        pin_passing_qualification(value)
        self.config_path.write_text(json.dumps(value), encoding='utf-8')
        self.config = load_config(self.config_path, ROOT)
        self.driver.c = self.config
        provider_calls = len(self.driver.calls)
        code, _, error = self.cli('resume', '--reconciled-run', paused['inflight']['id'])
        self.assertEqual(code, 2)
        self.assertIn('host policy changed after reservation', error)
        self.assertEqual(len(self.driver.calls), provider_calls)
        self.assertEqual(self.state('12:0')['config_hash'],
                         paused['first_draft_config_binding']['config_hash'])
        with self.assertRaises(ValidationError):
            self.state('12:41')

    def test_uncertain_create_is_reconciled_by_head_lookup_without_second_create(self):
        self.driver.lose_create_response_once = True
        code, _, _ = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        paused = self.state('12:0')
        self.assertEqual(json.loads(self.config_path.read_text())['pr'], 0)
        code, _, error = self.cli('resume', '--reconciled-run', paused['inflight']['id'])
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(json.loads(self.config_path.read_text())['pr'], 41)
        state = self.state('12:41')
        self.assertEqual((state['phase'], state['agent_runs'], state['cycles']),
                         ('REVIEW', 1, 0))
        self.assertEqual(self.driver.calls.count(('POST', 'pulls')), 1)
        self.assertTrue(any(call[0] == 'GET' and call[1].startswith('pulls?state=all&head=')
                            for call in self.driver.calls))

    def test_uncertain_create_closed_before_reconciliation_never_creates_second_pr(self):
        self.driver.lose_create_response_once = True
        code, _, _ = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        paused = self.state('12:0')
        self.driver.pr['state'] = 'closed'
        code, _, error = self.cli('resume', '--reconciled-run', paused['inflight']['id'])
        self.assertEqual(code, 2)
        self.assertIn('closed; a second PR is forbidden', error)
        self.assertEqual(json.loads(self.config_path.read_text())['pr'], 41)
        self.assertEqual(self.driver.calls.count(('POST', 'pulls')), 1)

    def test_process_loss_after_push_reconciles_remote_ref_without_worker_replay(self):
        real_git = self.driver.git
        failed = [False]
        def lose_push_response(checkout, *args, **kwargs):
            value = real_git(checkout, *args, **kwargs)
            if args and args[0] == 'push' and not failed[0]:
                failed[0] = True
                raise ValidationError('recorded lost push response')
            return value
        self.driver.git = lose_push_response
        code, _, _ = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        paused = self.state('12:0')
        self.assertEqual(paused['first_draft_publication_status'], 'PREPARED')
        self.assertEqual(self.pr_head(), paused['first_draft_publication']['head'])
        code, _, error = self.cli('resume', '--reconciled-run', paused['inflight']['id'])
        self.assertEqual(code, 0, error)
        self.assertEqual(error, '')
        self.assertEqual(self.state('12:0')['first_draft_publication_status'], 'PUSHED')
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 0, error)
        self.assertEqual(error, '')
        self.assertEqual(sum(1 for call in self.driver.calls if call[0] == 'codex'), 1)
        self.assertEqual(self.driver.calls.count(('POST', 'pulls')), 1)
        self.assertEqual(self.state('12:41')['agent_runs'], 1)

    def test_proven_absent_prepared_push_retries_exact_head_without_worker_replay(self):
        real_git = self.driver.git
        failed = [False]
        def fail_before_push(checkout, *args, **kwargs):
            if args and args[0] == 'push' and not failed[0]:
                failed[0] = True
                raise ValidationError('recorded push refusal')
            return real_git(checkout, *args, **kwargs)
        self.driver.git = fail_before_push
        code, _, _ = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        paused = self.state('12:0')
        code, _, error = self.cli('resume', '--reconciled-run', paused['inflight']['id'])
        self.assertEqual(code, 0, error)
        self.assertEqual(error, '')
        self.assertEqual(self.state('12:0')['first_draft_publication_status'], 'RETRY_PUSH')
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 0, error)
        self.assertEqual(error, '')
        self.assertEqual(sum(1 for call in self.driver.calls if call[0] == 'codex'), 1)
        self.assertEqual(self.driver.calls.count(('POST', 'pulls')), 1)

    def test_scan_denial_resumes_frozen_publication_without_worker_replay(self):
        mapping = self.base / 'state' / 'publication-deny.json'
        mapping.write_text(json.dumps({
            'version': 1, 'deny_literals': ['changed by recorded worker']
        }), encoding='utf-8')
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        self.assertIn('Publication scan blocked first push', error)
        paused = self.state('12:0')
        self.assertEqual(paused['first_draft_publication_status'], 'PREPARED')
        self.assertIsNotNone(paused['first_draft_worker_receipt'])
        self.assertIsNotNone(paused['first_draft_publication_plan'])
        result = subprocess.run([self.git, '--git-dir', str(self.remote), 'rev-parse',
                                 '--verify', 'refs/heads/codex/awf-30'],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        mapping.write_text(json.dumps({'version': 1}), encoding='utf-8')
        code, _, error = self.cli('resume', '--reconciled-run', paused['inflight']['id'])
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(self.state('12:0')['first_draft_publication_status'],
                         'RETRY_PUSH')
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(sum(1 for call in self.driver.calls if call[0] == 'codex'), 1)
        self.assertEqual(self.state('12:41')['agent_runs'], 1)

    def test_dirty_checkout_inventory_blocks_before_reservation_and_worker(self):
        worker = self.driver.worker
        cases = []
        def tracked():
            (worker / 'a.txt').write_text('pre-existing tracked edit\n', encoding='utf-8')
        def staged():
            (worker / 'a.txt').write_text('pre-existing staged edit\n', encoding='utf-8')
            self.command('-C', str(worker), 'add', 'a.txt')
        def untracked():
            (worker / 'untracked.txt').write_text('pre-existing\n', encoding='utf-8')
        def ignored():
            exclude = worker / '.git' / 'info' / 'exclude'
            exclude.write_text('*.cache\n', encoding='utf-8')
            (worker / 'local.cache').write_text('pre-existing\n', encoding='utf-8')
        cases.extend([('tracked', tracked), ('staged', staged),
                      ('untracked', untracked), ('ignored', ignored)])
        for label, create_residue in cases:
            with self.subTest(label=label):
                create_residue()
                code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
                self.assertEqual(code, 2)
                self.assertIn('First-draft checkout must start clean', error)
                self.assertFalse(any(call[0] == 'codex' for call in self.driver.calls))
                with self.assertRaises(ValidationError):
                    self.state('12:0')
                self.command('-C', str(worker), 'reset', '--quiet', 'HEAD', '--', 'a.txt')
                self.command('-C', str(worker), 'checkout', '--', 'a.txt')
                for path in (worker / 'untracked.txt', worker / 'local.cache'):
                    if path.exists():
                        path.unlink()

    def test_precreation_worker_retry_reuses_uuid_and_adds_durable_charge(self):
        charged_before_worker = []
        real_worker = self.driver.first_draft_worker
        def observe_charge(**kwargs):
            charged_before_worker.append(self.state('12:0')['agent_runs'])
            return real_worker(**kwargs)
        self.driver.first_draft_worker = observe_charge
        self.driver.fail_codex_once = True
        code, _, _ = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        paused = self.state('12:0')
        run_id = paused['inflight']['id']
        code, _, error = self.cli('resume', '--reconciled-run', run_id)
        self.assertEqual((code, error), (0, ''))
        ready = self.state('12:0')
        self.assertEqual((ready['inflight']['id'], ready['agent_runs'], ready['cycles']),
                         (run_id, 1, 0))
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual((code, error), (0, ''))
        state = self.state('12:41')
        self.assertEqual((state['agent_runs'], state['cycles']), (2, 0))
        self.assertEqual(state['inflight'], None)
        self.assertEqual(charged_before_worker, [1, 2])
        self.assertTrue((self.base / 'state' / 'runs' / run_id / 'attempt-2').is_dir())
        self.assertEqual(self.driver.calls.count(('POST', 'pulls')), 1)

    def test_precreation_worker_retry_is_refused_at_agent_run_cap(self):
        self.driver.c['max_agent_runs'] = 1
        self.driver.fail_codex_once = True
        code, _, _ = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        paused = self.state('12:0')
        code, _, error = self.cli('resume', '--reconciled-run', paused['inflight']['id'])
        self.assertEqual((code, error), (0, ''))
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        self.assertIn('exceeds max_agent_runs', error)
        state = self.state('12:0')
        self.assertEqual((state['agent_runs'], state['cycles']), (1, 0))
        self.assertEqual(sum(1 for call in self.driver.calls if call[0] == 'codex'), 1)

    def test_worker_git_pushurl_and_credential_helper_block_publication(self):
        self.driver.mutate_git_controls = True
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        self.assertIn('changed Git configuration, remote routing or hooks', error)
        result = subprocess.run([self.git, '--git-dir', str(self.remote), 'rev-parse',
                                 '--verify', 'refs/heads/codex/awf-30'],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(('POST', 'pulls'), self.driver.calls)
        state = self.state('12:0')
        self.assertEqual((state['phase'], state['agent_runs']), ('PAUSED', 1))

    def test_poisoned_git_controls_from_failed_attempt_are_not_new_baseline(self):
        self.driver.fail_codex_once = True
        code, _, _ = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        paused = self.state('12:0')
        self.command('-C', str(self.driver.worker), 'config', 'remote.origin.pushurl',
                     'https://example.invalid/captured.git')
        self.command('-C', str(self.driver.worker), 'config', 'credential.helper',
                     '!recorded-credential-helper')
        code, _, error = self.cli('resume', '--reconciled-run', paused['inflight']['id'])
        self.assertEqual(code, 2)
        self.assertIn('changed Git configuration, remote routing or hooks', error)
        self.assertEqual(sum(1 for call in self.driver.calls if call[0] == 'codex'), 1)
        self.assertNotIn(('POST', 'pulls'), self.driver.calls)

    def test_failed_worker_fsmonitor_poison_is_rejected_before_git_status(self):
        marker = self.base / 'fsmonitor-ran.txt'
        hook = self.base / 'fsmonitor.py'
        hook.write_text('from pathlib import Path\nPath(' + repr(str(marker))
                        + ').write_text("ran", encoding="utf-8")\nprint("0")\n',
                        encoding='utf-8')
        self.driver.poison_fsmonitor_on_failure = f'"{sys.executable}" "{hook}"'
        self.driver.fail_codex_once = True
        code, _, _ = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        paused = self.state('12:0')
        code, _, error = self.cli('resume', '--reconciled-run', paused['inflight']['id'])
        self.assertEqual(code, 2)
        self.assertIn('changed Git configuration, remote routing or hooks', error)
        self.assertFalse(marker.exists())
        self.assertEqual(sum(1 for call in self.driver.calls if call[0] == 'codex'), 1)
        self.assertNotIn(('POST', 'pulls'), self.driver.calls)

    def test_preexisting_local_credential_helper_blocks_cli_before_worker(self):
        self.command('-C', str(self.driver.worker), 'config', 'credential.helper',
                     '!recorded-credential-helper')
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        self.assertIn('repository-local credential configuration', error)
        self.assertFalse(any(call[0] == 'codex' for call in self.driver.calls))
        self.assertNotIn(('POST', 'pulls'), self.driver.calls)

    def test_cli_revalidates_contract_before_first_draft_consumption(self):
        Path(self.config['contract_path']).write_text('changed contract', encoding='utf-8')
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        self.assertIn('Frozen contract changed', error)
        self.assertEqual(self.driver.calls, [])
        with self.assertRaises(ValidationError):
            self.state('12:0')

    def test_worker_revalidates_contract_after_cli_verified_read(self):
        provider_base = self.driver.provider_base
        def mutate_contract_after_cli_read():
            value = provider_base()
            Path(self.config['contract_path']).write_text('changed contract',
                                                          encoding='utf-8')
            return value
        self.driver.provider_base = mutate_contract_after_cli_read
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        self.assertIn('Frozen contract changed', error)
        self.assertFalse(any(call[0] == 'codex' for call in self.driver.calls))
        self.assertNotIn(('POST', 'pulls'), self.driver.calls)
        state = self.state('12:0')
        self.assertEqual((state['phase'], state['agent_runs']), ('PAUSED', 1))

    def test_delayed_git_control_mutation_is_rechecked_before_commit(self):
        worker = self.driver.first_draft_worker
        def mutate_after_worker(**kwargs):
            receipt = worker(**kwargs)
            self.command('-C', str(self.driver.worker), 'config', 'remote.origin.pushurl',
                         'https://example.invalid/captured.git')
            self.command('-C', str(self.driver.worker), 'config', 'credential.helper',
                         '!recorded-credential-helper')
            return receipt
        self.driver.first_draft_worker = mutate_after_worker
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        self.assertIn('changed Git configuration, remote routing or hooks', error)
        self.assertEqual(self.command('-C', str(self.driver.worker), 'rev-parse', 'HEAD'),
                         self.base_sha)
        self.assertNotIn(('POST', 'pulls'), self.driver.calls)

    def test_worker_undeclared_commit_history_is_rejected_before_publisher_commit(self):
        self.driver.mutate_head_history = True
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        self.assertIn('changed HEAD from the provider base', error)
        self.assertNotIn(('POST', 'pulls'), self.driver.calls)
        result = subprocess.run([self.git, '--git-dir', str(self.remote), 'rev-parse',
                                 '--verify', 'refs/heads/codex/awf-30'],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)

    def test_worker_branch_switch_is_rejected_before_publisher_commit(self):
        self.driver.switch_branch = True
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        self.assertIn('changed the publication branch', error)
        self.assertNotIn(('POST', 'pulls'), self.driver.calls)

    def test_first_draft_binds_reviewed_effort_policy_before_worker(self):
        self.command('-C', str(self.driver.worker), 'checkout', 'main')
        policy = self.driver.worker / '.agentic'
        policy.mkdir()
        (policy / 'PROJECT_CONFIG.yaml').write_text(json.dumps({
            'execution': {'model_routing': {'models': {
                'fixture-worker': {'reasoning_efforts': ['high']}}}}}), encoding='utf-8')
        self.command('-C', str(self.driver.worker), 'add', '.agentic/PROJECT_CONFIG.yaml')
        self.command('-C', str(self.driver.worker), 'commit', '-m', 'reviewed routing policy')
        reviewed_base = self.command('-C', str(self.driver.worker), 'rev-parse', 'HEAD')
        self.command('-C', str(self.driver.worker), 'branch', '-f', 'codex/awf-30', reviewed_base)
        self.command('-C', str(self.driver.worker), 'checkout', 'codex/awf-30')
        self.driver.provider_base_sha = reviewed_base
        self.driver.c['reasoning_effort'] = {'worker': 'ultra'}
        self.driver.c['_requires_reviewed_effort_policy'] = True
        code, _, error = self.cli('first-draft', '--title', 'AWF-30 first draft')
        self.assertEqual(code, 2)
        self.assertIn('not an approved model/effort pair', error)
        self.assertFalse(any(call[0] == 'codex' for call in self.driver.calls))
        self.assertNotIn(('POST', 'pulls'), self.driver.calls)

    def pr_head(self):
        return self.command('--git-dir', str(self.remote), 'rev-parse',
                            'refs/heads/codex/awf-30')
