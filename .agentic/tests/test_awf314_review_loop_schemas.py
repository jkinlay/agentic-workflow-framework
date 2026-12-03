"""Dormant compact standards reports and frozen slice-6 legacy behavior."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import shutil
import tempfile
import types
import unittest
import uuid

from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from agentic import ValidationError, review_loop, review_first_draft
from agentic.canonical import canonical
from agentic.coding_standards import AcceptedState
from agentic.coding_standards_policy import AcceptedStandardsPolicy
from test_awf314_standards_review import fixture, unreadable_policy, RUN, PATHS


ROOT = Path(__file__).resolve().parents[2]
CANDIDATE = dict(repository_id=123, pr=1, head='a'*40, base='b'*40,
                 head_ref='codex/example', base_ref='main')
PRE_SLICE_COMMIT = 'c2c6d15207ac695f9a760f19685c7eec219fbad3'
FROZEN = {
    'review_loop': ('0c84e0acb0ee5ddbf2243a578868eb310ad0ada1e2769525efb3cd4a232f2f0c',
                    '155414e41252966788e644a9f24f2461d75c5d81', 50839),
    'review_first_draft': ('cef8098bf249fc7c1880648173015c26f2628925e4e8083bb8caa27507139ed7',
                           '395108d1375ab818d112a666384d900ff298635f', 22024),
    'worker': ('cb6f0e3c2a57810b62a627492216a3d5a0739f0d159cb389b36007f8fcaffe9a',
               '04e79be2fd84c7f95d42923e334b0ff883ff3988', 930),
    'critic': ('15b6e4ae4d318eb0c7dfbfb385c7272a777b3c6ac496a210c5e02eebe85f61b7',
               'ab0b186489af4f6d80c4047a7650de2e83277de8', 3728),
    'first-draft-worker': ('b4d72f6c8ae7f81a54dd1b0e2349fe26f206c141831bec09c6eecb39e3565713',
                           '108a75b28ec673818d6ec84d2106b21e11278d63', 944),
}


def frozen(name):
    digest, blob, length = FROZEN[name]
    raw = (Path(__file__).parent / 'fixtures/history/blobs' / digest).read_bytes()
    actual_blob = hashlib.sha1(b'blob ' + str(len(raw)).encode('ascii') + b'\0' + raw).hexdigest()
    if (len(raw), hashlib.sha256(raw).hexdigest(), actual_blob) != (length, digest, blob):
        raise AssertionError('Frozen fixture integrity mismatch: ' + PRE_SLICE_COMMIT + ':' + name)
    return raw


def baseline(name):
    module = types.ModuleType('agentic._awf314_slice6_' + name)
    module.__package__ = 'agentic'
    module.__file__ = str(ROOT / '.agentic/lib/agentic' / (name + '.py'))
    exec(compile(frozen(name), module.__file__, 'exec'), module.__dict__)
    return module


def record(kind):
    if kind == 'critic':
        return dict(candidate=deepcopy(CANDIDATE), verdict='APPROVE', reviewed_files=PATHS,
                    findings=[], summary='Reviewed')
    if kind == 'worker':
        return dict(candidate=deepcopy(CANDIDATE), outcome='CHANGED', summary='Validated')
    return dict(outcome='CHANGED', changes=[dict(path=PATHS[0], action='modified')],
                tested_tree='a'*40, ignored_untracked=[], summary='Validated')


def validate(kind, value, context=None, binding=None, module=None):
    kwargs = dict(standards_context=context, standards_binding=binding, run_id=RUN)
    if kind == 'critic':
        return (module or review_loop).validate_review(value, CANDIDATE, [], PATHS, **kwargs)
    if kind == 'worker':
        return review_loop.validate_worker_result(value, CANDIDATE, paths=PATHS, **kwargs)
    return (module or review_first_draft).validate_worker_receipt(value, allowed_paths=PATHS, **kwargs)


def outcome(call):
    try:
        return ('return', canonical(call()))
    except Exception as exc:
        return ('raise', type(exc).__name__, str(exc))


class CompactStandardsTests(unittest.TestCase):
    def test_first_draft_retains_enabled_report_before_publication(self):
        root = Path(tempfile.gettempdir()) / ('awf314-compact-' + uuid.uuid4().hex)
        root.mkdir()
        self.addCleanup(shutil.rmtree, root)
        store = review_loop.LoopStore(root)
        self.addCleanup(store.close)
        config = dict(key='123:0', repository_id=123, repository='fixture/project',
                      config_hash='f'*64, max_agent_runs=10, allowed_paths=PATHS)
        context = {}
        binding = fixture('worker')[1]

        def worker(run_id):
            part, _ = fixture('worker', run_id=run_id, binding=binding)
            context.update(part)
            value = record('first-draft-worker')
            value['coding_standards'] = deepcopy(context['records'][run_id]['report'])
            return value

        def publisher(value):
            self.assertEqual(store.get('123:0')['first_draft_worker_receipt'], value)
            raise RuntimeError('synthetic publisher stop')

        with self.assertRaisesRegex(RuntimeError, 'synthetic publisher stop'):
            review_first_draft.run_first_draft(store, config, worker=worker,
                publisher=publisher, observe_pr=lambda _: self.fail('unexpected observation'),
                standards_context=context, standards_binding=binding)
        self.assertIn('coding_standards', store.get('123:0')['first_draft_worker_receipt'])

    def test_enabled_reports_match_host_evidence_for_all_compact_roles(self):
        for kind, role in [('critic', 'critic'), ('worker', 'amendment'),
                           ('first-draft-worker', 'worker')]:
            with self.subTest(kind=kind):
                context, binding = fixture(role)
                value = record(kind)
                value['coding_standards'] = deepcopy(context['records'][RUN]['report'])
                before = deepcopy((value, context))
                result = validate(kind, value, context, binding)
                self.assertEqual(result, [] if kind == 'critic' else value)
                self.assertEqual((value, context), before)
                del value['coding_standards']
                with self.assertRaises(ValidationError):
                    validate(kind, value, context, binding)

    def test_disabled_report_and_finding_keys_are_refused_without_policy_import(self):
        enabled, binding = fixture()
        contexts = [None, dict(policy=AcceptedStandardsPolicy()),
                    dict(policy=AcceptedStandardsPolicy(accepted_state=AcceptedState.DISABLED)),
                    dict(policy=enabled['policy'], snapshot=None)]
        with unreadable_policy():
            for context in contexts:
                for kind in ('critic', 'worker', 'first-draft-worker'):
                    with self.subTest(kind=kind, context=context):
                        value = record(kind)
                        value['coding_standards'] = enabled['records'][RUN]['report']
                        with self.assertRaises(ValidationError):
                            validate(kind, value, context, binding)
                value = record('critic')
                value['findings'] = [dict(id='F1', severity='MINOR', status='OPEN',
                    file=PATHS[0], message='Deviation', evidence='',
                    code='CODING_STANDARDS_NON_ADHERENCE')]
                with self.assertRaises(ValidationError):
                    validate('critic', value, context, binding)

    def test_enabled_finding_code_preserves_severity_and_basis_rules(self):
        context, binding = fixture()
        value = record('critic')
        value['coding_standards'] = deepcopy(context['records'][RUN]['report'])
        item = dict(id='F1', severity='MINOR', status='OPEN', file=PATHS[0],
                    message='Deviation', evidence='', basis=None, supersedes=None,
                    code='CODING_STANDARDS_NON_ADHERENCE')
        value['findings'] = [item]
        self.assertEqual(validate('critic', value, context, binding), [item])
        item['code'] = None
        self.assertEqual(validate('critic', value, context, binding), [item])
        for code in ('', 'INDEPENDENCE', True):
            item['code'] = code
            with self.assertRaises(ValidationError):
                validate('critic', value, context, binding)
        item.update(code='CODING_STANDARDS_NON_ADHERENCE', severity='MAJOR')
        with self.assertRaises(ValidationError):
            validate('critic', value, context, binding)
        item['basis'] = 'criterion:AC1'
        with self.assertRaisesRegex(ValidationError, 'unresolved blocking findings'):
            validate('critic', value, context, binding)

    def test_malformed_and_unbound_reports_are_refused(self):
        mutations = [lambda r: r.update(snapshot_sha256='0'*64),
                     lambda r: r.update(read_content_sha256='0'*64),
                     lambda r: r.update(read_evidence=['urn:example:wrong']),
                     lambda r: r.update(read_phase='WRONG'),
                     lambda r: r.update(assessed_paths=[]),
                     lambda r: r.update(authority=True),
                     lambda r: r.pop('lint'),
                     lambda r: r['lint'][0].update(command_sha256='0'*64),
                     lambda r: r.update(lint=[dict(r['lint'][0], extra=True)])]
        for kind, role in [('critic', 'critic'), ('worker', 'amendment'),
                           ('first-draft-worker', 'worker')]:
            for mutation in mutations:
                context, binding = fixture(role)
                value = record(kind)
                value['coding_standards'] = deepcopy(context['records'][RUN]['report'])
                mutation(value['coding_standards'])
                with self.subTest(kind=kind, mutation=mutations.index(mutation)):
                    with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS'):
                        validate(kind, value, context, binding)
            for bad in (None, [], {}, 'claimed'):
                value['coding_standards'] = bad
                with self.assertRaises(ValidationError):
                    validate(kind, value, context, binding)

    def test_matching_but_invalid_host_and_model_reports_and_total_cap_refused(self):
        for kind, role in [('critic', 'critic'), ('worker', 'amendment'),
                           ('first-draft-worker', 'worker')]:
            for mutation in ('phase', 'run', 'lint', 'oversize'):
                context, binding = fixture(role)
                value = record(kind)
                if mutation == 'phase':
                    context['records'][RUN]['read']['phase'] = 'WRONG'
                elif mutation == 'run':
                    context['records'][RUN]['read']['run_id'] = 'invalid'
                elif mutation == 'lint':
                    context['records'][RUN]['report']['lint'][0]['covered_paths'] = []
                else:
                    value['summary'] = 'x' * (1024*1024)
                value['coding_standards'] = context['records'][RUN]['report']
                with self.subTest(kind=kind, mutation=mutation):
                    with self.assertRaises(ValidationError):
                        validate(kind, value, context, binding)

    def test_absent_mode_validator_outputs_and_failures_match_frozen_head(self):
        for kind, name in [('critic', 'review_loop'), ('first-draft-worker', 'review_first_draft')]:
            old = baseline(name)
            values = [record(kind), {}, dict(record(kind), unexpected=True),
                      dict(record(kind), summary=''), dict(record(kind), coding_standards={})]
            if kind == 'critic':
                values += [dict(record(kind), verdict='UNKNOWN'),
                           dict(record(kind), reviewed_files=[]),
                           dict(record(kind), findings=[dict(id='F1', severity='MAJOR',
                               status='OPEN', file=PATHS[0], message='Unmet', evidence='')])]
            else:
                values += [dict(record(kind), changes=[]), dict(record(kind), tested_tree='bad')]
            for value in values:
                expected = outcome(lambda: validate(kind, value, module=old))
                with unreadable_policy():
                    self.assertEqual(expected, outcome(lambda: validate(kind, value)))
                for context in (dict(policy=AcceptedStandardsPolicy()),
                                dict(policy=AcceptedStandardsPolicy(accepted_state=AcceptedState.DISABLED))):
                    with unreadable_policy():
                        self.assertEqual(expected, outcome(lambda: validate(kind, value, context)))

    def test_legacy_schema_validation_outputs_and_shape_match_frozen_head(self):
        for kind in ('critic', 'worker', 'first-draft-worker'):
            old = json.loads(frozen(kind))
            new = json.loads((ROOT / '.agentic/review-loop' / (kind+'-result.schema.json')).read_bytes())
            self.assertEqual(frozen(kind), (ROOT / '.agentic/review-loop' /
                (kind+'-result.schema.json')).read_bytes())
            for value in (record(kind), {}, dict(record(kind), summary=None),
                          dict(record(kind), extra=True)):
                def errors(schema):
                    return canonical([dict(path=list(e.path), schema_path=list(e.schema_path),
                        message=e.message) for e in Draft202012Validator(schema).iter_errors(value)])
                self.assertEqual(errors(old), errors(new))

    def test_all_compact_variants_require_every_declared_property(self):
        def check(schema):
            if isinstance(schema, dict):
                if schema.get('type') == 'object':
                    self.assertEqual(set(schema['properties']), set(schema['required']))
                    self.assertFalse(schema['additionalProperties'])
                for value in schema.values():
                    check(value)
            elif isinstance(schema, list):
                for value in schema:
                    check(value)
        for kind in ('critic', 'worker', 'first-draft-worker'):
            for suffix in ('', '.standards'):
                schema = json.loads((ROOT / '.agentic/review-loop' /
                    (kind + '-result' + suffix + '.schema.json')).read_bytes())
                check(schema)
                Draft202012Validator.check_schema(schema)

    def test_matching_malformed_candidate_is_refused_by_enabled_schema(self):
        for kind, role in [('critic', 'critic'), ('worker', 'amendment')]:
            context, binding = fixture(role)
            for candidate in ({}, dict(CANDIDATE, extra=True),
                              dict(CANDIDATE, repository_id=True)):
                value = record(kind)
                value['candidate'] = candidate
                value['coding_standards'] = deepcopy(context['records'][RUN]['report'])
                with self.subTest(kind=kind, candidate=candidate):
                    with self.assertRaisesRegex(ValidationError, 'CODING_STANDARDS_SCHEMA_INVALID'):
                        if kind == 'critic':
                            review_loop.validate_review(value, candidate, [], PATHS,
                                standards_context=context, standards_binding=binding, run_id=RUN)
                        else:
                            review_loop.validate_worker_result(value, candidate, paths=PATHS,
                                standards_context=context, standards_binding=binding, run_id=RUN)

    def test_schema_selection_and_enabled_exact_validation(self):
        for kind, role in [('critic', 'critic'), ('worker', 'amendment'),
                           ('first-draft-worker', 'worker')]:
            context, binding = fixture(role)
            legacy = ROOT / '.agentic/review-loop' / (kind + '-result.schema.json')
            with unreadable_policy():
                self.assertEqual(legacy, review_loop.compact_result_schema_path(kind))
            self.assertEqual(legacy.with_name(kind + '-result.standards.schema.json'),
                             review_loop.compact_result_schema_path(kind, context))
            value = record(kind)
            value['coding_standards'] = deepcopy(context['records'][RUN]['report'])
            mutations = [lambda r: r.update(extra=True),
                         lambda r: r.pop('coding_standards')]
            if kind != 'first-draft-worker':
                mutations += [lambda r: r['candidate'].update(extra=True),
                              lambda r: r['candidate'].pop('pr'),
                              lambda r: r['candidate'].update(repository_id=True)]
            if kind == 'critic':
                item = dict(id='F1', severity='MINOR', status='OPEN', file=PATHS[0],
                            message='Note', evidence='', basis=None, supersedes=None, code=None)
                value['findings'] = [item]
                self.assertEqual(validate(kind, value, context, binding), [item])
                mutations += [lambda r: r['findings'][0].pop('code'),
                              lambda r: r['findings'][0].pop('basis'),
                              lambda r: r['findings'][0].pop('supersedes')]
            for mutation in mutations:
                bad = deepcopy(value)
                mutation(bad)
                with self.subTest(kind=kind, mutation=mutations.index(mutation)):
                    with self.assertRaises(ValidationError):
                        validate(kind, bad, context, binding)

    def test_generated_report_shapes_are_closed_and_role_bound(self):
        for kind, role in [('critic', 'critic'), ('worker', 'amendment'),
                           ('first-draft-worker', 'worker')]:
            schema = json.loads((ROOT / '.agentic/review-loop' / (kind+'-result.standards.schema.json')).read_bytes())
            Draft202012Validator.check_schema(schema)
            nested = schema['properties']['coding_standards']
            report = fixture(role)[0]['records'][RUN]['report']
            validator = Draft202012Validator(nested)
            self.assertTrue(validator.is_valid(report))
            value = record(kind)
            if 'candidate' in value:
                value['candidate'] = dict(repository_id=123, pr=1, head='a'*40,
                                         base='b'*40, head_ref='codex/example', base_ref='main')
            value['coding_standards'] = report
            self.assertTrue(Draft202012Validator(schema).is_valid(value))
            for bad in (dict(report, snapshot_sha256='bad'), dict(report, extra=True),
                        dict(report, read_phase='BEFORE_WRITE' if role == 'critic' else 'BEFORE_REVIEW')):
                self.assertFalse(validator.is_valid(bad))


if __name__ == '__main__':
    unittest.main()
