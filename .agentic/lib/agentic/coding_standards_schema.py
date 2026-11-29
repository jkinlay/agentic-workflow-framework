"""Pure, dormant schema builders, independent of the live contract catalog.

These shapes and local validation establish data consistency, never accepted
policy, host custody, lint coverage, finding disposition or execution authority.
The integrating caller must apply those gates and the enclosing result cap.
"""
import re

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from . import ValidationError
from .canonical import canonical
from .coding_standards import validate_path
from .contracts import checker
from .safeio import relative_parts


MAX_RECORD_BYTES = 1024 * 1024


def _object(properties, **extra):
    return dict(type='object', additionalProperties=False,
                required=list(properties), properties=properties, **extra)


def _text(**extra):
    return dict(type='string', minLength=1, **extra)


def _integer(minimum=0, maximum=2**53 - 1):
    return dict(type='integer', minimum=minimum, maximum=maximum)


def _digest():
    return _text(pattern=r'^[0-9a-f]{64}\Z')


def _object_id():
    return _text(pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})\Z')


def _nullable(schema):
    return {'oneOf': [schema, {'type': 'null'}]}


def _array(items, minimum, maximum, *, unique=False):
    return dict(type='array', items=items, minItems=minimum, maxItems=maximum,
                uniqueItems=unique)


def _evidence():
    return _array(_text(format='uri'), 1, 16, unique=True)


def _paths():
    return _array(_text(maxLength=512, format='repository-path'), 0, 4096, unique=True)


def _document(name, schema):
    return {'$schema': 'https://json-schema.org/draft/2020-12/schema',
            '$id': 'urn:awf:1.2:coding-standards-' + name, **schema}


def _when(field, value, properties):
    return {'if': {'properties': {field: {'const': value}}, 'required': [field]},
            'then': {'properties': properties}}


def descriptor_schema():
    """Return a fresh closed descriptor schema; hashes exclude observation time."""
    return _document('snapshot', _object({
        'format': {'const': 'awf-coding-standards-1'},
        'project_id': _text(format='uuid'), 'repository_id': _integer(1),
        'default_branch_ref': _text(maxLength=1024, format='origin-tracking-ref'),
        'default_branch_commit': _object_id(),
        'config_sha256': _digest(), 'workflow_sha256': _digest(),
        'policy_sha256': _digest(),
        'project_instructions_sha256': _nullable(_digest()),
        'path': _text(maxLength=512, format='coding-standards-path'),
        'blob_oid': _object_id(), 'content_sha256': _digest(),
        'byte_count': _integer(1, 32768), 'word_count': _integer(1, 4000),
        'lint_declarations_sha256': _digest(), 'evidence_uri': _text(format='uri'),
    }))


def read_schema():
    """Return the revision-3 bound host read shape with role-specific phases."""
    binding = _object({
        'project_id': _text(format='uuid'), 'repository_id': _integer(1),
        'issue_id': _text(), 'requirements_hash': _digest(),
        'contract_hash': _digest(), 'policy_hash': _digest(), 'candidate_id': _digest(),
    })
    roles = ('worker', 'amendment', 'critic', 'specialist')
    return _document('read', _object({
        'schema_version': {'const': 3}, 'record_id': _text(format='uuid'),
        'created_at': _text(format='date-time'), 'producer_id': _text(),
        'run_id': _text(format='uuid'), 'binding': binding,
        'role': {'enum': list(roles)},
        'phase': {'enum': ['BEFORE_WRITE', 'BEFORE_REVIEW']},
        'snapshot_sha256': _digest(), 'read_content_sha256': _digest(),
        'delivered_at': _text(format='date-time'),
        'acknowledged_at': _text(format='date-time'),
        'delivery_receipt_sha256': _digest(), 'evidence': _evidence(),
    }, allOf=[_when('role', role, {'phase': {'const':
        'BEFORE_WRITE' if role in ('worker', 'amendment') else 'BEFORE_REVIEW'}})
        for role in roles]))


def report_schema():
    """Return the shared nested native/compact report, without altering either."""
    deviation = _object({
        'id': _text(maxLength=128),
        'path': _text(maxLength=512, format='repository-path'),
        'line': _nullable(_integer(1)), 'rule': _text(maxLength=1024),
        'reason': _text(maxLength=2048), 'evidence': _evidence(),
        'finding_id': _nullable(_text(maxLength=128)),
    })
    lint = _object({
        'command_index': _integer(0, 255), 'command_sha256': _digest(),
        'covered_paths': _paths(),
        'status': {'enum': ['PASS', 'FAIL', 'UNAVAILABLE', 'NOT_APPLICABLE']},
        'exit_code': _nullable(_integer(-(2**53 - 1))),
        'validation_evidence': _evidence(),
    }, allOf=[
        _when('status', 'PASS', {'exit_code': {'const': 0}}),
        _when('status', 'FAIL', {'exit_code': {'type': 'integer', 'not': {'const': 0}}}),
        _when('status', 'UNAVAILABLE', {'exit_code': {'type': 'null'}}),
        _when('status', 'NOT_APPLICABLE', {'exit_code': {'type': 'null'}}),
    ])
    return _document('report', _object({
        'snapshot_sha256': _digest(), 'read_content_sha256': _digest(),
        'read_evidence': _evidence(),
        'read_phase': {'enum': ['BEFORE_WRITE', 'BEFORE_REVIEW']},
        'status': {'enum': ['ADHERES', 'DEVIATIONS', 'NOT_APPLICABLE', 'UNVERIFIED']},
        'assessed_paths': _paths(),
        'not_applicable_reason': _nullable(_text(maxLength=1024)),
        'deviations': _array(deviation, 0, 256), 'lint': _array(lint, 0, 32),
        'lint_not_applicable_reason': _nullable(_text(maxLength=1024)),
    }, allOf=[
        _when('status', 'ADHERES', {'deviations': {'maxItems': 0}}),
        _when('status', 'DEVIATIONS', {'deviations': {'minItems': 1}}),
        _when('status', 'NOT_APPLICABLE', {
            'not_applicable_reason': _text(maxLength=1024),
            'assessed_paths': {'maxItems': 0}, 'deviations': {'maxItems': 0}}),
        {'if': {'properties': {'status': {'not': {'const': 'NOT_APPLICABLE'}}}},
         'then': {'properties': {'not_applicable_reason': {'type': 'null'}}}},
        {'if': {'properties': {'lint': {'maxItems': 0}}},
         'then': {'properties': {'lint_not_applicable_reason': _text(maxLength=1024)}},
         'else': {'properties': {'lint_not_applicable_reason': {'type': 'null'}}}},
    ]))


def schema_catalog():
    """Build only an in-memory catalog; callers receive independent structures."""
    return {'coding-standards-snapshot': descriptor_schema(),
            'coding-standards-read': read_schema(),
            'coding-standards-report': report_schema()}


def _formats():
    formats = checker()

    @formats.checks('repository-path', raises=(ValidationError, ValueError))
    def repository_path(value):
        if not isinstance(value, str):
            return True
        return '\x7f' not in value and bool(relative_parts(value))

    @formats.checks('coding-standards-path', raises=(ValidationError, ValueError))
    def standards_path(value):
        return not isinstance(value, str) or bool(validate_path(value))

    @formats.checks('origin-tracking-ref')
    def origin_ref(value):
        if not isinstance(value, str):
            return True
        prefix = 'refs/remotes/origin/'
        if (not value.startswith(prefix) or '..' in value or '@{' in value
                or any(ord(c) <= 32 or ord(c) == 127 or c in '~^:?*[\\' for c in value)):
            return False
        return all(part and not part.startswith('.') and not part.endswith(('.', '.lock'))
                   for part in value[len(prefix):].split('/'))

    return formats


def validate_document(name, value):
    """Pure bounded local validation, with sanitized failures and no remote refs.

    Delivery ordering, raw-byte agreement, role/report agreement and registry
    authenticity remain semantic duties of the integrating host and gates.
    """
    valid = False
    try:
        catalog = schema_catalog()
        if name in catalog and len(canonical(value)) <= MAX_RECORD_BYTES:
            registry = Registry().with_resources((schema['$id'], Resource.from_contents(schema))
                                                 for schema in catalog.values())
            validator = Draft202012Validator(catalog[name], registry=registry,
                                              format_checker=_formats())
            valid = validator.is_valid(value)
    except (ValidationError, ValueError, TypeError, UnicodeError, RecursionError):
        pass
    if not valid:
        raise ValidationError('CODING_STANDARDS_SCHEMA_INVALID')
    return value
