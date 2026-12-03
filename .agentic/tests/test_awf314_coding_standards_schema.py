"""Isolated schema tests; no registration in the shipped catalog."""
from contextlib import ExitStack
import copy
import hashlib
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from agentic import ValidationError
from agentic.canonical import canonical
from agentic import coding_standards_schema as schemas


PROJECT = '12345678-1234-4234-9234-123456789abc'
RUN = '12345678-1234-4234-9234-123456789abd'
DIGEST = 'a' * 64
TIME = '2026-01-01T00:00:00Z'
URI = 'urn:example:retained-evidence'
PATH = 'docs/CODING_STANDARDS.md'


def descriptor():
    return dict(format='awf-coding-standards-1', project_id=PROJECT,
                repository_id=123, default_branch_ref='refs/remotes/origin/main',
                default_branch_commit='b' * 40, config_sha256=DIGEST,
                workflow_sha256=DIGEST, policy_sha256=DIGEST,
                project_instructions_sha256=None, path=PATH, blob_oid='c' * 40,
                content_sha256=hashlib.sha256(b'Rules\r\n').hexdigest(),
                byte_count=7, word_count=1, lint_declarations_sha256=DIGEST,
                evidence_uri=URI)


def binding():
    return dict(project_id=PROJECT, repository_id=123, issue_id='EX-1',
                requirements_hash=DIGEST, contract_hash=DIGEST,
                policy_hash=DIGEST, candidate_id=DIGEST)


def read_record():
    return dict(schema_version=3, record_id=PROJECT, created_at=TIME,
                producer_id='example-host', run_id=RUN, binding=binding(),
                role='worker', phase='BEFORE_WRITE', snapshot_sha256=DIGEST,
                read_content_sha256=DIGEST, delivered_at=TIME,
                acknowledged_at=TIME, delivery_receipt_sha256=DIGEST,
                evidence=[URI])


def report():
    return dict(snapshot_sha256=DIGEST, read_content_sha256=DIGEST,
                read_evidence=[URI], read_phase='BEFORE_WRITE', status='ADHERES',
                assessed_paths=['src/code.py'], not_applicable_reason=None,
                deviations=[], lint=[], lint_not_applicable_reason='No enrolled lint.')


class SchemaTests(unittest.TestCase):
    def validate(self, name, value):
        return schemas.validate_document('coding-standards-' + name, value)

    def reject(self, name, value):
        with self.assertRaises(ValidationError):
            self.validate(name, value)

    def test_closed_builders_validate_in_isolated_registry(self):
        catalog = schemas.schema_catalog()
        self.assertEqual({'coding-standards-snapshot', 'coding-standards-read',
                          'coding-standards-report'}, set(catalog))
        registry = Registry().with_resources((value['$id'], Resource.from_contents(value))
                                             for value in catalog.values())
        for name, example in [('snapshot', descriptor()), ('read', read_record()),
                              ('report', report())]:
            schema = catalog['coding-standards-' + name]
            Draft202012Validator.check_schema(schema)
            Draft202012Validator(schema, registry=registry).validate(example)
            self.assertEqual(example, self.validate(name, example))
            self.assertFalse(schema['additionalProperties'])
            self.assertEqual(set(schema['properties']), set(schema['required']))
        self.assertEqual(catalog['coding-standards-snapshot'], schemas.descriptor_schema())
        self.assertEqual(catalog['coding-standards-read'], schemas.read_schema())
        self.assertEqual(catalog['coding-standards-report'], schemas.report_schema())

    def test_every_required_field_and_unknown_field_refused(self):
        for name, example in [('snapshot', descriptor()), ('read', read_record()), ('report', report())]:
            for key in example:
                value = copy.deepcopy(example)
                del value[key]
                with self.subTest(name=name, key=key):
                    self.reject(name, value)
            self.reject(name, dict(example, authority=True))
        for extra in ('head_sha', 'authority', 'accepted'):
            value = read_record()
            value['binding'][extra] = True
            self.reject('read', value)

    def test_descriptor_identity_digest_bounds_and_types(self):
        invalid = {'format': ['other'], 'project_id': ['bad', PROJECT.upper()],
                   'repository_id': [0, -1, True, 1.0, 2**53],
                   'default_branch_commit': ['b' * 39, 'B' * 40, 'z' * 64],
                   'blob_oid': ['c' * 63, 'C' * 64],
                   'content_sha256': ['a' * 63, 'A' * 64],
                   'byte_count': [0, 32769, True, 1.0],
                   'word_count': [0, 4001, False],
                   'project_instructions_sha256': ['', False],
                   'evidence_uri': ['file:///private', 'https://host/a b', 'relative']}
        for key, values in invalid.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.reject('snapshot', dict(descriptor(), **{key: value}))
        for size in (1, 32768):
            self.validate('snapshot', dict(descriptor(), byte_count=size))
        for size in (1, 4000):
            self.validate('snapshot', dict(descriptor(), word_count=size))
        self.validate('snapshot', dict(descriptor(), blob_oid='c' * 64,
                                      default_branch_commit='b' * 64,
                                      project_instructions_sha256=DIGEST))

    def test_path_and_default_ref_spelling(self):
        for path in ('../rules', 'x//rules', 'x\\rules', 'x:rules', 'NUL.md',
                     'rules.', '.GiT/rules', '.AGENTIC/rules', 'AGENTS.md',
                     'x\x7f', 'x' * 513):
            with self.subTest(path=path):
                self.reject('snapshot', dict(descriptor(), path=path))
        for ref in ('main', 'refs/heads/main', 'refs/remotes/other/main',
                    'refs/remotes/origin/', 'refs/remotes/origin/a..b',
                    'refs/remotes/origin/a.lock', 'refs/remotes/origin/.hidden',
                    'refs/remotes/origin/a@{b', 'refs/remotes/origin/x y',
                    'refs/remotes/origin/x\\y', 'refs/remotes/origin/a//b'):
            self.reject('snapshot', dict(descriptor(), default_branch_ref=ref))
        self.validate('snapshot', dict(descriptor(), default_branch_ref='refs/remotes/origin/release/v1'))

    def test_digest_fields_require_exact_lowercase_sha256(self):
        examples = [
            ('snapshot', descriptor(), [(key,) for key in (
                'config_sha256', 'workflow_sha256', 'policy_sha256',
                'project_instructions_sha256', 'content_sha256',
                'lint_declarations_sha256')]),
            ('read', read_record(), [(key,) for key in (
                'snapshot_sha256', 'read_content_sha256', 'delivery_receipt_sha256')]
             + [('binding', key) for key in (
                 'requirements_hash', 'contract_hash', 'policy_hash', 'candidate_id')]),
            ('report', dict(report(), lint=[self.lint()], lint_not_applicable_reason=None),
             [('snapshot_sha256',), ('read_content_sha256',),
              ('lint', 0, 'command_sha256')]),
        ]
        for name, example, paths in examples:
            for path in paths:
                for digest in (DIGEST, DIGEST + '\n', 'a' * 65, DIGEST.upper()):
                    with self.subTest(name=name, path=path, digest=repr(digest)):
                        value = copy.deepcopy(example)
                        target = value
                        for key in path[:-1]:
                            target = target[key]
                        target[path[-1]] = digest
                        if digest == DIGEST:
                            self.validate(name, value)
                        else:
                            self.reject(name, value)

    def test_object_ids_require_exact_lowercase_git_lengths(self):
        for field in ('default_branch_commit', 'blob_oid'):
            for size in (40, 64):
                oid = 'c' * size
                self.validate('snapshot', dict(descriptor(), **{field: oid}))
                for invalid in (oid + '\n', oid + 'c', oid.upper()):
                    with self.subTest(field=field, size=size, oid=repr(invalid)):
                        self.reject('snapshot', dict(descriptor(), **{field: invalid}))

    def test_role_phase_run_and_time_binding_shape(self):
        for role in ('worker', 'amendment', 'critic', 'specialist'):
            phase = 'BEFORE_WRITE' if role in ('worker', 'amendment') else 'BEFORE_REVIEW'
            value = dict(read_record(), role=role, phase=phase)
            self.validate('read', value)
            self.reject('read', dict(value, phase='BEFORE_REVIEW' if phase == 'BEFORE_WRITE' else 'BEFORE_WRITE'))
        for key, invalid in [('role', 'controller'), ('run_id', 'run'),
                             ('schema_version', 2), ('created_at', 'yesterday'),
                             ('delivered_at', '2026-01-01T00:00:00'),
                             ('delivery_receipt_sha256', 'a' * 40)]:
            self.reject('read', dict(read_record(), **{key: invalid}))

    def test_evidence_and_path_array_bounds(self):
        for field, name, example in [('evidence', 'read', read_record()),
                                     ('read_evidence', 'report', report())]:
            for bad in ([], [URI, URI], ['relative'], [f'urn:example:{n}' for n in range(17)]):
                self.reject(name, dict(example, **{field: bad}))
            self.validate(name, dict(example, **{field: [f'urn:example:{n}' for n in range(16)]}))
        for paths in (['../code'], ['src/code.py', 'src/code.py'], ['x\x7f'], ['x' * 513],
                      [f'x/{n}' for n in range(4097)]):
            self.reject('report', dict(report(), assessed_paths=paths))
        self.validate('report', dict(report(), assessed_paths=['.agentic/lib/example.py']))
        self.validate('report', dict(report(), assessed_paths=[f'x/{n}' for n in range(4096)]))

    def deviation(self):
        return dict(id='D1', path='src/code.py', line=1, rule='Use names.',
                    reason='Retain compatibility.', evidence=[URI], finding_id='F1')

    def lint(self):
        return dict(command_index=0, command_sha256=DIGEST, covered_paths=['src/code.py'],
                    status='PASS', exit_code=0, validation_evidence=[URI])

    def test_report_status_and_closed_deviations(self):
        deviation = self.deviation()
        value = dict(report(), status='DEVIATIONS', deviations=[deviation])
        self.validate('report', value)
        self.reject('report', dict(value, status='ADHERES'))
        self.reject('report', dict(value, deviations=[]))
        for field, bad in [('id', 'x' * 129), ('line', 0), ('line', True),
                           ('rule', 'x' * 1025), ('reason', ''), ('reason', 'x' * 2049),
                           ('finding_id', 'x' * 129), ('path', '../code'),
                           ('evidence', []), ('authority', True)]:
            self.reject('report', dict(value, deviations=[dict(deviation, **{field: bad})]))
        for field in deviation:
            changed = dict(deviation)
            del changed[field]
            self.reject('report', dict(value, deviations=[changed]))
        self.validate('report', dict(value, deviations=[dict(deviation, line=None, finding_id=None)]))
        self.validate('report', dict(value, deviations=[dict(deviation, id=f'D{n}') for n in range(256)]))
        self.reject('report', dict(value, deviations=[deviation] * 257))
        self.reject('report', dict(report(), status='PASS'))
        self.validate('report', dict(report(), status='UNVERIFIED'))
        self.reject('report', dict(report(), status='NOT_APPLICABLE'))
        self.validate('report', dict(report(), status='NOT_APPLICABLE', assessed_paths=[],
                                     not_applicable_reason='Only documentation changed.'))
        self.reject('report', dict(report(), not_applicable_reason='x' * 1025))

    def test_closed_lint_command_and_result_bounds(self):
        lint = self.lint()
        value = dict(report(), lint=[lint], lint_not_applicable_reason=None)
        self.validate('report', value)
        for field, bad in [('command_index', -1), ('command_index', 256),
                           ('command_index', True), ('command_sha256', 'bad'),
                           ('covered_paths', ['../code']), ('exit_code', True),
                           ('validation_evidence', []), ('command', 'candidate command')]:
            self.reject('report', dict(value, lint=[dict(lint, **{field: bad})]))
        for field in lint:
            changed = dict(lint)
            del changed[field]
            self.reject('report', dict(value, lint=[changed]))
        self.validate('report', dict(value, lint=[dict(lint, command_index=255)] * 32))
        self.reject('report', dict(value, lint=[lint] * 33))
        self.reject('report', dict(value, lint_not_applicable_reason='not absent'))
        self.reject('report', dict(report(), lint_not_applicable_reason=None))
        for status, code in [('PASS', 1), ('FAIL', 0), ('UNAVAILABLE', 0), ('NOT_APPLICABLE', 0)]:
            self.reject('report', dict(value, lint=[dict(lint, status=status, exit_code=code)]))
        for status, code in [('FAIL', 2), ('UNAVAILABLE', None), ('NOT_APPLICABLE', None)]:
            self.validate('report', dict(value, lint=[dict(lint, status=status, exit_code=code)]))

    def test_serialized_total_cap_and_non_json_types(self):
        value = dict(report(), assessed_paths=[f'{n}/' + 'x' * 500 for n in range(2200)])
        self.assertGreater(len(canonical(value)), 1024 * 1024)
        self.reject('report', value)
        self.reject('read', dict(read_record(), evidence=(URI,)))
        self.reject('snapshot', dict(descriptor(), repository_id=1.0))
        with self.assertRaises(ValidationError):
            schemas.validate_document('unknown', {})

    def test_pure_fresh_builders_and_no_input_mutation(self):
        before = schemas.schema_catalog()
        changed = schemas.schema_catalog()
        changed['coding-standards-read']['properties']['binding']['properties'].clear()
        self.assertEqual(before, schemas.schema_catalog())
        value = report()
        saved = copy.deepcopy(value)
        targets = ['builtins.open', 'io.open', 'os.open', 'os.stat', 'os.listdir',
                   'os.getenv', 'pathlib.Path.read_bytes', 'subprocess.Popen',
                   'socket.socket', 'time.time', 'time.monotonic']
        with ExitStack() as stack:
            for target in targets:
                stack.enter_context(mock.patch(target, side_effect=AssertionError(target)))
            stack.enter_context(mock.patch.object(os, 'environ', None))
            self.assertEqual(before, schemas.schema_catalog())
            self.validate('report', value)
        self.assertEqual(saved, value)

    def test_live_catalog_untouched_and_does_not_enroll_feature(self):
        root = Path(__file__).resolve().parents[1] / 'schemas'
        paths = sorted(root.glob('*.schema.json'))
        before = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
        schemas.schema_catalog()
        self.validate('snapshot', descriptor())
        after = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in root.glob('*.schema.json')}
        self.assertEqual(before, after)
        self.assertFalse(any(name.startswith('coding-standards-') for name in before))


if __name__ == '__main__':
    unittest.main()
