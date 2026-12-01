"""Reviewed, lazy usage construction from the optional host adapter usage block.

All paths belong to protected controller infrastructure outside checkouts.
Pinned context/coverage/effort snapshots are host observations, not worker input
or independent attestation. JSON cannot register executable verifiers. Actuals
and cohort totals must also match the enrolled canonical ledger. No discovery,
default enablement, admission, initialization or provider request occurs here.
"""
from copy import deepcopy
from pathlib import Path

from ..canonical import loads, sha256
from ..budget_enrollment import ProtectedDatabase
from .delivery import require
from .usage_contracts import closed, record_digest, validate_context, effort_seconds, validate_estimate
from .usage_creation import CreationCoordinator
from .usage_live import RunUsageStore, UsageServices
from .usage_store import ForecastStore


def read_source(selector, roots):
    from .. import ValidationError
    from .usage_entry import _file, MAX_BYTES
    closed(selector, {'path', 'sha256'})
    try:
        source = _file(selector['path'], roots)
        with source.open('rb') as stream:
            raw = stream.read(MAX_BYTES + 1)
        require(len(raw) <= MAX_BYTES and sha256(raw) == selector['sha256'], 'USAGE_SOURCE_DIGEST')
        return loads(raw.decode('utf-8'))
    except (OSError, UnicodeError, ValueError):
        raise ValidationError('USAGE_SOURCE_UNAVAILABLE') from None


def build_usage_services(usage, operating, *, clock, worktree_roots, identity,
                         source=read_source, verify_creation=None, jira_enabled=False):
    # Switches and the complete store set are checked before any filesystem or
    # accepted-configuration observer. Even a malformed unused block is inert.
    if operating.get('reporting', {}).get('mode', 'off') == 'off':
        return None
    if not isinstance(usage, dict) or any(not usage.get(k) for k in ('ledger', 'enrollments', 'forecasts', 'runs')):
        return None
    from ..budgeting import resolve_settings
    if not resolve_settings(operating)['accounting_enabled']:
        return None
    require({'ledger', 'enrollments', 'forecasts', 'runs', 'records', 'contexts'} <= set(usage)
            <= {'ledger', 'enrollments', 'forecasts', 'runs', 'records', 'contexts', 'cohort'}, 'USAGE_CONFIGURATION')
    roots = tuple(worktree_roots)
    require(all(Path(usage[k]).is_absolute() for k in ('ledger', 'enrollments', 'forecasts', 'runs')),
            'USAGE_ABSOLUTE_INPUT_REQUIRED')
    paths = {k: ProtectedDatabase(usage[k], roots) for k in ('ledger', 'enrollments', 'forecasts', 'runs')}
    for value in paths.values():
        value.validate_path()
    require(len({value.path.resolve() for value in paths.values()}) == 4, 'USAGE_STORE_COLLISION')
    scope = identity() if callable(identity) else deepcopy(identity)
    closed(scope, {'project_id', 'repository_id', 'tenant_id'})

    def records():
        value = source(usage['records'], roots)
        require(value.get('scope') == scope, 'USAGE_SOURCE_SCOPE')
        return value

    def context(request):
        value = source(usage['contexts'], roots)[request['ticket']]
        require(all(value['scope'][k] == scope[k] for k in scope), 'USAGE_SOURCE_SCOPE')
        validate_context(value['scope'])
        return deepcopy(value)

    def verify_context(request):
        require(context(request['request']) == request['context'], 'USAGE_SOURCE_CHANGED')
        return dict(status='VERIFIED', request=deepcopy(request), evidence_id=record_digest(request))

    def samples():
        if 'cohort' not in usage:
            return []
        from .usage_entry import _read_database, _enrollments
        from .usage import usage_report
        from .usage_forecast import validate_sample
        value = source(usage['cohort'], roots)
        closed(value, {'samples', 'estimates'})
        require(isinstance(value['samples'], list) and isinstance(value['estimates'], list)
                and len(value['samples']) <= 100000 and len(value['estimates']) <= 100000, 'USAGE_COHORT_WINDOW')
        estimates = {e['record_id']: validate_estimate(e) for e in value['estimates']}
        coverage = records()
        rows = _read_database(usage['ledger'], roots, 'SELECT * FROM model_runs WHERE project_id=? LIMIT 100001', (scope['project_id'],))
        bindings = _read_database(usage['enrollments'], roots, 'SELECT run_id,binding FROM budget_enrollments LIMIT 100001')
        _enrollments(rows, bindings, project_id=scope['project_id'])
        totals = usage_report(rows, coverage['tickets'], project_id=scope['project_id'],
            coverage_start=coverage['coverage_start'], coverage_gaps=coverage['coverage_gaps'])
        totals = {t['id']: t for t in totals['tickets']}
        completed = {t['ticket_id'] for t in coverage['tickets'] if t['completed'] is True}
        result = []
        for item in value['samples']:
            item = validate_sample(item)
            estimate = estimates.get(item['estimate_id'])
            require(all(item['scope'][k] == scope[k] for k in scope) and estimate is not None
                    and estimate['scope'] == item['scope'] and record_digest(estimate) == item['estimate_digest']
                    and effort_seconds(estimate) == item['effort_seconds']
                    and estimate['difficulty'] == item['difficulty'] and estimate['comparison_key'] == item['comparison_key'],
                    'USAGE_COHORT_EFFORT_EVIDENCE')
            key = item['scope']['ticket_id']
            require(key in completed, 'USAGE_COHORT_ACTUAL_EVIDENCE')
            actual = totals[key]['usage']['actual_tokens']
            # Gaps and unknown actuals cannot train a rate. Retain the source
            # evidence, but let too few complete samples remain labelled ROUGH.
            if actual is None:
                continue
            require(actual == item['actual_tokens'], 'USAGE_COHORT_ACTUAL_EVIDENCE')
            result.append(item)
        return result

    def verify_cohort(request):
        from .usage_forecast import _samples
        # Reselect with the same scope/difficulty/comparison/cutoff, never accept
        # a caller's assertion that a JSON sample is verified measured usage.
        item = dict(scope=request['scope'], difficulty=request['difficulty'], comparison_key=request['comparison_key'])
        require(_samples(samples(), item, request['cutoff']) == request['samples'], 'USAGE_COHORT_SOURCE_CHANGED')
        return dict(status='VERIFIED', request=deepcopy(request), evidence_id=record_digest(request))

    service = UsageServices(RunUsageStore(usage['runs'], roots),
        CreationCoordinator(ForecastStore(usage['forecasts'], roots), verify_cohort=verify_cohort,
            verify_creation=verify_creation, generic_fallback=True), observe_run_context=context,
        verify_run_context=verify_context, clock=clock, jira_enabled=jira_enabled,
        ledger=Path(usage['ledger']), enrollments=Path(usage['enrollments']), observe_report_records=records)
    service.measured_samples = samples
    return service
