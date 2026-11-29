"""Closed v1 usage metadata; pure consistency checks, never authentication.

Callers must supply independently verified creation and run-start observations.
No Jira refresh, storage, migration, enrollment or execution authority lives here.
Missing historical membership stays UNKNOWN; explicit null assignee is UNASSIGNED.
Records are copied on construction/validation. Revision chains append and bind
all prior bytes, including the first forecast; persistence is a future adapter.
"""
from copy import deepcopy
from fractions import Fraction

from ..canonical import canonical, sha256, timestamp
from .delivery import require

DIFFICULTIES = ('very easy', 'easy', 'medium', 'hard', 'very hard')
SCOPE_KEYS = {'project_id', 'repository_id', 'tenant_id', 'issue_id', 'ticket_id', 'creation_id'}
HEADER = {'kind', 'version', 'record_id', 'scope', 'made_at', 'revision', 'first_id', 'previous_digest'}
ESTIMATE = HEADER | {'time_value', 'time_unit', 'difficulty', 'setter', 'rationale',
                     'comparison_key', 'evidence_id'}
FORECAST = HEADER | {'estimate_id', 'estimate_digest', 'effort_seconds', 'membership',
                     'method', 'method_version', 'basis', 'tokens', 'rate_tokens_per_hour',
                     'sample_ids', 'sample_digests', 'sample_count', 'calibration_cutoff',
                     'settings_digest', 'measured_threshold'}
ATTRIBUTION = {'kind', 'version', 'record_id', 'scope', 'run_id', 'started_at',
               'observed_at', 'evidence_id', 'membership'}


def closed(value, keys):
    require(isinstance(value, dict) and set(value) == keys, 'USAGE_METADATA_CLOSED_RECORD')
    canonical(value)


def text(value, maximum=256):
    require(isinstance(value, str) and 0 < len(value) <= maximum
            and value.strip() == value and all(ord(c) >= 32 and ord(c) != 127 for c in value),
            'USAGE_METADATA_TEXT')


def integer(value, minimum=0):
    require(type(value) is int and value >= minimum, 'USAGE_METADATA_INTEGER')


def digest(value):
    require(isinstance(value, str) and len(value) == 64
            and all(c in '0123456789abcdef' for c in value), 'USAGE_METADATA_DIGEST')


def record_digest(value):
    return sha256(canonical(value))


def context(**values):
    return validate_context(values)


def validate_context(values):
    closed(values, SCOPE_KEYS)
    for value in values.values():
        text(value)
    return deepcopy(values)


def membership(*, assignee, epic_id=None, sprint_status='UNKNOWN', sprint_id=None,
               sprint_plan_digest=None):
    value = dict(assignee=deepcopy(assignee), epic_id=epic_id, sprint_status=sprint_status,
                 sprint_id=sprint_id, sprint_plan_digest=sprint_plan_digest)
    return validate_membership(value)


def validate_membership(value):
    closed(value, {'assignee', 'epic_id', 'sprint_status', 'sprint_id', 'sprint_plan_digest'})
    person = value['assignee']
    closed(person, {'status', 'person_id', 'display_name'})
    require(person['status'] in ('KNOWN', 'UNKNOWN', 'UNASSIGNED'), 'USAGE_PERSON_STATUS')
    if person['status'] == 'KNOWN':
        text(person['person_id'])
        # Preserve Jira's exact display name, including whitespace/codepoints.
        name = person['display_name']
        require(isinstance(name, str) and 0 < len(name) <= 256
                and all(ord(c) >= 32 and ord(c) != 127 for c in name), 'USAGE_PERSON_NAME')
    else:
        require(person['person_id'] is None and person['display_name'] is None, 'USAGE_PERSON_UNKNOWN')
    if value['epic_id'] is not None:
        text(value['epic_id'])
    require(value['sprint_status'] in ('KNOWN', 'UNKNOWN', 'NONE'), 'USAGE_SPRINT_STATUS')
    if value['sprint_status'] == 'KNOWN':
        text(value['sprint_id'])
        digest(value['sprint_plan_digest'])
    else:
        require(value['sprint_id'] is None and value['sprint_plan_digest'] is None, 'USAGE_SPRINT_UNKNOWN')
    return deepcopy(value)


def unknown_membership():
    return membership(assignee=dict(status='UNKNOWN', person_id=None, display_name=None))


def _header(value, kind, keys):
    closed(value, keys)
    require(value['kind'] == kind and type(value['version']) is int and value['version'] == 1,
            'USAGE_METADATA_VERSION')
    text(value['record_id'])
    validate_context(value['scope'])
    timestamp(value['made_at'])
    integer(value['revision'], 1)
    text(value['first_id'])
    if value['revision'] == 1:
        require(value['first_id'] == value['record_id'] and value['previous_digest'] is None,
                'USAGE_METADATA_FIRST')
    else:
        digest(value['previous_digest'])


def validate_chain(records, validator):
    """Require the complete ordered chain; omitted first entries/forks refuse."""
    result, seen = [], set()
    for source in records:
        value = validator(source)
        require(value['record_id'] not in seen and value['revision'] == len(result) + 1,
                'USAGE_METADATA_REVISION')
        if result:
            last = result[-1]
            require(value['scope'] == last['scope'] and value['kind'] == last['kind']
                    and value['first_id'] == result[0]['record_id']
                    and value['previous_digest'] == record_digest(last)
                    and timestamp(value['made_at']) >= timestamp(last['made_at']),
                    'USAGE_METADATA_CHAIN')
        seen.add(value['record_id'])
        result.append(value)
    return result


def revision_header(kind, record_id, scope, made_at, previous, validator):
    chain = validate_chain(previous, validator)
    require(not chain or (scope == chain[0]['scope'] and record_id not in {r['record_id'] for r in chain}
            and timestamp(made_at) >= timestamp(chain[-1]['made_at'])), 'USAGE_METADATA_APPEND')
    return dict(kind=kind, version=1, record_id=record_id, scope=deepcopy(scope), made_at=made_at,
                revision=len(chain) + 1, first_id=chain[0]['record_id'] if chain else record_id,
                previous_digest=record_digest(chain[-1]) if chain else None)


def validate_estimate(value):
    _header(value, 'ticket_estimate', ESTIMATE)
    if value['time_value'] is not None:
        integer(value['time_value'])
    require(value['time_unit'] in ('seconds', 'minutes', 'hours'), 'USAGE_ESTIMATE_UNIT')
    require(value['difficulty'] is None or value['difficulty'] in DIFFICULTIES, 'USAGE_ESTIMATE_DIFFICULTY')
    for key in ('setter', 'comparison_key', 'evidence_id'):
        text(value[key])
    text(value['rationale'], 2048)
    return deepcopy(value)


def ticket_estimate(*, record_id, scope, made_at, time_value, time_unit, difficulty,
                    setter, rationale, comparison_key, evidence_id, previous=()):
    value = revision_header('ticket_estimate', record_id, scope, made_at, previous, validate_estimate)
    value.update(time_value=time_value, time_unit=time_unit, difficulty=difficulty, setter=setter,
                 rationale=rationale, comparison_key=comparison_key, evidence_id=evidence_id)
    return validate_estimate(value)


def effort_seconds(estimate):
    validate_estimate(estimate)
    value = estimate['time_value']
    return None if value is None else value * {'seconds': 1, 'minutes': 60, 'hours': 3600}[estimate['time_unit']]


def validate_forecast(value):
    _header(value, 'token_forecast', FORECAST)
    text(value['estimate_id'])
    digest(value['estimate_digest'])
    digest(value['settings_digest'])
    integer(value['measured_threshold'], 1)
    validate_membership(value['membership'])
    require(value['method'] in ('ROUGH', 'MEASURED', 'UNAVAILABLE')
            and value['method_version'] == 'hourly-difficulty-1', 'USAGE_FORECAST_METHOD')
    text(value['basis'], 2048)
    require(timestamp(value['calibration_cutoff']) == timestamp(value['made_at']), 'USAGE_FORECAST_CUTOFF')
    ids, digests = value['sample_ids'], value['sample_digests']
    require(isinstance(ids, list) and isinstance(digests, list), 'USAGE_FORECAST_SAMPLES')
    for key in ids:
        text(key)
    for item in digests:
        digest(item)
    integer(value['sample_count'])
    require(ids == sorted(set(ids)) and len(ids) == len(digests) == value['sample_count'], 'USAGE_FORECAST_SAMPLES')
    seconds = value['effort_seconds']
    if seconds is not None:
        integer(seconds)
    if value['method'] == 'UNAVAILABLE':
        require(value['tokens'] is None and value['rate_tokens_per_hour'] is None and not ids,
                'USAGE_FORECAST_UNAVAILABLE')
    else:
        integer(value['tokens'])
        require(seconds is not None, 'USAGE_FORECAST_EFFORT')
        rate = value['rate_tokens_per_hour']
        closed(rate, {'numerator', 'denominator'})
        integer(rate['numerator'])
        integer(rate['denominator'], 1)
        expected = Fraction(seconds * rate['numerator'], 3600 * rate['denominator'])
        require(value['tokens'] == -(-expected.numerator // expected.denominator), 'USAGE_FORECAST_ARITHMETIC')
    require((value['method'] == 'MEASURED' and len(ids) >= value['measured_threshold'])
            or (value['method'] == 'ROUGH' and len(ids) < value['measured_threshold'])
            or (value['method'] == 'UNAVAILABLE' and not ids), 'USAGE_FORECAST_THRESHOLD')
    return deepcopy(value)


def validate_attribution(value):
    closed(value, ATTRIBUTION)
    require(value['kind'] == 'run_attribution' and type(value['version']) is int and value['version'] == 1,
            'USAGE_METADATA_VERSION')
    for key in ('record_id', 'run_id'):
        text(value[key])
    validate_context(value['scope'])
    start = timestamp(value['started_at'])
    validate_membership(value['membership'])
    if value['observed_at'] is None:
        require(value['evidence_id'] is None and value['membership'] == unknown_membership(),
                'USAGE_RUN_START_UNKNOWN')
    else:
        require(timestamp(value['observed_at']) == start, 'USAGE_RUN_START_OBSERVATION')
        text(value['evidence_id'])
    return deepcopy(value)


def run_attribution(*, record_id, scope, run_id, started_at, observed_at, evidence_id, membership):
    return validate_attribution(dict(kind='run_attribution', version=1, record_id=record_id,
        scope=deepcopy(scope), run_id=run_id, started_at=started_at, observed_at=observed_at,
        evidence_id=evidence_id, membership=deepcopy(membership)))
