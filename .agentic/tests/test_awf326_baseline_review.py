"""Baseline admission is independent of candidate/ticket assertions."""
from copy import deepcopy
import ast
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from agentic import ValidationError
from agentic.canonical import canonical, sha256
from agentic import baseline_review as baseline

NOW = '2026-12-03T12:00:00Z'
COMMIT, TREE, BLOB = '1' * 40, '2' * 40, '3' * 40
CONFIG = {'project': {'id': '00000000-0000-0000-0000-000000000326'},
          'github': {'repository_id': 326, 'repository': 'example/project',
                     'host': 'https://github.com', 'base_branch': 'main', 'expected_actor_id': 9},
          'scope': {'baseline_owner_exclusions': [], 'generated_paths': []},
          'merge_gate': {'trusted_owner_ids': [7]},
          'validation': {'max_evidence_age_seconds': 1800}}


def git_read(root, *args, **kwargs):
    if args[0] == 'ls-tree':
        return b'100644 blob ' + BLOB.encode() + b'\tsrc/app.py\0'
    if args[0] == 'cat-file':
        return b'print("application")\n'
    if args[0] == 'merge-base':
        return b''
    return (TREE + '\n').encode()


class BaselineReviewTests(unittest.TestCase):
    def test_vendored_exclusion_requires_reviewed_path_or_glob(self):
        files = [{'path': 'vendor/tool.py', 'mode': '100644', 'object_sha': BLOB}]
        coverage = [{'path': 'vendor/tool.py', 'status': 'excluded',
                     'category': 'vendored', 'reason': 'Third party dependency'}]
        with self.assertRaisesRegex(ValidationError, 'Vendored exclusion'):
            baseline.reconcile(files, coverage, CONFIG)
        for pattern in ('vendor/tool.py', 'vendor/**'):
            config = deepcopy(CONFIG)
            config['scope']['vendored_paths'] = [pattern]
            self.assertEqual(1, baseline.reconcile(files, coverage, config)['excluded_count'])

    def test_project_owned_agentic_file_is_reviewable(self):
        self.assertFalse(baseline.managed('.agentic/project/tool.py'))
        files = [{'path': '.agentic/project/tool.py', 'mode': '100644', 'object_sha': BLOB}]
        coverage = [{'path': files[0]['path'], 'status': 'reviewed', 'category': None, 'reason': ''}]
        self.assertEqual(1, baseline.reconcile(files, coverage, CONFIG)['reviewed_count'])

    def test_pinned_installed_manifest_excludes_only_its_members(self):
        files = [{'path': p, 'mode': '100644', 'object_sha': BLOB}
                 for p in ('.agentic/installed-manifest.json', '.agentic/lib/tool.py', '.agentic/project/tool.py')]
        receipt = canonical({'immutable_files': {'.agentic/lib/tool.py': 'a' * 64}})
        with patch.object(baseline, '_git', return_value=receipt):
            members = baseline.installed_members(self.root, COMMIT, files)
        self.assertTrue(baseline.managed('.agentic/lib/tool.py', members))
        self.assertFalse(baseline.managed('.agentic/project/tool.py', members))
        coverage = [{'path': f['path'], 'status': 'excluded', 'category': 'generated',
                     'reason': baseline.MANAGED_REASON} for f in files[:2]]
        coverage.append({'path': files[2]['path'], 'status': 'reviewed', 'category': None, 'reason': ''})
        self.assertEqual(1, baseline.reconcile(files, coverage, CONFIG, managed_paths=members)['reviewed_count'])
        with patch.object(baseline, 'inventory', return_value=files), \
             patch.object(baseline, '_git', side_effect=lambda root, *args, **kw:
                receipt if args[0] == 'cat-file' else git_read(root, *args, **kw)):
            record = baseline.make_record(self.root, COMMIT, kind='baseline-review', now=NOW,
                coverage=coverage, findings=[], dispositions=[])
            self.assertEqual('ACCEPTED', self.gate(self.authorize(record)).require_worker(NOW)['status'])
            with self.assertRaises(ValidationError):
                baseline.make_record(self.root, COMMIT, kind='no-baseline-required', now=NOW)

    def test_real_review_host_has_authenticated_baseline_verifier(self):
        from agentic.providers.github_review_host import HostDriver
        self.assertTrue(callable(getattr(HostDriver, 'verify_baseline_owner_source', None)))

    def test_real_host_owner_authentication_on_tick_and_first_draft_paths(self):
        from agentic.providers.github_review_host import HostDriver
        from agentic.review_loop import tick
        import test_review_loop as fixtures
        _, functions = launch_inventory(Path(__file__).resolve().parents[2])
        callback = deepcopy(functions['.agentic/scripts/review_loop.py:main.worker'])
        factory = ast.parse('def factory(driver, git_controls):\n'
                            '    writer_reservation_id = writer_codex_run_id = None\n').body[0]
        factory.body.extend([callback, ast.Return(value=ast.Name(id='worker', ctx=ast.Load()))])
        module = ast.fix_missing_locations(ast.Module(body=[factory], type_ignores=[]))
        namespace = {'ROOT': self.root, 'now_text': lambda: NOW,
                     'require_development_dispatch': baseline.require_development_dispatch}
        exec(compile(module, '<shipped-worker-callback>', 'exec'), namespace)
        for path in ('tick', 'first-draft'):
            for kind in ('baseline-review', 'baseline-waiver'):
                for fault in (None, 'tampered', 'unauthenticated', 'edited', 'wrong_repository', 'unavailable'):
                    with self.subTest(path=path, kind=kind, fault=fault):
                        record = (self.review() if kind == 'baseline-review' else
                            baseline.make_record(self.root, COMMIT, kind=kind, now=NOW, reason='Owner waiver'))
                        value = self.authorize(record)
                        value['owner_source']['source_id'] = '17'
                        source = value['owner_source']
                        comment = {'id': 17, 'user': {'id': source['actor_id']},
                            'body': source['raw_body'], 'created_at': NOW, 'updated_at': NOW,
                            'html_url': 'https://github.com/example/project/pull/1#issuecomment-17'}
                        if fault == 'tampered':
                            value['record']['created_at'] = '2026-12-02T00:00:00Z'
                        elif fault == 'unauthenticated':
                            comment['user']['id'] = 99
                        elif fault == 'edited':
                            comment['updated_at'] = '2026-12-03T12:01:00Z'
                        host = HostDriver(dict(repository='example/project', repository_id=326,
                            worker_checkout=str(self.root), critic_checkout=str(self.root), state_dir=str(self.path.parent)), self.root)
                        def read(suffix, **kw):
                            if fault == 'unavailable':
                                raise ValidationError('Provider unavailable')
                            return {'id': 999 if fault == 'wrong_repository' else 326} if suffix == '' else deepcopy(comment)
                        host._provider_read = read
                        gate = self.gate(value, host.verify_baseline_owner_source)
                        with patch('agentic.canonical.now_text', return_value=NOW):
                            if path == 'first-draft':
                                calls = []
                                driver = SimpleNamespace(baseline_gate=gate,
                                    first_draft_worker=lambda **kw: calls.append(kw) or 'launched',
                                    codex_run_id=lambda run: run)
                                worker = namespace['factory'](driver, {})
                                if fault is None:
                                    self.assertEqual('launched', worker('run'))
                                    self.assertEqual(1, len(calls))
                                else:
                                    with self.assertRaisesRegex(ValidationError, 'BASELINE_REVIEW_REQUIRED'):
                                        worker('run')
                                    self.assertEqual([], calls)
                            else:
                                case = fixtures.CycleTests()
                                case.setUp()
                                try:
                                    state = case.store.get(case.config['key'])
                                    state.update(phase='AMEND')
                                    case.store.save(state)
                                    case.driver.root, case.driver.baseline_gate = self.root, gate
                                    with patch('agentic.review_loop.now_text', return_value=NOW):
                                        result = tick(case.store, case.config, case.driver)
                                    self.assertEqual('REVIEW' if fault is None else 'PAUSED', result['phase'])
                                    self.assertEqual(['worker'] if fault is None else [], [c[0] for c in case.driver.calls])
                                finally:
                                    case.doCleanups()

    def _assert_default_runner_baseline(self, kind, fault=None):
        import inspect
        import runpy
        import subprocess
        import test_reference_controller_adapter as fixtures
        with tempfile.TemporaryDirectory(prefix='awf326-adapter-') as directory:
            config = fixtures._base_config(Path(directory))
            config['codex']['worktree_root'] = str(self.root)
            config['github'].update(repository_id=326, expected_actor_id=9)
            config['jira']['enabled'] = False
            module = runpy.run_path(str(Path(__file__).resolve().parents[1]
                                        / 'adapters/reference_controller_adapter.py'))
            adapters = module['build_adapters'](config)
            dispatch = adapters['dispatch_ticket']
            runner = inspect.getclosurevars(dispatch).nonlocals['runner']
            self.assertIs(type(runner), module['_SubprocessRunner'])
            record = (self.review() if kind == 'baseline-review' else
                baseline.make_record(self.root, COMMIT, kind=kind, now=NOW, reason='Owner waiver'))
            value = self.authorize(record)
            value['owner_source']['source_id'] = '17'
            source = value['owner_source']
            comment = {'id': 17, 'user': {'id': 7}, 'body': source['raw_body'],
                'created_at': NOW, 'updated_at': NOW,
                'html_url': 'https://github.com/example/project/pull/1#issuecomment-17'}
            if fault == 'forged':
                source['actor_id'] = 8
            elif fault == 'unauthenticated':
                comment['user']['id'] = 99
            elif fault == 'boolean_actor':
                comment['user']['id'] = True
            elif fault == 'edited':
                comment['updated_at'] = '2026-12-03T12:01:00Z'
            elif fault == 'body':
                comment['body'] += ' extra'
            elif fault == 'comment_id':
                comment['id'] = 18
            elif fault == 'created_at':
                comment['created_at'] = '2026-12-03T11:59:00Z'
            elif fault == 'foreign_url':
                comment['html_url'] = 'https://github.com/foreign/project/pull/1#issuecomment-17'
            elif fault == 'source_id':
                source['source_id'] = '../17'
            calls = []
            def transport(argv, **kwargs):
                calls.append(list(argv))
                self.assertEqual([config['github']['executable']['path'], 'api',
                    '--hostname', 'github.com', '--method', 'GET'], list(argv[:-1]))
                self.assertIn(argv[-1], ('repos/example/project', 'repos/example/project/issues/comments/17'))
                self.assertFalse(kwargs['shell'])
                self.assertEqual(20, kwargs['timeout'])
                self.assertIs(kwargs['stdin'], subprocess.DEVNULL)
                if fault == 'unavailable':
                    raise OSError('Provider unavailable')
                if fault == 'timeout':
                    raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
                if argv[-1] == 'repos/example/project':
                    data = {'id': 999 if fault == 'wrong_repository' else 326}
                else:
                    data = comment
                raw = json.dumps(data).encode('utf-8')
                if fault == 'oversize':
                    raw = b'x' * (module['MAX_OUTPUT'] + 1)
                elif fault == 'invalid_json':
                    raw = b'{'
                elif fault == 'invalid_utf8':
                    raw = b'\xff'
                return SimpleNamespace(returncode=1 if fault == 'nonzero' else 0,
                                       stdout=raw, stderr=b'')
            gate = self.gate(value, dispatch.verify_baseline_owner_source)
            with patch.dict(runner.run_baseline.__globals__, _capture_baseline=transport), \
                 patch('agentic.canonical.now_text', return_value=NOW):
                if fault is None:
                    expected = 'ACCEPTED' if kind == 'baseline-review' else 'WAIVED'
                    self.assertEqual(expected, gate.require_worker(NOW)['status'])
                    self.assertEqual(expected, baseline.require_development_dispatch(gate, self.root, NOW)['status'])
                    self.assertEqual(['repos/example/project', 'repos/example/project/issues/comments/17'] * 2,
                                     [argv[-1] for argv in calls])
                else:
                    self.assertEqual('BLOCKED', gate.status(NOW)['status'])
                    with self.assertRaisesRegex(ValidationError, 'BASELINE_REVIEW_REQUIRED'):
                        gate.require_worker(NOW)
                    with self.assertRaisesRegex(ValidationError, 'BASELINE_REVIEW_REQUIRED'):
                        baseline.require_development_dispatch(gate, self.root, NOW)
            if fault in ('forged', 'source_id'):
                self.assertEqual([], calls)
            else:
                self.assertTrue(calls)

    def test_default_runner_accepts_review_and_waiver(self):
        for kind in ('baseline-review', 'baseline-waiver'):
            with self.subTest(kind=kind):
                self._assert_default_runner_baseline(kind)

    def test_default_runner_rejects_forged_or_unverifiable_acceptance(self):
        for kind in ('baseline-review', 'baseline-waiver'):
            for fault in ('forged', 'unauthenticated', 'boolean_actor', 'edited', 'body',
                          'comment_id', 'created_at', 'foreign_url', 'source_id',
                          'wrong_repository', 'unavailable', 'timeout', 'oversize',
                          'invalid_json', 'invalid_utf8', 'nonzero'):
                with self.subTest(kind=kind, fault=fault):
                    self._assert_default_runner_baseline(kind, fault)

    def test_default_runner_bounds_capture_with_real_child(self):
        import inspect
        import runpy
        import subprocess
        import test_reference_controller_adapter as fixtures
        adapter_root = self.path.parent / 'adapter'
        adapter_root.mkdir()
        config = fixtures._base_config(adapter_root)
        config['codex']['worktree_root'] = str(self.root)
        config['github'].update(repository_id=326, expected_actor_id=9)
        config['jira']['enabled'] = False
        module = runpy.run_path(str(Path(__file__).resolve().parents[1]
                                    / 'adapters/reference_controller_adapter.py'))
        dispatch = module['build_adapters'](config)['dispatch_ticket']
        runner = inspect.getclosurevars(dispatch).nonlocals['runner']
        self.assertIs(type(runner), module['_SubprocessRunner'])
        value = self.authorize(self.review())
        value['owner_source']['source_id'] = '17'
        gate = self.gate(value, dispatch.verify_baseline_owner_source)
        processes, reads, retained = [], [], []
        original = subprocess.Popen
        class ObservedPipe:
            def __init__(self, stream):
                self.stream = stream
            def read(self, size=-1):
                chunk = self.stream.read(size)
                reads.append((size, len(chunk)))
                return chunk
            def readinto1(self, view):
                frame = inspect.currentframe().f_back
                retained.append((len(frame.f_locals['captured']), len(view.obj)))
                del frame
                amount = self.stream.readinto1(view)
                reads.append((len(view), amount))
                return amount
            def __getattr__(self, name):
                return getattr(self.stream, name)
        def launch(argv, **kwargs):
            self.assertEqual([config['github']['executable']['path'], 'api',
                '--hostname', 'github.com', '--method', 'GET', 'repos/example/project'], list(argv))
            self.assertFalse(kwargs['shell'])
            self.assertIs(kwargs['stdin'], subprocess.DEVNULL)
            child = original([sys.executable, '-B', '-c',
                'import os,time; os.write(1, b"x" * 2097152); time.sleep(30)'], **kwargs)
            child.stdout = ObservedPipe(child.stdout)
            child.stderr = ObservedPipe(child.stderr)
            processes.append(child)
            return child
        try:
            with patch.object(subprocess, 'Popen', side_effect=launch):
                result = gate.status(NOW)
            self.assertEqual('BLOCKED', result['status'])
            self.assertEqual(1, len(processes))
            self.assertTrue(reads)
            self.assertLessEqual(sum(length for _, length in reads), module['MAX_OUTPUT'] + 65536)
            self.assertTrue(all(0 < size <= 65536 for size, _ in reads))
            self.assertTrue(retained)
            self.assertTrue(all(size == module['MAX_OUTPUT'] and scratch == 65536
                                for size, scratch in retained))
            self.assertTrue(all(child.poll() is not None for child in processes))
            self.assertTrue(all(child.returncode != 0 for child in processes))
        finally:
            for child in processes:
                if child.poll() is None:
                    child.kill()
                child.wait()

    def test_baseline_capture_errors_are_coded_and_redacted(self):
        import os
        import runpy
        import traceback
        module = runpy.run_path(str(Path(__file__).resolve().parents[1]
                                    / 'adapters/reference_controller_adapter.py'))
        runner = module['_SubprocessRunner']()
        marker = 'private-fixture-marker'
        env = dict(os.environ, AWF_BASELINE_FIXTURE=marker)
        def run(code, timeout=20):
            return runner.run_baseline([sys.executable, '-B', '-c', code],
                cwd=self.root, env=env, timeout=timeout, max_bytes=module['MAX_OUTPUT'])
        self.assertEqual('accepted', run('print("accepted", end="")'))
        self.assertEqual('accepted', run('import os; '
            'os.write(2, os.environ["AWF_BASELINE_FIXTURE"].encode()); '
            'os.write(1, b"accepted")'))
        cases = (
            ('import os; os.write(2, os.environ["AWF_BASELINE_FIXTURE"].encode() * 100000)',
             20, 'BASELINE_PROVIDER_OUTPUT_LIMIT'),
            ('import os; os.write(1, os.environ["AWF_BASELINE_FIXTURE"].encode() * 100000)',
             20, 'BASELINE_PROVIDER_OUTPUT_LIMIT'),
            ('import os,sys; print(os.environ["AWF_BASELINE_FIXTURE"]); sys.exit(1)',
             20, 'BASELINE_PROVIDER_COMMAND'),
            ('import os; os.write(1, bytes([255]) + os.environ["AWF_BASELINE_FIXTURE"].encode())',
             20, 'BASELINE_PROVIDER_ENCODING'),
            ('import time; time.sleep(30)', 0.2, 'BASELINE_PROVIDER_TIMEOUT'),
        )
        for code, timeout, expected in cases:
            with self.subTest(expected=expected):
                try:
                    run(code, timeout)
                except ValidationError as error:
                    self.assertTrue(str(error).startswith(expected + ':'))
                    self.assertNotIn(marker, ''.join(traceback.format_exception(error)))
                    self.assertLess(len(str(error)), 128)
                else:
                    self.fail('Verification transport accepted invalid output')
        with patch.dict(runner.run_baseline.__globals__,
                        _capture_baseline=lambda *a, **kw: (_ for _ in ()).throw(OSError(marker))):
            try:
                run('pass')
            except ValidationError as error:
                self.assertTrue(str(error).startswith('BASELINE_PROVIDER_COMMAND:'))
                self.assertNotIn(marker, ''.join(traceback.format_exception(error)))
            else:
                self.fail('Verification transport accepted a failed launch')

    def test_missing_host_verifier_is_a_coded_configuration_error(self):
        source = Path(__file__).resolve().parents[1] / 'scripts/review_loop.py'
        tree = ast.parse(source.read_text(encoding='utf-8'))
        helper = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_baseline_owner_verifier')
        namespace = {'ValidationError': ValidationError,
                     'require': lambda ok, message: None if ok else (_ for _ in ()).throw(ValidationError(message))}
        exec(compile(ast.Module(body=[helper], type_ignores=[]), '<shipped-verifier-setup>', 'exec'), namespace)
        for driver in (SimpleNamespace(), SimpleNamespace(verify_baseline_owner_source=None)):
            with self.assertRaisesRegex(ValidationError, 'BASELINE_VERIFIER_UNAVAILABLE'):
                namespace['_baseline_owner_verifier'](driver)
        for command in ('tick', 'first-draft'):
            main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
            setup = next(n for n in ast.walk(main) if isinstance(n, ast.If)
                         and isinstance(n.test, ast.Compare) and isinstance(n.test.left, ast.Attribute)
                         and n.test.left.attr == 'command' and isinstance(n.test.comparators[0], ast.Set))
            with self.subTest(command=command), self.assertRaisesRegex(ValidationError, 'BASELINE_VERIFIER_UNAVAILABLE'):
                exec(compile(ast.Module(body=[setup], type_ignores=[]), '<shipped-gate-setup>', 'exec'),
                    dict(namespace, args=SimpleNamespace(command=command), driver=SimpleNamespace(),
                         BaselineGate=baseline.BaselineGate, ROOT=self.root, Path=Path,
                         config={'state_dir': str(self.path.parent)}))

    def test_invalidated_baseline_blocks_overlap_sync_writer(self):
        import test_continuous_controller_planning as fixtures
        case = fixtures.OverlapAllowanceBoundaryTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        allowance = case.validate()
        case.store.register_overlap_allowance(allowance, fixtures.NOW)
        now = '2026-10-15T08:32:00Z'
        gate = case.store.expire_overlap_allowance(allowance['allowance_id'], now)
        case.baseline_fixture_enabled = False
        calls = []
        record = baseline.make_record(self.root, COMMIT, kind='baseline-waiver', now=fixtures.NOW,
                                      reason='Owner waiver before default branch rewrite')
        baseline_gate = self.gate(self.authorize(record))
        self.assertEqual('WAIVED', baseline_gate.require_worker(now)['status'])
        def rewritten(root, *args, **kw):
            if args[0] == 'merge-base':
                raise ValidationError('Pinned baseline is no longer in default ancestry')
            return git_read(root, *args, **kw)
        with patch.object(baseline, '_git', side_effect=rewritten):
            result = case.cycle(fixtures.allowance_inventory(), now=now, baseline_gate=baseline_gate,
                observe_overlap_conflict=lambda gate: fixtures.conflict_observation(gate, now),
                sync_writer=lambda payload: calls.append(payload) or fixtures.sync_receipt(payload, now))
        self.assertEqual([], calls)
        self.assertEqual('PENDING', case.store.overlap_sync_gate(gate['gate_id'])['status'])
        self.assertTrue(any('BASELINE_REVIEW_REQUIRED' in item.get('reason', '')
                            for item in result['errors']))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='awf326-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'project'
        self.root.mkdir()
        self.path = Path(self.tmp.name) / 'baseline.json'
        self.context = {'config': deepcopy(CONFIG), 'default_ref': 'refs/remotes/origin/main',
                        'default_commit': COMMIT}
        for fixture in (patch.object(baseline, 'accepted_context', return_value=self.context),
                        patch.object(baseline, '_runtime_members', return_value=frozenset({'.agentic/lib/tool.py'})),
                        patch.object(baseline, '_git', side_effect=git_read)):
            fixture.start()
            self.addCleanup(fixture.stop)

    def review(self, now=NOW, **kwargs):
        coverage = [{'path': 'src/app.py', 'status': 'reviewed', 'category': None, 'reason': ''}]
        return baseline.make_record(self.root, COMMIT, kind='baseline-review', now=now,
                                    coverage=coverage, findings=[], dispositions=[], **kwargs)

    def authorize(self, record):
        source = {'actor_id': 7, 'source_id': 'owner-comment-17', 'created_at': record['created_at'],
                  'updated_at': record['created_at'], 'raw_body': baseline.owner_text(record)}
        return {'record': record, 'owner_source': source}

    def verifier(self, source, expected):
        return {'status': 'VERIFIED', **deepcopy(expected), 'source_id': source['source_id'],
                'observed_at': expected['now'], 'immutable': True}

    def gate(self, value, verifier=None):
        if value is not None:
            self.path.write_bytes(canonical(value))
        return baseline.BaselineGate(self.root, self.path,
                                     verify_owner_source=verifier or self.verifier)

    def test_dispatch_refused_before_acceptance_and_candidate_cannot_self_accept(self):
        gate = self.gate(None)
        self.assertEqual('BASELINE_REVIEW_REQUIRED', gate.status(NOW)['code'])
        with self.assertRaisesRegex(ValidationError, 'BASELINE_REVIEW_REQUIRED'):
            gate.require_worker(NOW)
        self.path.write_bytes(canonical({'record': self.review(), 'accepted': True,
                                        'owner_source': {'actor_id': 7}}))
        self.assertEqual('BLOCKED', gate.status(NOW)['status'])

    def test_dispatch_allowed_only_after_authenticated_owner_acceptance(self):
        record = self.review()
        self.assertEqual('ACCEPTED', self.gate(self.authorize(record)).require_worker(NOW)['status'])
        self.assertEqual('BLOCKED', self.gate(self.authorize(record), lambda *a: {}).status(NOW)['status'])

    def test_waiver_records_reason_owner_and_time(self):
        record = baseline.make_record(self.root, COMMIT, kind='baseline-waiver', now=NOW,
                                      reason='Owner elects to proceed pending separate review')
        status = self.gate(self.authorize(record)).require_worker(NOW)
        self.assertEqual('WAIVED', status['status'])
        self.assertEqual(7, status['owner'])
        self.assertIn('separate review', status['reason'])

    def test_no_baseline_requires_complete_inventory_of_only_managed_files(self):
        with patch.object(baseline, 'inventory', return_value=[]):
            record = baseline.make_record(self.root, COMMIT, kind='no-baseline-required', now=NOW)
            self.assertEqual('NOT_REQUIRED', self.gate({'record': record, 'owner_source': None}).require_worker(NOW)['status'])
        with self.assertRaises(ValidationError):
            baseline.make_record(self.root, COMMIT, kind='no-baseline-required', now=NOW)

    def test_coverage_refuses_omitted_duplicate_unknown_and_reviewed_twice(self):
        inventory = self.review()['inventory']
        good = self.review()['coverage']
        for coverage in ([], good + good, good + [dict(good[0], path='unknown.py')]):
            with self.subTest(coverage=coverage), self.assertRaises(ValidationError):
                baseline.reconcile(inventory, coverage, CONFIG)

    def test_managed_files_excluded_explicitly_and_owner_exclusions_use_config(self):
        files = [{'path': path, 'mode': '100644', 'object_sha': BLOB}
                 for path in ('.agentic/lib/tool.py', 'MANIFEST.json', 'src/app.py')]
        with self.assertRaises(ValidationError):
            baseline.reconcile(files, [{'path': f['path'], 'status': 'reviewed',
                                'category': None, 'reason': ''} for f in files], CONFIG)
        config = deepcopy(CONFIG)
        config['scope']['baseline_owner_exclusions'] = [{'path': 'src/app.py', 'reason': 'Separate audit'}]
        coverage = [{'path': f['path'], 'status': 'excluded', 'category': 'generated',
                     'reason': baseline.MANAGED_REASON} for f in files[:2]]
        coverage += [{'path': 'src/app.py', 'status': 'excluded', 'category': 'owner_excluded', 'reason': 'Separate audit'}]
        baseline.reconcile(files, coverage, config)
        with self.assertRaises(ValidationError):
            baseline.reconcile(files, coverage, CONFIG)

    def test_tampered_record_nonancestor_wrong_tree_and_changed_inventory_refused(self):
        value = self.authorize(self.review())
        broken = deepcopy(value)
        broken['record']['created_at'] = '2026-12-02T12:00:00Z'
        self.assertEqual('BLOCKED', self.gate(broken).status(NOW)['status'])
        with patch.object(baseline, '_git', side_effect=ValidationError('not ancestor')):
            self.assertEqual('BLOCKED', self.gate(value).status(NOW)['status'])
        with patch.object(baseline, '_git', return_value=('4' * 40 + '\n').encode()):
            self.assertEqual('BLOCKED', self.gate(value).status(NOW)['status'])

    def test_serious_findings_need_owner_disposition_and_fix_first_keeps_gate_closed(self):
        record = self.review()
        record['findings'] = [{'id': 'F1', 'file': 'src/app.py', 'line': 1, 'severity': 'MAJOR',
                               'basis': {'criterion_id': 'AC2'}, 'text': 'Unsafe behavior'}]
        with self.assertRaises(ValidationError):
            baseline.validate_record(baseline.seal(record), CONFIG)
        record['dispositions'] = [{'finding_id': 'F1', 'decision': 'fix_first', 'notes': 'Fix before development'}]
        self.assertEqual('BLOCKED', self.gate(self.authorize(baseline.seal(record))).status(NOW)['status'])
        record['dispositions'][0]['decision'] = 'accept_risk'
        self.assertEqual('ACCEPTED', self.gate(self.authorize(baseline.seal(record))).status(NOW)['status'])

    def test_credential_finding_redacted_before_sealing(self):
        token = 'ghp_' + 'aB3d' * 9
        with patch.object(baseline, '_git', side_effect=lambda root, *a, **k:
                          ('token=' + token).encode() if a[0] == 'cat-file' else git_read(root, *a, **k)):
            finding = {'id': 'F1', 'file': 'src/app.py', 'line': 1, 'severity': 'MAJOR',
                       'basis': {'boundary_code': 'CREDENTIAL_EXPOSURE'}, 'text': 'Leaked ' + token}
            record = baseline.make_record(self.root, COMMIT, kind='baseline-review', now=NOW,
                coverage=self.review()['coverage'], findings=[finding],
                dispositions=[{'finding_id': 'F1', 'decision': 'ticket', 'notes': 'Owner will authorize remediation separately'}])
        self.assertNotIn(token, canonical(record).decode())
        self.assertIn('redacted', record['findings'][0]['text'].lower())

    def test_owner_auth_binds_record_commit_actor_and_unedited_source(self):
        value = self.authorize(self.review())
        for field, wrong in [('actor_id', 9), ('updated_at', '2026-12-03T12:01:00Z'),
                             ('raw_body', 'ACCEPT ' + COMMIT)]:
            broken = deepcopy(value)
            broken['owner_source'][field] = wrong
            self.assertEqual('BLOCKED', self.gate(broken).status(NOW)['status'])

    def test_expired_verifier_observation_and_missing_verifier_refuse(self):
        value = self.authorize(self.review())
        def stale(source, expected):
            return dict(self.verifier(source, expected), observed_at='2026-12-01T00:00:00Z')
        self.assertEqual('BLOCKED', self.gate(value, stale).status(NOW)['status'])
        gate = self.gate(value)
        gate.verify_owner_source = None
        self.assertEqual('BLOCKED', gate.status(NOW)['status'])

    def test_historical_empty_commit_cannot_exempt_current_existing_project(self):
        with patch.object(baseline, 'inventory', return_value=[]):
            record = baseline.make_record(self.root, COMMIT, kind='no-baseline-required', now=NOW)
        self.context['default_commit'] = '4' * 40
        current = [{'path': 'src/app.py', 'mode': '100644', 'object_sha': BLOB}]
        with patch.object(baseline, 'inventory', side_effect=lambda root, commit: [] if commit == COMMIT else current):
            gate = self.gate({'record': record, 'owner_source': None})
            self.assertEqual('BLOCKED', gate.status(NOW)['status'])

    def test_mandatory_boundary_cannot_be_waived_by_a_finding_disposition(self):
        record = self.review()
        record['findings'] = [{'id': 'F1', 'file': 'src/app.py', 'line': 1, 'severity': 'BLOCKER',
                               'basis': {'boundary_code': 'INDEPENDENCE'}, 'text': 'Reviewer is writer'}]
        record['dispositions'] = [{'finding_id': 'F1', 'decision': 'accept_risk', 'notes': 'Owner note'}]
        self.assertEqual('BLOCKED', self.gate(self.authorize(baseline.seal(record))).status(NOW)['status'])

    def test_controller_blocks_worker_surfaces_digest_and_still_launches_critic(self):
        import test_continuous_controller_planning as fixtures
        case = fixtures.ContinuousControllerPlanningTests('test_role_authority_mismatch_fails_closed_independent_of_capacity')
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.baseline_fixture_enabled = False
        calls, result = case.cycle([
            fixtures.ticket('AWF-101', 1),
            fixtures.ticket('AWF-102', 2, role='critic', stage='independent_review')],
            **fixtures.planning_resource_inputs(2))
        self.assertEqual(['AWF-102'], [c['ticket'] for c in calls])
        self.assertEqual('BASELINE_REVIEW_REQUIRED', result['baseline_review']['code'])
        self.assertTrue(any(s['state'] == 'BLOCKED' and 'BASELINE_REVIEW_REQUIRED' in s['reason']
                            for s in result['streams']))
        with case.store.connection() as db:
            body = db.execute('SELECT payload_json FROM controller_outbox ORDER BY rowid DESC LIMIT 1').fetchone()[0]
        self.assertIn('BASELINE_REVIEW_REQUIRED', body)

    def test_controller_launches_after_acceptance_waiver_and_empty_record(self):
        import test_continuous_controller_planning as fixtures
        for kind in baseline.KINDS:
            with self.subTest(kind=kind):
                case = fixtures.ContinuousControllerPlanningTests('test_role_authority_mismatch_fails_closed_independent_of_capacity')
                case.setUp()
                self.addCleanup(case.doCleanups)
                root = case.store.path.parent / 'operating-fixture'
                gate = baseline.BaselineGate(root, self.path, verify_owner_source=self.verifier)
                if kind == 'baseline-review':
                    record = self.review(now=fixtures.NOW)
                elif kind == 'baseline-waiver':
                    record = baseline.make_record(self.root, COMMIT, kind=kind, now=fixtures.NOW, reason='Owner waiver')
                else:
                    with patch.object(baseline, 'inventory', return_value=[]):
                        record = baseline.make_record(self.root, COMMIT, kind=kind, now=fixtures.NOW)
                value = self.authorize(record) if kind != 'no-baseline-required' else {'record': record, 'owner_source': None}
                self.path.write_bytes(canonical(value))
                # Empty-project fixtures contain no product blobs at the pin.
                with patch.object(baseline, 'inventory', return_value=record['inventory']):
                    calls, result = case.cycle([fixtures.ticket('AWF-101', 1)], baseline_gate=gate,
                                               **fixtures.planning_resource_inputs(2))
                self.assertEqual(['AWF-101'], [c['ticket'] for c in calls])
                self.assertNotEqual('BLOCKED', result['baseline_review']['status'])

    def test_first_draft_decision_refuses_before_any_agent_admission(self):
        with self.assertRaisesRegex(Exception, 'BASELINE_REVIEW_REQUIRED'):
            baseline.require_development_dispatch(None, self.root, NOW)

    def test_scheduled_amendment_refuses_before_reserving_or_launching_worker(self):
        import test_review_loop as fixtures
        case = fixtures.CycleTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        from agentic.review_loop import tick
        case.driver.baseline_gate = None
        state = case.store.get(case.config['key'])
        state.update(phase='AMEND')
        case.store.save(state)
        result = tick(case.store, case.config, case.driver)
        self.assertEqual('BASELINE_REVIEW_REQUIRED', result['baseline_review']['code'])
        self.assertEqual('PAUSED', result['phase'])
        self.assertEqual(0, result['agent_runs'])
        self.assertEqual(0, result['cycles'])
        self.assertIsNone(result['inflight'])
        self.assertEqual([], case.driver.calls)

    def test_first_draft_cli_checks_the_actual_worker_callback(self):
        root = Path(__file__).resolve().parents[2]
        _, functions = launch_inventory(root)
        callback = deepcopy(functions['.agentic/scripts/review_loop.py:main.worker'])
        # Execute the shipped callback in its real closure shape without any
        # provider setup, credentials, reservation or subprocess launch.
        factory = ast.parse('def factory(driver, git_controls):\n'
                            '    writer_reservation_id = writer_codex_run_id = None\n').body[0]
        factory.body.extend([callback, ast.Return(value=ast.Name(id='worker', ctx=ast.Load()))])
        module = ast.fix_missing_locations(ast.Module(body=[factory], type_ignores=[]))
        namespace = {'ROOT': self.root, 'now_text': lambda: NOW,
                     'require_development_dispatch': baseline.require_development_dispatch}
        exec(compile(module, '<shipped-worker-callback>', 'exec'), namespace)
        calls = []
        driver = SimpleNamespace(baseline_gate=self.gate(None),
            first_draft_worker=lambda **kw: calls.append(kw) or {'receipt': 'observed'},
            codex_run_id=lambda run: run)
        worker = namespace['factory'](driver, {})
        with self.assertRaisesRegex(ValidationError, 'BASELINE_REVIEW_REQUIRED'):
            worker('reserved-run')
        self.assertEqual([], calls)
        driver.baseline_gate = self.gate(self.authorize(self.review()))
        self.assertEqual({'receipt': 'observed'}, worker('reserved-run'))
        self.assertEqual([{'run_id': 'reserved-run', 'expected_git_controls': {}}], calls)

    def test_scheduled_amendment_allows_each_valid_baseline_kind(self):
        import test_review_loop as fixtures
        from agentic.review_loop import tick
        for kind in baseline.KINDS:
            with self.subTest(kind=kind):
                case = fixtures.CycleTests()
                case.setUp()
                self.addCleanup(case.doCleanups)
                state = case.store.get(case.config['key'])
                state.update(phase='AMEND')
                case.store.save(state)
                if kind == 'baseline-review':
                    record = self.review()
                elif kind == 'baseline-waiver':
                    record = baseline.make_record(self.root, COMMIT, kind=kind, now=NOW, reason='Owner waiver')
                else:
                    with patch.object(baseline, 'inventory', return_value=[]):
                        record = baseline.make_record(self.root, COMMIT, kind=kind, now=NOW)
                value = self.authorize(record) if kind != 'no-baseline-required' else {'record': record, 'owner_source': None}
                case.driver.root = self.root
                case.driver.baseline_gate = self.gate(value)
                with patch.object(baseline, 'inventory', return_value=record['inventory']), \
                     patch('agentic.review_loop.now_text', return_value=NOW):
                    result = tick(case.store, case.config, case.driver)
                self.assertEqual('REVIEW', result['phase'])
                self.assertEqual(['worker'], [c[0] for c in case.driver.calls])

    def test_reviewer_host_does_not_require_a_baseline(self):
        from agentic.providers.github_review_host import HostDriver
        def admission(*a, **k):
            raise RuntimeError('review admission reached')
        driver = SimpleNamespace(root=self.root, _agent_admission=admission)
        with self.assertRaisesRegex(RuntimeError, 'review admission reached'):
            HostDriver._launch_agent(driver, 'critic', None, [], 'baseline review')


class BaselinePinnedInventoryTests(unittest.TestCase):
    def test_real_pinned_inventory_uses_safe_git_reads(self):
        from source_only import committed_git_tuple, COMMITTED_GIT_REASON
        root = Path(__file__).resolve().parents[2]
        if committed_git_tuple(root) is None:
            self.skipTest(COMMITTED_GIT_REASON)
        head = committed_git_tuple(root)[0]
        files = baseline.inventory(root, head)
        paths = [f['path'] for f in files]
        self.assertIn('AGENTS.md', paths)
        self.assertIn('.agentic/SPECIFICATION.md', paths)
        self.assertEqual(len(paths), len(set(paths)))

    def test_owner_exclusion_validator_refuses_wildcards_and_duplicate_paths(self):
        for entries in ([{'path': '**', 'reason': 'Skip all'}],
                        [{'path': 'src/app.py', 'reason': 'One'}, {'path': 'src/app.py', 'reason': 'Two'}]):
            config = deepcopy(CONFIG)
            config['scope']['baseline_owner_exclusions'] = entries
            with self.assertRaises(ValidationError):
                baseline.validate_exclusions(config)


# Include the launch primitives, their production wrappers, and scheduler
# decisions. This is deliberately independent of Git/worktree discovery.
LAUNCH_NAMES = frozenset({'dispatch_ticket', 'first_draft_worker', '_launch_agent',
                         'agent', 'amend', 'worker', 'run_first_draft',
                         'production_controller_cycle', 'tick',
                         'qualification_agent', 'controller_main', 'sync_writer',
                         'production_sync_writer', 'execute_overlap_sync_gate'})


def launch_inventory(root):
    """Fail closed on new call sites, including import/assignment aliases."""
    receipt = root / '.agentic/installed-manifest.json'
    manifest_path = receipt if receipt.is_file() else root / 'MANIFEST.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    members = manifest['immutable_files'] if 'immutable_files' in manifest else manifest['files']
    calls, functions = {}, {}
    for relative in sorted(members):
        path = Path(relative)
        if path.suffix != '.py' or 'tests' in path.parts:
            continue
        tree = ast.parse((root / path).read_text(encoding='utf-8'), filename=relative)
        functions[relative + ':'] = tree
        class Visitor(ast.NodeVisitor):
            scope = ()

            def visit_FunctionDef(self, node):
                previous = self.scope
                self.scope = (*previous, node.name)
                key = relative + ':' + '.'.join(self.scope)
                functions[key] = node
                self.generic_visit(node)
                self.scope = previous

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_ClassDef(self, node):
                previous = self.scope
                self.scope = (*previous, node.name)
                self.generic_visit(node)
                self.scope = previous

            def generic_visit(self, node):
                # Inspect references, not calls: aliases, partials, callback
                # arguments, mapping.get and dynamic getattr retain a named
                # primitive reference at their source. String references count
                # even when they are only later passed to getattr or a port.
                name = (node.id if isinstance(node, ast.Name) else
                        node.attr if isinstance(node, ast.Attribute) else
                        node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else
                        node.name.rsplit('.', 1)[-1] if isinstance(node, ast.alias) else
                        node.arg if isinstance(node, (ast.arg, ast.keyword)) else None)
                if name in LAUNCH_NAMES:
                    key = relative + ':' + '.'.join(self.scope) + ':' + name
                    # Inventory membership is per function/primitive. Its full
                    # AST pin below covers every reference and its control flow.
                    calls.setdefault(key, [node.lineno])
                super().generic_visit(node)

        Visitor().visit(tree)
    return calls, functions


def decision_digest(node):
    """Stable across Python versions which add optional empty AST fields."""
    def normalize(value):
        if isinstance(value, ast.AST):
            return [type(value).__name__, {k: normalize(v) for k, v in ast.iter_fields(value)
                                         if v is not None and v != []}]
        if isinstance(value, list):
            return [normalize(v) for v in value]
        if isinstance(value, bytes):
            return {'bytes': value.hex()}
        if value is Ellipsis:
            return {'ellipsis': True}
        if isinstance(value, complex):
            return {'complex': repr(value)}
        return value
    return sha256(json.dumps(normalize(node), sort_keys=True, separators=(',', ':')).encode())


class BaselineLaunchInventoryTests(unittest.TestCase):
    def test_inventory_detects_every_launch_reference_alias_form(self):
        sources = (
            "ports.get('dispatch_ticket')({})\n",
            "def invoke(start): start()\ninvoke(driver.dispatch_ticket)\n",
            "invoke(start=driver.dispatch_ticket)\n",
            "import functools\nstart = functools.partial(driver.dispatch_ticket, {})\nstart()\n",
            "name = 'dispatch_ticket'\ngetattr(driver, name)({})\n",
            "def invoke(dispatch_ticket):\n    start = dispatch_ticket\n    start({})\n",
            "ports.get('sync_writer')({})\n",
        )
        with tempfile.TemporaryDirectory(prefix='awf326-references-') as raw:
            root = Path(raw)
            (root / 'MANIFEST.json').write_text(json.dumps({'files': {'entry.py': '0' * 64}}), encoding='utf-8')
            for source in sources:
                with self.subTest(source=source):
                    (root / 'entry.py').write_text(source, encoding='utf-8')
                    references, _ = launch_inventory(root)
                    self.assertTrue(references)
                    self.assertTrue(set(references).isdisjoint(REVIEWED_LAUNCH_SITES))

    def test_inventory_detects_import_assignment_getattr_and_mapping_aliases(self):
        sources = (
            'from host import first_draft_worker as start\nstart()\n',
            'start = driver.first_draft_worker\nstart()\n',
            'start = getattr(driver, "first_draft_worker")\nstart()\n',
            'start = ports["dispatch_ticket"]\nstart({})\n',
        )
        with tempfile.TemporaryDirectory(prefix='awf326-inventory-') as raw:
            root = Path(raw)
            (root / 'MANIFEST.json').write_text(json.dumps({'files': {'entry.py': '0' * 64}}), encoding='utf-8')
            for source in sources:
                with self.subTest(source=source):
                    (root / 'entry.py').write_text(source, encoding='utf-8')
                    calls, _ = launch_inventory(root)
                    self.assertEqual(1, len(calls))
                    self.assertTrue(set(calls).isdisjoint(REVIEWED_LAUNCH_SITES))

    def test_every_shipped_launch_call_has_a_reviewed_gate_route(self):
        root = Path(__file__).resolve().parents[2]
        calls, functions = launch_inventory(root)
        self.assertEqual(REVIEWED_LAUNCH_SITES.keys(), calls.keys())
        for key, lines in calls.items():
            self.assertEqual(1, len(lines), key)
            self.assertTrue(REVIEWED_LAUNCH_SITES[key], key)
        for key, digest in REVIEWED_DECISIONS.items():
            # Semantic pins freeze the reviewed control flow, including the
            # blocking branch, early return/continue, callback and role checks.
            # New or changed paths require an independent inventory review.
            self.assertEqual(digest, decision_digest(functions[key]), key)


REVIEWED_LAUNCH_SITES = {
    '.agentic/adapters/reference_controller_adapter.py:_build:production_sync_writer':
        'DELEGATED: defines and binds the policy-neutral overlap executor; production controller gates confirmed-conflict execution.',
    '.agentic/lib/agentic/continuous_controller.py:production_controller_cycle:execute_overlap_sync_gate':
        'GATED: fresh baseline admission follows conflict observation before the durable synchronization executor.',

    '.agentic/adapters/reference_controller_adapter.py:_SubprocessRunner._budget_record:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/adapters/reference_controller_adapter.py:_SubprocessRunner.sync_writer:sync_writer':
        'DELEGATED: overlap executor is called only by the gated controller synchronization decision.',
    '.agentic/adapters/reference_controller_adapter.py:_build.admit_run:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/adapters/reference_controller_adapter.py:_build.sync_writer:sync_writer':
        'DELEGATED: adapter forwards the overlap executor supplied to the gated controller decision.',
    '.agentic/adapters/reference_controller_adapter.py:_build:dispatch_ticket':
        'DELEGATED: defines and exports the policy-neutral launch port; production controller gates its use.',
    '.agentic/adapters/reference_controller_adapter.py:_build:sync_writer':
        'DELEGATED: binds and exports the policy-neutral overlap port to the gated controller decision.',
    '.agentic/lib/agentic/budget_enrollment.py:OperationalRegistry._completion:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/budget_enrollment.py:OperationalRegistry.worker_contexts:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/budget_enrollment.py:validate_binding:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/budgeting.py:ControllerBudgeting.admit:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/continuous_controller.py:ContinuousControllerStore.execute_overlap_sync_gate:sync_writer':
        'DELEGATED: durable overlap executor; production_controller_cycle checks fresh baseline after conflict observation and before this call.',
    '.agentic/lib/agentic/continuous_controller.py:production_controller_cycle:dispatch_ticket':
        'GATED: planning blocks development; pending launch repeats worker_status before begin_dispatch.',
    '.agentic/lib/agentic/continuous_controller.py:production_controller_cycle:sync_writer':
        'GATED: confirmed conflict checks require_development_dispatch after provider observation and before execute_overlap_sync_gate.',
    '.agentic/lib/agentic/five_slot_acceleration.py:validate_plan:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/five_slot_acceleration.py:validate_topology:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/gates.py:evaluate:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/gates.py:local_ci_parity:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/handoff.py:_operating_routes:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/handoff.py:_route_set.streams_valid:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/integration_queue.py:_authenticated_delta_critic_run:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/integration_queue.py:_authorization_verifier:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/integration_queue.py:_registered_provider_observation:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/model_routing.py::worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/model_routing.py:RoutingLedger.evidence:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/model_routing.py:_select_route:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/model_routing.py:outcome_template:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/model_routing.py:recovery_admission:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/operating.py:_stream:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/operating.py:_upgrade_safe_operating:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/operating.py:recommend_operating:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/operating.py:render_operating:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/operating.py:validate_operating:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/policy.py::worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.__init__:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver._provenance_owner_config:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver._reproduce_manifests:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver._worker_contexts:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.agent:_launch_agent':
        'DELEGATED: worker callers are HostDriver.amend through gated tick; HostDriver.review is reviewer-only.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.agent:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.amend:agent':
        'DELEGATED: only production caller is the gated AMEND decision in tick.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.amend:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.bind_reviewed_policy:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.first_draft_git_controls:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.first_draft_worker:_launch_agent':
        'DELEGATED: only production caller is the gated first-draft CLI worker callback.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.first_draft_worker:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.from_project:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.observe_budget_outcome:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.preflight:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.qualification_agent:_launch_agent':
        'NON-DEVELOPMENT: disposable isolation probes have no development ticket or product work.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.qualification_agent:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.register_commit_run_log:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.require_clean_first_draft_checkout:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.require_first_draft_git_controls:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.review:agent':
        'NON-DEVELOPMENT: constant critic role; independent review, including baseline review, remains available.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.run:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.validate_local_provenance:worker':
        'NON-DEVELOPMENT: worker is a checkout path or role/configuration value; actual launches use the separately inventoried _launch_agent route.',
    '.agentic/lib/agentic/providers/github_review_host.py:load_config:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/reporting/analysis.py:token_metrics:agent':
        'NON-DEVELOPMENT: agent is a reporting field or owner-string validation token; no executor reference.',
    '.agentic/lib/agentic/reporting/bounded.py:DeliveryBudget.checking:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/reporting/observations.py:attributed_accounting:agent':
        'NON-DEVELOPMENT: agent is a reporting field or owner-string validation token; no executor reference.',
    '.agentic/lib/agentic/review_first_draft.py:run_first_draft:worker':
        'DELEGATED: host callback supplied only by first-draft CLI; callback gates immediately before primitive.',
    '.agentic/lib/agentic/review_loop.py:apply_cap_disposition:agent':
        'NON-DEVELOPMENT: agent is a reporting field or owner-string validation token; no executor reference.',
    '.agentic/lib/agentic/review_loop.py:resume_first_draft:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/review_loop.py:tick:amend':
        'GATED: AMEND checks worker_status and returns PAUSED before run reservation if blocked.',
    '.agentic/lib/agentic/review_policy.py:closure_met:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/review_qualification.py:_agent_finding:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/review_qualification.py:_derived_flags:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/review_qualification.py:_probe_agent:qualification_agent':
        'NON-DEVELOPMENT: explicitly confirmed disposable qualification work; no development dispatch.',
    '.agentic/lib/agentic/review_qualification.py:collect_qualification:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/review_qualification.py:validate_qualification_record:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/status_report.py:_role:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/status_report.py:_scope:agent':
        'NON-DEVELOPMENT: agent is a reporting field or owner-string validation token; no executor reference.',
    '.agentic/lib/agentic/status_report_store.py:_routing:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/lib/agentic/upgrade.py:_legacy_routing_policy:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/scripts/benchmark_native.py::worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/scripts/continuous_controller.py::production_controller_cycle':
        'DELEGATED: import only; main invokes the gated production controller.',
    '.agentic/scripts/continuous_controller.py:main:dispatch_ticket':
        'DELEGATED: supplies the launch port and external baseline gate to production_controller_cycle.',
    '.agentic/scripts/continuous_controller.py:main:production_controller_cycle':
        'DELEGATED: constructs repository-bound BaselineGate; library gates planning and launch.',
    '.agentic/scripts/continuous_controller.py:main:sync_writer':
        'DELEGATED: supplies the overlap port to the gated production controller.',
    '.agentic/scripts/review_loop.py::run_first_draft':
        'DELEGATED: import only; main supplies its gated worker callback.',
    '.agentic/scripts/review_loop.py::tick':
        'DELEGATED: import only; main attaches the authenticated baseline gate before tick.',
    '.agentic/scripts/review_loop.py:main.GitAdapter.run:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/scripts/review_loop.py:main.publisher:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/scripts/review_loop.py:main.republisher:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/scripts/review_loop.py:main.worker:first_draft_worker':
        'GATED: require_development_dispatch precedes primitive in the actual worker callback.',
    '.agentic/scripts/review_loop.py:main:run_first_draft':
        'DELEGATED: passes gated worker callback; publication-only recovery does not launch development.',
    '.agentic/scripts/review_loop.py:main:tick':
        'DELEGATED: supplies external BaselineGate; scheduled AMEND decision in tick enforces it.',
    '.agentic/scripts/review_loop.py:main:worker':
        'GATED: defines and passes the first-draft callback which checks baseline immediately before launch.',
    '.agentic/scripts/route_model.py:main:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/scripts/scheduled_tick.py:run:tick':
        'DELEGATED: invokes the review-loop CLI tick command with its repository-bound authenticated gate.',
    '.agentic/scripts/self_test.py:main:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    '.agentic/scripts/workflow.py::controller_main':
        'DELEGATED: workflow.py controller uses the same gated controller CLI; other commands launch no workers.',
    'scripts/generate_contracts.py::worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    'scripts/generate_contracts.py:catalog:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    'scripts/generate_contracts.py:status_report_schemas:agent':
        'NON-DEVELOPMENT: agent is a reporting field or owner-string validation token; no executor reference.',
    'scripts/generate_contracts.py:status_report_schemas:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    'scripts/generate_examples.py:config:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    'scripts/generate_examples.py:example_bundle:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    'scripts/generate_examples.py:generate:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    'scripts/generate_review_loop.py:main:first_draft_worker':
        'NON-DEVELOPMENT: local schema object for first-draft worker results; no executor.',
    'scripts/generate_review_loop.py:main:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
    'scripts/validate_archive.py:validate:worker':
        'NON-DEVELOPMENT: worker is a record, role, route, checkout or thread identity; development launches use the separately inventoried ports.',
}

REVIEWED_DECISIONS = {
    '.agentic/adapters/reference_controller_adapter.py:_SubprocessRunner._budget_record': 'c996838e3c49b872d625239bfe2cdb69938df9ea63578e9868a10b38916e78a6',
    '.agentic/adapters/reference_controller_adapter.py:_SubprocessRunner.sync_writer': '0cece8b1e716f4676cae9287ecd78df1f037b43e973a1536e9bc51c9148245d3',
    '.agentic/adapters/reference_controller_adapter.py:_build': '08905b752df84af67fe90e58674bec9ef6883355af6258ee18581ac081d860c7',
    '.agentic/adapters/reference_controller_adapter.py:_build.admit_run': 'dded71187c8914e7ab9dec0d8455db9ba4912e95632bb128cf65b6cb27bfdb13',
    '.agentic/adapters/reference_controller_adapter.py:_build.sync_writer': '4c22dd2822779ec439966dea9fa0523302cbd84f98cb7c88a5bd4c6e73ca43e8',
    '.agentic/lib/agentic/budget_enrollment.py:OperationalRegistry._completion': '741d1b6ea67645adfad2ffb30dc6e648bd6154aefa259d92407ebcfdff9073b6',
    '.agentic/lib/agentic/budget_enrollment.py:OperationalRegistry.worker_contexts': 'e1b73b64891f1d3ffebf3730a0a9077b2cad2886f05b598eb0c511496e908557',
    '.agentic/lib/agentic/budget_enrollment.py:validate_binding': '7b7b1b3d081b8d09dfbd118e02a067367fa1b287b01bd2e8f73537619dead396',
    '.agentic/lib/agentic/budgeting.py:ControllerBudgeting.admit': 'e57205e3b30f937af6e8214659befbdd7f3f1d1433d396a208d3c3a3e4033b69',
    '.agentic/lib/agentic/continuous_controller.py:ContinuousControllerStore.execute_overlap_sync_gate': '3df769a1769bdd678d6234c191d480ab953ed8dfe54fd161dd16c670ef91e86d',
    '.agentic/lib/agentic/continuous_controller.py:production_controller_cycle': '93063cda196025eb21112ad830b590f4652e699fd18301293c34bce429bf016e',
    '.agentic/lib/agentic/five_slot_acceleration.py:validate_plan': 'fc2a107d3e71984d0aaf5cd989b2dd73b2e0fe134c7ae93664da01f2c40a6025',
    '.agentic/lib/agentic/five_slot_acceleration.py:validate_topology': '4cb3515195d19400916bc326de464727a3dd379b40ffc715cfaffbc5ffb9e493',
    '.agentic/lib/agentic/gates.py:evaluate': 'd876aed88379f8d330a81cefebf4a4a09d0c4f1bed8ba714aacc2de7d8d13322',
    '.agentic/lib/agentic/gates.py:local_ci_parity': '4ffafcc88a404bb6e01ca4707cf2a9c61d657768b271db4fd75677a2f3075919',
    '.agentic/lib/agentic/handoff.py:_operating_routes': '755b5fa01adfd74ccca79e31be3de03d8319939351ca822f7d098d9e63159bef',
    '.agentic/lib/agentic/handoff.py:_route_set.streams_valid': 'bbd8532a932d68d68c21b643761f67ba90b2c0e05d4b09ae3e6abdc0bf3dfead',
    '.agentic/lib/agentic/integration_queue.py:_authenticated_delta_critic_run': '3dffeae8e788ca32f0196cd3e458adba06573f7fb819fb968627b531fecace6a',
    '.agentic/lib/agentic/integration_queue.py:_authorization_verifier': 'f2f8b8b79df10705c620da39ff75c727da2830563106298e2ee94c05dada4c50',
    '.agentic/lib/agentic/integration_queue.py:_registered_provider_observation': 'ee0236c7d4c67b8434e1e6308c456d58a1f09bd59d3255c9d6d5013ef2172420',
    '.agentic/lib/agentic/model_routing.py:': '744440cfe23426f268e30ec307cf6b7086dd14f8baa9919b433a950cafef58d0',
    '.agentic/lib/agentic/model_routing.py:RoutingLedger.evidence': '91b0fe65cc4b9b9aa4eb3dce5f3976821f512060039cba025b58e35e6556f690',
    '.agentic/lib/agentic/model_routing.py:_select_route': 'c0392049b930858e5917b26a4f9331eb361588aa501f0e4d8a5ba4ccca5463f7',
    '.agentic/lib/agentic/model_routing.py:outcome_template': '43422d9035539e17ad29edea76929e17290d010051570fa7210a77501e15c600',
    '.agentic/lib/agentic/model_routing.py:recovery_admission': 'd38f0991c581f7511d2016bbe54e6c2609a76147c9e871f372e6048d7206e206',
    '.agentic/lib/agentic/operating.py:_stream': '6c893dd0a34749854bb3bf166af9e49ce42435819984b0b26aded53f1beeaefa',
    '.agentic/lib/agentic/operating.py:_upgrade_safe_operating': '5f6d7b185556c102698b8a642abcd3d5acf195d99df506ee300b9b22b567465c',
    '.agentic/lib/agentic/operating.py:recommend_operating': '2f76c02535ad16c5a2a6911f79103e819b310cf0f79593231d1fac63487f7502',
    '.agentic/lib/agentic/operating.py:render_operating': '57de4484ad4eebf9b5f62a6bf81997a61cd0bcb400b6c371c5551339a1f04cc8',
    '.agentic/lib/agentic/operating.py:validate_operating': 'd87046244a177bed29fe8f61eea64061a931ffffe957bd7df8c8eac6a47d833c',
    '.agentic/lib/agentic/policy.py:': 'dd5e937812f7d6c186bcffd11a2827bf96914690bfdb83905b44be10a5800955',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.__init__': 'aab0bb265cddb282b6da34efd3544d21ec24f6be7c0ce6140f3920130039e9b3',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver._provenance_owner_config': '1910b79e96dbea34568d50ea6029f67abfe3babc95c15023d822dbf9bd93ed53',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver._reproduce_manifests': '496ac28ac5c72ae8db8e54489ffded1f8f62af4347a3ef237b5762ce06ce848a',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver._worker_contexts': '04a6293808cd7e233010e7801718252476597dd6827d30c843c91b3a44574301',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.agent': 'eda23b1041c74f8142c2c6661ebb37693f9ad78eec5bcacaa1146ebb559c362b',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.amend': 'edb7790c6531694d1caa52fb073841491ce4ee8c8bbbd22ccaf644a68abe42ca',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.bind_reviewed_policy': '25bf3db8399f555a9f5c761f7ec63bc0aa8403ed3259d1ba057663b71d9e26f7',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.first_draft_git_controls': '60d4c8cbf5d7780b272407be19695466e1b139f9c7500dda8acfbb81fc34fa26',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.first_draft_worker': '8c661e2147ec3e09662be607db00c8d1d7828dbf40f635bd5cb6046ffaf3276f',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.from_project': 'e4ec0a0c9209d7e5b7c329e11f294bbab4cdf5df13fc2c39d990ba13f74aa95d',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.observe_budget_outcome': 'edccd1949783351893dd1ca64b2cdd03210fd346bc8ff80d1ad919b3a14f7860',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.preflight': '677a4e3585b765e8c1a22130770cffe320032b656bda80427c43f364c4622480',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.qualification_agent': 'f6916ff6479663d97aad0a6021e2a00a5e2b5280bc0b1ee7e8a7918a685d2fcb',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.register_commit_run_log': '75e16a478341baf3322ad5f9b5dcdf5425e53d614b5a2ed25350befcb8e0f482',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.require_clean_first_draft_checkout': 'dd23b07da165293938c2728d5a789b88aa149e15684622ba4b1d561c8b5da15d',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.require_first_draft_git_controls': 'fa90fb06df7208e7fb4a1a5a213571e70377a1f0014de7e7d8c4d3df531a0003',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.review': 'e8f974564cc9e029c228a96ea2563c253c2a7b6edc80447d9004afd6ecced3f1',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.run': 'ac7bafcde159bf21213c4a2428e6189fff8a945a839a37bf16d7bad4a8cfdaf8',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.validate_local_provenance': 'a0b358f513c77a4a973b825be8bfc5822061770e7f18a1ca549d547dd45ea88d',
    '.agentic/lib/agentic/providers/github_review_host.py:load_config': '720125477d37a009827d4ea4c4fd36883eed7986c07f84131d3789e6e4d594aa',
    '.agentic/lib/agentic/reporting/analysis.py:token_metrics': 'ca6a7e0f35d4b20d7f74348d2cbd2cb8dc8b8d175969d3e8e9f7d670ef22e5b8',
    '.agentic/lib/agentic/reporting/bounded.py:DeliveryBudget.checking': '7179e505d4ffdfb1b80263cde85219519ea4bdaef1627dcd57c039953198d362',
    '.agentic/lib/agentic/reporting/observations.py:attributed_accounting': 'a5b6af76a309b57d0be44db8400f0c5205603254af435fa4a6323d4375c045cb',
    '.agentic/lib/agentic/review_first_draft.py:run_first_draft': '13d766ca0bdc9f7aba1d73b81680ac32621200e6c1122366c60d841098550c7c',
    '.agentic/lib/agentic/review_loop.py:apply_cap_disposition': 'b7108dbb136383b6f75e945d531f876c40165b2fc39b81233cc1626ded5794e0',
    '.agentic/lib/agentic/review_loop.py:resume_first_draft': 'd8c4eff1d34eeedae559b0da98c4f31402fae280668ea0322b567c8543e575f8',
    '.agentic/lib/agentic/review_loop.py:tick': '2e07f39c6e789f0b7953ff26aed6bde7c8f4a78b8f11bf9249bb97216b84d41c',
    '.agentic/lib/agentic/review_policy.py:closure_met': '7a46f3f9fc0aa0263905e2302b9f941bd24fc93be2dfe4195753048ccb83dfb5',
    '.agentic/lib/agentic/review_qualification.py:_agent_finding': '22cafb548413586e310a549095bb6f8ad488ff41c127cd8607bf4a8a12675dc0',
    '.agentic/lib/agentic/review_qualification.py:_derived_flags': '3a7d02f9198bacbe44a320d0842c1545c0eeefa5b5f4a918596a7d843297b371',
    '.agentic/lib/agentic/review_qualification.py:_probe_agent': 'd0f1cdda4071c7af7e76e339e416806d3a166806b1874ee28289a8f40930ce39',
    '.agentic/lib/agentic/review_qualification.py:collect_qualification': '6dc4191f4d5e665e1a36096804a598f27e275d102183ca592ce54044b53dcfe5',
    '.agentic/lib/agentic/review_qualification.py:validate_qualification_record': 'f52b114f8853303abfba9214dcb5ee579167da301420b829340c3f07f3ca2115',
    '.agentic/lib/agentic/status_report.py:_role': '0359caad301660ea42517dccb0c0521f908cfdd8c9fc596ffa092c912b4c3f0f',
    '.agentic/lib/agentic/status_report.py:_scope': '84edda3e5cd06e6d761f7ba7d7bc097293c5864c8610eb4d179f4aba27caf45d',
    '.agentic/lib/agentic/status_report_store.py:_routing': 'f4418e8db4c1a075738ed38bed9320f92006fb37a0df7d48fcf6cdc2ffc017f2',
    '.agentic/lib/agentic/upgrade.py:_legacy_routing_policy': 'efbd81448aeda554c871bb57ae9cf115ba503206de680927ae47bbd94d99a5fa',
    '.agentic/scripts/benchmark_native.py:': '894892b8f369eca0480992152ab00c62c93fc14758212fbd5792b12c2277a72f',
    '.agentic/scripts/continuous_controller.py:': '845e1dc1f679f33a5d18df50d12436f21ca6e8efa21db0b3f74d0f9b4bbca4d0',
    '.agentic/scripts/continuous_controller.py:main': 'd0bb5dc95a25fdb7b98b8125744fa78bcd3d45a0756eab753b2ba8fc6493d276',
    '.agentic/scripts/review_loop.py:': '9e2e71e32f9c71af44c92426e8ee1728843ca54630210d8363c5f4a427429bf8',
    '.agentic/scripts/review_loop.py:main': '5e2de212763312f2ebf839f208adc41654c7c196edd51ac65ea649db136e9325',
    '.agentic/scripts/review_loop.py:main.GitAdapter.run': '435092672f46e0112db8fc8522f085653cd1a73574a305cd036c8b1e5f2db319',
    '.agentic/scripts/review_loop.py:main.publisher': '9b76a1a41820aabbfc60493f9bf288eacb70f11b2621b25a0eb779b9ad44419a',
    '.agentic/scripts/review_loop.py:main.republisher': '7211a3cc910b063fe3962f3a9eef79caefc1deb610e11040b4918849f44b4ae0',
    '.agentic/scripts/review_loop.py:main.worker': '520f02ad8bf78b75741fa24327cf3cd0a054823c83b23ac709af83c96f340a79',
    '.agentic/scripts/route_model.py:main': '751a9354121beda19b40c894e34274850f6383374a4233f282511c8bf73e05bc',
    '.agentic/scripts/scheduled_tick.py:run': '61eb73fb4c650101b01de5635a4564d74e793ad629731a65a6334d29112042fe',
    '.agentic/scripts/self_test.py:main': '1899d5953cdd51017268f80072c6a8a7934c406959519d4c74c1a80283a2e0fe',
    '.agentic/scripts/workflow.py:': '129e5fa598d1fdce28fdc6995166689c703d2c87cad58896a8c0c84ce2a391aa',
    'scripts/generate_contracts.py:': '937d2accfbc3d7675300add13f4885a8c0b68bdbf89c1391f92dd61574c16edc',
    'scripts/generate_contracts.py:catalog': '1b229d6e137c8797b95828c2397c96869550a68cf46383425418f20d6f0046fb',
    'scripts/generate_contracts.py:status_report_schemas': '33c4d3457d6c53d2b5f203b000080789187a523510c000dcfc2cae7de64b9bf9',
    'scripts/generate_examples.py:config': '56267254328bdacdc3aba4a21e9a557fcd629ad5b6a4d568d91ce616dd459579',
    'scripts/generate_examples.py:example_bundle': '4ce1ed80d63b6941a41e9f89eabf1a3d541a7611379e09202124fec3e30cf8ed',
    'scripts/generate_examples.py:generate': '5312738ecc4c10064d65501027fae42b93bb0e0bd0fa28f678555695f4a5efde',
    'scripts/generate_review_loop.py:main': '7f5c4a9eef0ca8d0c2e315ebfa3ed9396c20b793285515d4517899a6ae63830f',
    'scripts/validate_archive.py:validate': '0af67cc8d467ddcfcdda25ac6fc8ec0dd2c5af0c1e8418c4382f3838edc475a0',
}

# Installed releases omit source-only generators. Keep the reviewed inventory
# limited to the independently verified receipt's exact shipped membership.
_receipt = Path(__file__).resolve().parents[2] / '.agentic/installed-manifest.json'
if _receipt.is_file():
    _members = json.loads(_receipt.read_text(encoding='utf-8'))['immutable_files']
    REVIEWED_LAUNCH_SITES = {k: v for k, v in REVIEWED_LAUNCH_SITES.items() if k.split(':', 1)[0] in _members}
    REVIEWED_DECISIONS = {k: v for k, v in REVIEWED_DECISIONS.items() if k.split(':', 1)[0] in _members}



if __name__ == '__main__':
    unittest.main()
