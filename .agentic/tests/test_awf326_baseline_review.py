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
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='awf326-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'project'
        self.root.mkdir()
        self.path = Path(self.tmp.name) / 'baseline.json'
        self.context = {'config': deepcopy(CONFIG), 'default_ref': 'refs/remotes/origin/main',
                        'default_commit': COMMIT}
        for fixture in (patch.object(baseline, 'accepted_context', return_value=self.context),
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
                         'qualification_agent', 'controller_main'})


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
        aliases = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for item in node.names:
                    aliases.setdefault(item.asname or item.name, set()).add(item.name.rsplit('.', 1)[-1])

        def names(node):
            if isinstance(node, ast.Name):
                return {node.id} | aliases.get(node.id, set())
            if isinstance(node, ast.Attribute):
                return {node.attr}
            if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
                return {node.slice.value} if isinstance(node.slice.value, str) else set()
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == 'getattr' and len(node.args) > 1
                    and isinstance(node.args[1], ast.Constant)):
                return {node.args[1].value}
            return set()

        # Retain all bindings so reassignment cannot conceal a launch alias.
        changed = True
        while changed:
            changed = False
            for node in ast.walk(tree):
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if isinstance(target, ast.Name):
                            before = aliases.setdefault(target.id, set())
                            extra = names(node.value) - before
                            if extra:
                                before.update(extra)
                                changed = True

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

            def visit_Call(self, node):
                for name in names(node.func) & LAUNCH_NAMES:
                    key = relative + ':' + '.'.join(self.scope) + ':' + name
                    calls.setdefault(key, []).append(node.lineno)
                self.generic_visit(node)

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
    '.agentic/lib/agentic/continuous_controller.py:production_controller_cycle:dispatch_ticket':
        'GATED: planning blocks development; pending launch repeats worker_status before begin_dispatch.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.agent:_launch_agent':
        'DELEGATED: worker callers are HostDriver.amend through gated tick; HostDriver.review is reviewer-only.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.qualification_agent:_launch_agent':
        'NON-DEVELOPMENT: disposable isolation probes have no development ticket or product work.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.first_draft_worker:_launch_agent':
        'DELEGATED: only production caller is the gated first-draft CLI worker callback.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.review:agent':
        'NON-DEVELOPMENT: constant critic role; independent review, including baseline review, remains available.',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.amend:agent':
        'DELEGATED: only production caller is the gated AMEND decision in tick.',
    '.agentic/lib/agentic/review_first_draft.py:run_first_draft:worker':
        'DELEGATED: host callback supplied only by first-draft CLI; callback gates immediately before primitive.',
    '.agentic/lib/agentic/review_loop.py:tick:amend':
        'GATED: AMEND checks worker_status and returns PAUSED before run reservation if blocked.',
    '.agentic/lib/agentic/review_qualification.py:_probe_agent:qualification_agent':
        'NON-DEVELOPMENT: explicitly confirmed disposable qualification work; no development dispatch.',
    '.agentic/scripts/continuous_controller.py:main:production_controller_cycle':
        'DELEGATED: constructs repository-bound BaselineGate; library gates planning and launch.',
    '.agentic/scripts/review_loop.py:main:tick':
        'DELEGATED: supplies external BaselineGate; scheduled AMEND decision in tick enforces it.',
    '.agentic/scripts/review_loop.py:main.worker:first_draft_worker':
        'GATED: require_development_dispatch precedes primitive in the actual worker callback.',
    '.agentic/scripts/review_loop.py:main:run_first_draft':
        'DELEGATED: passes gated worker callback; publication-only recovery does not launch development.',
    '.agentic/scripts/workflow.py::controller_main':
        'DELEGATED: workflow.py controller uses the same gated controller CLI; other commands launch no workers.',
}

REVIEWED_DECISIONS = {
    '.agentic/lib/agentic/continuous_controller.py:production_controller_cycle': 'fc8d1ae6068e8f26bbc9b9345c3650f010f2b63c4ac5a31bf1c8ddcdcb634b19',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.agent': 'eda23b1041c74f8142c2c6661ebb37693f9ad78eec5bcacaa1146ebb559c362b',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.amend': 'edb7790c6531694d1caa52fb073841491ce4ee8c8bbbd22ccaf644a68abe42ca',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.first_draft_worker': '8c661e2147ec3e09662be607db00c8d1d7828dbf40f635bd5cb6046ffaf3276f',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.qualification_agent': 'f6916ff6479663d97aad0a6021e2a00a5e2b5280bc0b1ee7e8a7918a685d2fcb',
    '.agentic/lib/agentic/providers/github_review_host.py:HostDriver.review': 'e8f974564cc9e029c228a96ea2563c253c2a7b6edc80447d9004afd6ecced3f1',
    '.agentic/lib/agentic/review_first_draft.py:run_first_draft': '13d766ca0bdc9f7aba1d73b81680ac32621200e6c1122366c60d841098550c7c',
    '.agentic/lib/agentic/review_loop.py:tick': '2e07f39c6e789f0b7953ff26aed6bde7c8f4a78b8f11bf9249bb97216b84d41c',
    '.agentic/lib/agentic/review_qualification.py:_probe_agent': 'd0f1cdda4071c7af7e76e339e416806d3a166806b1874ee28289a8f40930ce39',
    '.agentic/scripts/continuous_controller.py:main': 'd0bb5dc95a25fdb7b98b8125744fa78bcd3d45a0756eab753b2ba8fc6493d276',
    '.agentic/scripts/review_loop.py:main': 'afabb5222f2524a4cb771b55f78e025a6da26ab99c23ed118510f5029f9379fe',
    '.agentic/scripts/review_loop.py:main.worker': '520f02ad8bf78b75741fa24327cf3cd0a054823c83b23ac709af83c96f340a79',
    '.agentic/scripts/workflow.py:': '129e5fa598d1fdce28fdc6995166689c703d2c87cad58896a8c0c84ce2a391aa',
}


if __name__ == '__main__':
    unittest.main()
