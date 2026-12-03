"""Dormant standards consistency checks; no host authentication or activation."""
from copy import deepcopy
from contextlib import contextmanager
from dataclasses import replace
from importlib.abc import MetaPathFinder
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from source_only import COMMITTED_GIT_REASON, committed_git_tuple, skip_unless_source_repo
from agentic import ValidationError, gates, review_loop, review_first_draft
from agentic.canonical import canonical, fingerprint, sha256
from agentic.coding_standards import AcceptedState, Admission, inspect_blob
from agentic.coding_standards_policy import AcceptedStandardsPolicy


ROOT = Path(__file__).resolve().parents[2]
PROJECT = '12345678-1234-4234-9234-123456789abc'
RUN = '12345678-1234-4234-9234-123456789abd'
TIME = '2026-01-01T00:00:00Z'
URI = 'urn:example:evidence'
PATHS = ['src/a.py']
# Frozen directly from this pre-slice commit; never regenerate from HEAD.
PRE_SLICE_COMMIT = 'd452fcf992268a3a657186e8755c0da0f417cc8d'
# Per module: SHA-256, Git blob ID, exact byte length (history/blobs convention).
PRE_SLICE_SOURCES = {
    'review_loop': (
        '2e7690fa287eef7fa2aa68a37a596010eb7bdab0e41b05b56888d09fdcab7f81',
        '54cb9cb00596d0bf40bbbe8af5f50eab9358537c', 49970),
    'review_first_draft': (
        '968197430fae9119d3e070088dcf6ef87548b112fc68601dbd0bbe711ca7332f',
        '6bcb9514ef5940e533e7b5929dff69de99aedf44', 21336),
    'gates': (
        '97444b33f215cc55423eb0e24ce7448351ec84b399ac85fa4862da0b357953af',
        '94d08dabea18070dd596ed86a2817c07c93741d7', 93745),
}


@contextmanager
def unreadable_policy():
    """Make a cold optional-policy import fail, including when already cached."""
    name = 'agentic.coding_standards_policy'

    class UnreadablePolicy(MetaPathFinder):
        def find_spec(self, fullname, path, target=None):
            if fullname == name:
                raise PermissionError('Optional policy module is unreadable')

    with patch.dict(sys.modules), patch.object(sys, 'meta_path', [UnreadablePolicy(), *sys.meta_path]):
        sys.modules.pop(name, None)
        yield


def fixture(role='critic', run_id=RUN, binding=None, paths=None, accepted_config=None, workflow=None):
    paths = PATHS if paths is None else paths
    binding = deepcopy(binding) if binding else dict(project_id=PROJECT, repository_id=123, issue_id='EX-1',
        requirements_hash='a'*64, contract_hash='b'*64, policy_hash='c'*64,
        candidate_id='d'*64)
    config = canonical(accepted_config or dict(project=dict(id=binding['project_id']),
        github=dict(repository_id=binding['repository_id']),
        validation=dict(commands=['python -m lint'])))
    workflow = canonical(workflow) if workflow else b'{"version":"fixture"}'
    binding['policy_hash'] = fingerprint('policy', dict(
        config=json.loads(config), workflow=json.loads(workflow)))
    standard = inspect_blob('docs/code-style.md', '100644', b'Keep exact bytes.\r\n')
    policy = AcceptedStandardsPolicy(admission=Admission.REQUIRE_ACCEPTED,
        accepted_state=AcceptedState.ENABLED, standard=standard,
        default_branch_ref='refs/remotes/origin/main', default_branch_commit='a'*40,
        config_raw=config, workflow_raw=workflow, config_sha256=sha256(config),
        workflow_sha256=sha256(workflow), policy_sha256=binding['policy_hash'],
        blob_oid='b'*40)
    enrollment = dict(commands=[dict(command_index=0,
        command_sha256=sha256(json.loads(config)['validation']['commands'][0].encode('utf-8')),
        covered_paths=paths)], dependencies={})
    snapshot = dict(format='awf-coding-standards-1', project_id=binding['project_id'],
        repository_id=binding['repository_id'], default_branch_ref=policy.default_branch_ref,
        default_branch_commit=policy.default_branch_commit, config_sha256=policy.config_sha256,
        workflow_sha256=policy.workflow_sha256, policy_sha256=policy.policy_sha256,
        project_instructions_sha256=None, path=standard.path, blob_oid=policy.blob_oid,
        content_sha256=standard.content_sha256, byte_count=standard.byte_count,
        word_count=standard.word_count,
        lint_declarations_sha256=fingerprint('coding-standards-lint', enrollment),
        evidence_uri=URI)
    phase = 'BEFORE_WRITE' if role in ('worker', 'amendment') else 'BEFORE_REVIEW'
    read = dict(schema_version=3, record_id=PROJECT, created_at=TIME, producer_id='host',
        run_id=run_id, binding=binding, role=role, phase=phase,
        snapshot_sha256=fingerprint('coding-standards', snapshot),
        read_content_sha256=standard.content_sha256, delivered_at=TIME,
        acknowledged_at=TIME, delivery_receipt_sha256='e'*64, evidence=[URI])
    report = dict(snapshot_sha256=read['snapshot_sha256'],
        read_content_sha256=standard.content_sha256,
        read_evidence=['urn:awf:coding-standards-read:' + sha256(canonical(read))],
        read_phase=phase, status='ADHERES' if paths else 'NOT_APPLICABLE',
        assessed_paths=paths, not_applicable_reason=None if paths else 'No applicable paths',
        deviations=[], lint=[dict(command_index=0,
            command_sha256=enrollment['commands'][0]['command_sha256'], covered_paths=paths,
            status='PASS' if paths else 'NOT_APPLICABLE', exit_code=0 if paths else None,
            validation_evidence=[URI])], lint_not_applicable_reason=None)
    context = dict(policy=policy, snapshot=snapshot,
        limits=dict(max_bytes=32768, max_words=4000, max_path_chars=512),
        lint_enrollment=enrollment, records={run_id: dict(read=read, report=report)})
    return context, binding


def baseline(name):
    if committed_git_tuple(ROOT) is None:
        raise unittest.SkipTest(COMMITTED_GIT_REASON)
    digest, blob, length = PRE_SLICE_SOURCES[name]
    raw = (Path(__file__).resolve().parent / 'fixtures/history/blobs' / digest).read_bytes()
    actual_blob = hashlib.sha1(b'blob ' + str(len(raw)).encode('ascii') + b'\0' + raw).hexdigest()
    if len(raw) != length or sha256(raw) != digest or actual_blob != blob:
        raise AssertionError('Historical fixture integrity mismatch: ' + PRE_SLICE_COMMIT + ':' + name)
    module = types.ModuleType('agentic._awf314_pre_slice_' + name)
    module.__package__ = 'agentic'
    module.__file__ = str(ROOT / '.agentic/lib/agentic' / (name + '.py'))
    exec(compile(raw, module.__file__, 'exec'), module.__dict__)
    return module


class StandardsReviewTests(unittest.TestCase):
    def test_pre_slice_baseline_uses_frozen_bytes_without_git(self):
        with patch(__name__ + '.committed_git_tuple', return_value=('fixture',)), \
                patch('subprocess.run', side_effect=AssertionError('Unexpected Git read')):
            for name in ('review_loop', 'review_first_draft', 'gates'):
                with self.subTest(module=name):
                    self.assertEqual(baseline(name).__package__, 'agentic')

    def test_pre_slice_fixture_corruption_fails_closed(self):
        read_bytes = Path.read_bytes

        def corrupt(path):
            raw = read_bytes(path)
            return raw[:-1] + bytes([raw[-1] ^ 1]) if path.parent.name == 'blobs' else raw

        with patch(__name__ + '.committed_git_tuple', return_value=('fixture',)), \
                patch.object(Path, 'read_bytes', corrupt):
            for name in ('review_loop', 'review_first_draft', 'gates'):
                with self.subTest(module=name), self.assertRaisesRegex(
                        AssertionError, 'Historical fixture integrity mismatch'):
                    baseline(name)

    @skip_unless_source_repo()
    def test_legacy_unreadable_policy_matches_pre_slice_bytes(self):
        report = dict(candidate={}, verdict='APPROVE', reviewed_files=PATHS, findings=[], summary='Reviewed')
        receipt = dict(outcome='CHANGED', changes=[dict(path=PATHS[0], action='modified')],
            tested_tree='a'*40, ignored_untracked=[], summary='Validated')
        old_loop, old_draft = baseline('review_loop'), baseline('review_first_draft')
        calls = [
            ('review_loop', lambda: old_loop.validate_review(report, {}, [], PATHS),
                lambda: review_loop.validate_review(report, {}, [], PATHS)),
            ('review_first_draft', lambda: old_draft.validate_worker_receipt(receipt, allowed_paths=PATHS),
                lambda: review_first_draft.validate_worker_receipt(receipt, allowed_paths=PATHS))]
        for name, before, after in calls:
            with self.subTest(module=name), unreadable_policy():
                self.assertEqual(canonical(before()), canonical(after()))

    def check(self, context, binding, role='critic', paths=None, findings=()):
        return gates.validate_standards_review(context, role=role, binding=binding,
            run_id=RUN, paths=PATHS if paths is None else paths, findings=findings)

    def test_all_roles_and_empty_paths_pass(self):
        for role in ('worker', 'amendment', 'critic', 'specialist'):
            for paths in (PATHS, []):
                with self.subTest(role=role, paths=paths):
                    context, binding = fixture(role, paths=paths)
                    self.assertIsNone(self.check(context, binding, role, paths))

    def test_snapshot_policy_raw_and_descriptor_must_agree(self):
        for field, value in [('content_sha256', '0'*64), ('byte_count', 1),
                ('word_count', 1), ('path', 'docs/other.md'), ('blob_oid', 'c'*40),
                ('default_branch_commit', 'c'*40), ('config_sha256', '0'*64),
                ('workflow_sha256', '0'*64), ('policy_sha256', '0'*64),
                ('project_id', RUN), ('repository_id', 456),
                ('lint_declarations_sha256', '0'*64)]:
            with self.subTest(field=field):
                context, binding = fixture()
                context['snapshot'][field] = value
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
                    self.check(context, binding)
        for field in ('config_raw', 'workflow_raw'):
            context, binding = fixture()
            context['policy'] = replace(context['policy'], **{field: b'{}'})
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
                self.check(context, binding)
        context, binding = fixture()
        context['policy'] = replace(context['policy'], standard=replace(
            context['policy'].standard, raw=b'Changed raw bytes'))
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
            self.check(context, binding)

    def test_read_report_role_phase_binding_and_time(self):
        mutations = [
            ('read', 'role', 'specialist'), ('read', 'phase', 'BEFORE_WRITE'),
            ('read', 'run_id', PROJECT), ('read', 'binding', {}),
            ('read', 'snapshot_sha256', '0'*64), ('read', 'read_content_sha256', '0'*64),
            ('read', 'delivered_at', '2026-01-02T00:00:00Z'),
            ('report', 'snapshot_sha256', '0'*64),
            ('report', 'read_content_sha256', '0'*64),
            ('report', 'read_phase', 'BEFORE_WRITE'), ('report', 'read_evidence', [URI]),
            ('report', 'status', 'UNVERIFIED'), ('report', 'assessed_paths', []),
            ('report', 'assessed_paths', PATHS + ['extra.py'])]
        for kind, field, value in mutations:
            with self.subTest(kind=kind, field=field):
                context, binding = fixture()
                context['records'][RUN][kind][field] = value
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
                    self.check(context, binding)
        context, binding = fixture()
        context['records'].clear()
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
            self.check(context, binding)

    def test_limits_are_explicit_inputs(self):
        for field, value in [('max_bytes', 1), ('max_words', 1), ('max_path_chars', 1)]:
            context, binding = fixture()
            context['limits'][field] = value
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
                self.check(context, binding)
        context, binding = fixture()
        del context['limits']
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
            self.check(context, binding)

    def test_lint_enrollment_command_and_exact_coverage(self):
        for field, value in [('command_index', 1), ('command_sha256', '0'*64),
                ('covered_paths', []), ('covered_paths', PATHS + ['extra.py']),
                ('status', 'UNAVAILABLE'), ('status', 'FAIL'), ('status', 'NOT_APPLICABLE')]:
            with self.subTest(field=field, value=value):
                context, binding = fixture()
                lint = context['records'][RUN]['report']['lint'][0]
                lint[field] = value
                if field == 'status':
                    lint['exit_code'] = 1 if value == 'FAIL' else None
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
                    self.check(context, binding)
        for mode in ('missing', 'duplicate', 'unenrolled'):
            context, binding = fixture()
            lint = context['records'][RUN]['report']['lint']
            if mode == 'missing':
                lint.clear()
                context['records'][RUN]['report']['lint_not_applicable_reason'] = 'Skipped'
            else:
                lint.append(dict(lint[0], command_index=0 if mode == 'duplicate' else 1))
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
                self.check(context, binding)

    def test_lint_enrollment_is_bound_to_accepted_command_indexes_and_dependencies(self):
        for mutation in ('index', 'command', 'dependency', 'duplicate'):
            with self.subTest(mutation=mutation):
                context, binding = fixture()
                enrollment = context['lint_enrollment']
                if mutation == 'index':
                    enrollment['commands'][0]['command_index'] = 1
                elif mutation == 'command':
                    enrollment['commands'][0]['command_sha256'] = '0'*64
                elif mutation == 'dependency':
                    enrollment['dependencies']['../escape'] = '0'*64
                else:
                    enrollment['commands'] *= 2
                context['snapshot']['lint_declarations_sha256'] = fingerprint(
                    'coding-standards-lint', enrollment)
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
                    self.check(context, binding)
        context, binding = fixture()
        context['lint_enrollment']['dependencies']['tools/lint.py'] = 'a'*64
        context['snapshot']['lint_declarations_sha256'] = fingerprint(
            'coding-standards-lint', context['lint_enrollment'])
        record = context['records'][RUN]
        record['read']['snapshot_sha256'] = fingerprint('coding-standards', context['snapshot'])
        record['report']['snapshot_sha256'] = record['read']['snapshot_sha256']
        record['report']['read_evidence'] = [
            'urn:awf:coding-standards-read:' + sha256(canonical(record['read']))]
        self.check(context, binding)

    def test_no_lint_enrollment_and_deviations_preserve_finding_authority(self):
        context, binding = fixture()
        context['lint_enrollment']['commands'] = []
        context['snapshot']['lint_declarations_sha256'] = fingerprint(
            'coding-standards-lint', context['lint_enrollment'])
        record = context['records'][RUN]
        record['read']['snapshot_sha256'] = fingerprint('coding-standards', context['snapshot'])
        report = record['report']
        report.update(snapshot_sha256=record['read']['snapshot_sha256'],
            read_evidence=['urn:awf:coding-standards-read:' + sha256(canonical(record['read']))],
            lint=[], lint_not_applicable_reason='No accepted lint enrollment', status='DEVIATIONS',
            deviations=[dict(id='D1', path=PATHS[0], line=1, rule='Example rule',
                reason='Existing criterion applies', evidence=[URI], finding_id='F1')])
        findings = [dict(id='F1', severity='MINOR', status='OPEN')]
        before = deepcopy(findings)
        self.check(context, binding, findings=findings)
        self.assertEqual(findings, before)
        report['deviations'][0]['finding_id'] = 'unknown'
        with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
            self.check(context, binding, findings=findings)

    def test_compact_critic_and_first_draft_use_same_checks(self):
        candidate = dict(repository_id=123, pr=1, head='a'*40, base='b'*40,
            head_ref='codex/example', base_ref='main')
        report = dict(candidate=candidate, verdict='APPROVE', reviewed_files=PATHS, findings=[], summary='Reviewed')
        receipt = dict(outcome='CHANGED', changes=[dict(path=PATHS[0], action='modified')],
            tested_tree='a'*40, ignored_untracked=[], summary='Validated')
        for role in ('critic', 'worker'):
            context, binding = fixture(role)
            value = report if role == 'critic' else receipt
            value['coding_standards'] = deepcopy(context['records'][RUN]['report'])
            def call():
                if role == 'critic':
                    return review_loop.validate_review(report, candidate, [], PATHS,
                        standards_context=context, standards_binding=binding, run_id=RUN)
                return review_first_draft.validate_worker_receipt(receipt, allowed_paths=PATHS,
                    standards_context=context, standards_binding=binding, run_id=RUN)
            self.assertEqual(call(), [] if role == 'critic' else receipt)
            context['records'][RUN]['report']['assessed_paths'] = []
            with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
                call()

    def test_standards_adherence_does_not_override_existing_finding_gate(self):
        context, binding = fixture()
        candidate = dict(repository_id=123, pr=1, head='a'*40, base='b'*40,
            head_ref='codex/example', base_ref='main')
        report = dict(candidate=candidate, verdict='APPROVE', reviewed_files=PATHS,
            findings=[dict(id='F1', severity='MAJOR', status='OPEN', file=PATHS[0],
                message='Unmet criterion', evidence='', basis='criterion:AC1',
                supersedes=None, code=None)], summary='Reviewed',
            coding_standards=deepcopy(context['records'][RUN]['report']))
        with self.assertRaisesRegex(ValidationError, 'unresolved blocking findings'):
            review_loop.validate_review(report, candidate, [], PATHS, standards_context=context,
                standards_binding=binding, run_id=RUN)

    def test_enrolled_tick_checks_critic_and_amendment_before_accepting_result(self):
        from test_review_loop import FakeDriver, FINDING
        for phase in ('REVIEW', 'AMEND'):
            for invalid in (False, True):
                with self.subTest(phase=phase, invalid=invalid):
                    root = Path(tempfile.gettempdir()) / ('awf314-tick-' + uuid.uuid4().hex)
                    root.mkdir()
                    self.addCleanup(shutil.rmtree, root)
                    store = review_loop.LoopStore(root)
                    self.addCleanup(store.close)
                    config = dict(key='12:7', repository='fixture/project', config_hash='f'*64,
                        max_amendment_cycles=3, max_ci_wait_ticks=2, max_agent_runs=10)
                    context, binding = fixture()
                    class Driver(FakeDriver):
                        def retain(self, role, run_id):
                            part, _ = fixture(role, run_id=run_id, binding=binding)
                            if invalid:
                                part['records'][run_id]['report']['assessed_paths'] = []
                            context.clear()
                            context.update(part)

                        def review(self, candidate, findings, run_id, files):
                            result = super().review(candidate, findings, run_id, files)
                            self.retain('critic', run_id)
                            result['coding_standards'] = deepcopy(context['records'][run_id]['report'])
                            for finding in result['findings']:
                                finding.setdefault('basis', None)
                                finding.setdefault('supersedes', None)
                                finding.setdefault('code', None)
                            self.last_critic_binding['result_sha256'] = sha256(
                                json.dumps(result, sort_keys=True).encode())
                            return result

                        def amend(self, candidate, findings, run_id):
                            result = super().amend(candidate, findings, run_id)
                            self.last_amendment_paths = PATHS
                            self.retain('amendment', run_id)
                            return result
                    driver = Driver()
                    review_loop.enroll(store, config, driver.snapshot())
                    state = store.get(config['key'])
                    state.update(phase=phase, findings=[deepcopy(FINDING)] if phase == 'AMEND' else [])
                    store.save(state)
                    state = review_loop.tick(store, config, driver,
                        standards_context=context, standards_binding=binding)
                    self.assertEqual(state['phase'], 'PAUSED' if invalid else
                        ('AMEND' if phase == 'REVIEW' else 'REVIEW'))
                    if invalid:
                        self.assertEqual(state['reason'], 'REVIEW_LOOP_DRIVER_FAILURE: ValidationError: '
                            'CODING&#95;STANDARDS&#95;REVIEW&#95;INVALID')
                        self.assertIsNotNone(state['inflight'])

    @skip_unless_source_repo()
    def test_legacy_full_compact_cycle_matches_pre_slice_bytes(self):
        from test_review_loop import FakeDriver
        old = baseline('review_loop')
        root = Path(tempfile.gettempdir()) / ('awf314-golden-' + uuid.uuid4().hex)
        root.mkdir()
        self.addCleanup(shutil.rmtree, root)
        store = review_loop.LoopStore(root)
        self.addCleanup(store.close)
        config = dict(key='12:7', repository='fixture/project', config_hash='f'*64,
            max_amendment_cycles=3, max_ci_wait_ticks=2, max_agent_runs=10)
        with patch.object(old, 'now_text', return_value=TIME), \
                patch.object(review_loop, 'now_text', return_value=TIME), \
                patch('uuid.uuid4', return_value=uuid.UUID(PROJECT)):
            review_loop.enroll(store, config, FakeDriver().snapshot())
            initial = store.get(config['key'])
            driver = FakeDriver()
            expected = []
            for _ in range(4):
                state = old.tick(store, config, driver)
                expected.append((canonical(state), Path(state['status_report_path']).read_bytes()))
            for off in (None, dict(policy=AcceptedStandardsPolicy(), snapshot={'invalid': True})):
                store.save(deepcopy(initial))
                driver = FakeDriver()
                actual = []
                for _ in range(4):
                    state = review_loop.tick(store, config, driver, standards_context=off)
                    actual.append((canonical(state), Path(state['status_report_path']).read_bytes()))
                self.assertEqual(expected, actual)
            with unreadable_policy():
                store.save(deepcopy(initial))
                driver = FakeDriver()
                cold_expected = []
                for _ in range(4):
                    state = old.tick(store, config, driver)
                    cold_expected.append((canonical(state), Path(state['status_report_path']).read_bytes()))
                store.save(deepcopy(initial))
                driver = FakeDriver()
                cold_actual = []
                for _ in range(4):
                    state = review_loop.tick(store, config, driver)
                    cold_actual.append((canonical(state), Path(state['status_report_path']).read_bytes()))
                self.assertEqual(cold_expected, cold_actual)

    @skip_unless_source_repo()
    def test_legacy_pre_slice_golden_bytes(self):
        report = dict(candidate={}, verdict='APPROVE', reviewed_files=PATHS, findings=[], summary='Reviewed')
        receipt = dict(outcome='CHANGED', changes=[dict(path=PATHS[0], action='modified')],
            tested_tree='a'*40, ignored_untracked=[], summary='Validated')
        old_loop, old_draft = baseline('review_loop'), baseline('review_first_draft')
        for context in (None, dict(policy=AcceptedStandardsPolicy(), snapshot={'invalid': True}),
                dict(policy=AcceptedStandardsPolicy(accepted_state=AcceptedState.DISABLED)),
                dict(policy=fixture()[0]['policy'], snapshot=None)):
            if context is not None and context.get('policy').accepted_state is AcceptedState.ENABLED:
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_SNAPSHOT_MISSING'):
                    review_loop.validate_review(report, {}, [], PATHS, standards_context=context)
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_SNAPSHOT_MISSING'):
                    review_first_draft.validate_worker_receipt(receipt, allowed_paths=PATHS,
                        standards_context=context)
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_SNAPSHOT_MISSING'):
                    self.check(context, None)
                continue
            self.assertEqual(canonical(old_loop.validate_review(report, {}, [], PATHS)),
                canonical(review_loop.validate_review(report, {}, [], PATHS, standards_context=context)))
            self.assertEqual(canonical(old_draft.validate_worker_receipt(receipt, allowed_paths=PATHS)),
                canonical(review_first_draft.validate_worker_receipt(receipt, allowed_paths=PATHS,
                    standards_context=context)))
            self.check(context, None)
        args = dict(risk_tier=3, worker_model='example', reasoning_effort='high',
            branch='codex/example', tested_tree='a'*40)
        self.assertEqual(old_draft.render_first_draft_body('Contract', **args).encode(),
            review_first_draft.render_first_draft_body('Contract', **args).encode())

    @skip_unless_source_repo()
    def test_native_gate_enrolled_evidence_and_legacy_pre_slice_golden_bytes(self):
        import test_review_policy as native
        from agentic.lifecycle import definition
        native.Fixture.setUpClass()
        item = native.Fixture(methodName='runTest')
        item.setUp()
        self.addCleanup(item.doCleanups)
        native.bind_review_admission(item.bundle)
        registry = native.bind_production_posting_fixture(item.config, item.bundle)
        old_gate = baseline('gates')
        args = (item.config, definition(), item.bundle, item.contracts, native.NOW)
        binding = gates.expected_binding(item.config, definition(), item.bundle)
        paths = [entry['path'] for entry in item.bundle['pr']['file_manifest']]
        context = None
        records = [('worker', item.bundle['worker']), ('critic', item.bundle['critic'])]
        records += [('specialist', record) for record in item.bundle['specialists']]
        for role, record in records:
            part, _ = fixture(role, run_id=record['run_id'], binding=binding, paths=paths,
                accepted_config=item.config, workflow=definition())
            if context is None:
                context = part
            else:
                context['records'].update(part['records'])
        # Deterministic entropy is supplied equally to the pre-slice baseline and candidate;
        # no fields or serialized bytes are removed from either output.
        with patch('uuid.uuid4', return_value=__import__('uuid').UUID(PROJECT)):
            expected = canonical(old_gate.evaluate(*args, posting_collector_registry=registry))
            for off in (None, dict(policy=AcceptedStandardsPolicy(), snapshot={'invalid': True}),
                        dict(policy=context['policy'], snapshot=None)):
                if off is not None and off.get('policy').accepted_state is AcceptedState.ENABLED:
                    with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_SNAPSHOT_MISSING'):
                        gates.evaluate(*args, posting_collector_registry=registry, standards_context=off)
                    continue
                self.assertEqual(expected, canonical(gates.evaluate(*args,
                    posting_collector_registry=registry, standards_context=off)))
            result = gates.evaluate(*args, posting_collector_registry=registry, standards_context=context)
            with unreadable_policy():
                self.assertEqual(canonical(old_gate.evaluate(*args, posting_collector_registry=registry)),
                    canonical(gates.evaluate(*args, posting_collector_registry=registry)))
        self.assertEqual(result['conclusion'], 'READY_FOR_OWNER_AUTHORIZATION')
        self.assertEqual(len(result['gates']), len(json.loads(expected)['gates']))
        self.assertTrue(any('coding_standards:' in uri
            for uri in result['gates']['review_coverage']['evidence']))
        for role, record in records:
            with self.subTest(role=role):
                bad = deepcopy(context)
                bad['records'][record['run_id']]['report']['assessed_paths'] = []
                with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
                    gates.evaluate(*args, posting_collector_registry=registry, standards_context=bad)


if __name__ == '__main__':
    unittest.main()
