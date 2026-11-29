"""Dormant, pure token reports over a supplied canonical model_runs snapshot.

The caller must obtain rows from the protected authoritative ledger, as with
reporting.observations. Binding checks detect inconsistent rows; they do not
authenticate arbitrary caller JSON or establish telemetry qualification. Never
pass routing_run_provenance as usage. This module opens no files, changes no
state, estimates no usage and grants no admission or execution authority.

Tickets are an explicit scope of {ticket_id, epic_id, completed}; null Epic or
completion means unknown. Membership is supplied, without choosing historical
attribution policy. Forecasts are supplied {ticket_id, tokens} baselines, with
null tokens meaning unavailable. This slice neither creates nor authenticates
forecasts, freezes first forecasts, nor selects among forecast revisions.
"""
from collections import defaultdict
import json
from fractions import Fraction

from .. import ValidationError
from ..budget_enrollment import text_id, validate_binding
from ..canonical import loads, timestamp
from .delivery import require
from .metrics import ratio


def _id(value):
    return text_id(value) and all(ord(c) >= 32 and ord(c) != 127 for c in value)


def _tokens(value):
    return value is None or type(value) is int and value >= 0


def _mean(total, count):
    return ratio(Fraction(total, count)) if count else None


def _same_record(left, right):
    # All admitted record fields are scalars. Python numeric equality alone
    # would let True or 1.0 masquerade as the integer 1 on a duplicate read.
    return (left.keys() == right.keys()
            and all(type(left[k]) is type(right[k]) and left[k] == right[k] for k in left))


def _records(records, keys, conflict):
    result = {}
    for row in records:
        require(isinstance(row, dict) and set(row) == keys, 'USAGE_RECORD_INVALID')
        require(_id(row['ticket_id']), 'USAGE_TICKET_ID_INVALID')
        key = row['ticket_id']
        require(key not in result or _same_record(result[key], row), conflict)
        result[key] = dict(row)
    return result


def _runs(rows, project_id, scope):
    unique, admitted, excluded, duplicates = {}, defaultdict(list), 0, 0
    for source in rows:
        # sqlite3.Row and mappings are accepted; no database is opened here.
        row = dict(source)
        require(_id(row.get('run_id')), 'USAGE_RUN_ID_INVALID')
        require(row.get('project_id') == project_id, 'USAGE_PROJECT_MISMATCH')
        identity = row['run_id']
        require(identity not in unique or _same_record(unique[identity], row), 'USAGE_RUN_CONFLICT')
        if identity in unique:
            duplicates += 1
            continue
        unique[identity] = row
        require(isinstance(row.get('request'), str), 'USAGE_REQUEST_INVALID')
        request = loads(row['request'])
        require(isinstance(request, dict), 'USAGE_REQUEST_INVALID')
        mode, binding = request.get('_budgeting'), request.get('_budget_binding')
        if (not isinstance(mode, dict) or mode.get('accounting_enabled') is not True
                or mode.get('attributable') is not True):
            excluded += 1
            continue
        try:
            validate_binding(binding)
        except ValidationError:
            excluded += 1
            continue
        require(all(binding[k] == row.get(field) for k, field in (
            ('project_id', 'project_id'), ('ticket_id', 'ticket_id'), ('run_id', 'run_id'),
            ('role', 'role'), ('session_id', 'agent_id'))), 'USAGE_BINDING_MISMATCH')
        require(row['ticket_id'] in scope, 'USAGE_TICKET_SCOPE')
        require(row.get('status') in ('reserved', 'settled', 'quarantined', 'reconciled'),
                'USAGE_STATUS_INVALID')
        require('actual_tokens' in row and 'reserved_tokens' in row
                and _tokens(row['actual_tokens']) and _tokens(row['reserved_tokens']), 'USAGE_TOKENS_INVALID')
        require(row['status'] != 'reserved' or row['actual_tokens'] is None, 'USAGE_OPEN_ACTUAL_INVALID')
        marker = request.get('_reservation_unknown', False)
        require(type(marker) is bool, 'USAGE_RESERVATION_MARKER_INVALID')
        admitted[row['ticket_id']].append(dict(
            id=identity, actual=row['actual_tokens'], open=row['status'] == 'reserved',
            reserved=None if marker else row['reserved_tokens']))
    return admitted, excluded, duplicates


def _usage(keys, runs, gaps):
    rows = [row for key in keys for row in runs[key]]
    known = [r for r in rows if r['actual'] is not None]
    unknown = sorted(r['id'] for r in rows if r['actual'] is None)
    open_rows = [r for r in rows if r['open']]
    reservations = [r['reserved'] for r in open_rows if r['reserved'] is not None]
    complete_keys = [key for key in keys if runs[key] and all(r['actual'] is not None for r in runs[key])]
    complete = bool(keys) and len(complete_keys) == len(keys) and not gaps
    subtotal = sum(r['actual'] for r in known) if known else None
    known_ticket_count = len(complete_keys) if not gaps else 0
    reason = ('COVERAGE_GAPS' if gaps else 'NO_ENROLLED_RUNS' if not rows else
              'TICKETS_WITHOUT_ENROLLED_RUNS' if any(not runs[key] for key in keys) else
              'ACTUAL_USAGE_INCOMPLETE' if unknown else None)
    return dict(actual_tokens=subtotal if complete else None, known_subtotal=subtotal,
                run_denominator=len(rows), known_run_count=len(known), unknown_run_count=len(unknown),
                unknown_run_ids=unknown, ticket_denominator=len(keys), known_ticket_count=known_ticket_count,
                unknown_ticket_count=len(keys) - known_ticket_count,
                mean_tokens_per_run=_mean(subtotal, len(rows)) if complete else None,
                mean_tokens_per_ticket=_mean(subtotal, len(keys)) if complete else None,
                open_reservations=dict(run_count=len(open_rows), known_run_count=len(reservations),
                    unknown_run_count=len(open_rows) - len(reservations),
                    known_subtotal=sum(reservations) if reservations else None,
                    tokens=sum(reservations) if len(reservations) == len(open_rows) else None),
                reason=reason)


def _comparison(ticket, usage, forecasts):
    key = ticket['ticket_id']
    forecast = forecasts.get(key)
    tokens = forecast['tokens'] if forecast is not None else None
    actual = usage['actual_tokens']
    kind = ('COMPLETED_COMPARISON' if ticket['completed'] is True else
            'SPENT_VERSUS_FORECAST' if ticket['completed'] is False else 'COMPLETION_UNKNOWN')
    reason = ('FORECAST_MISSING' if forecast is None else 'FORECAST_UNAVAILABLE' if tokens is None else
              'ACTUAL_UNAVAILABLE' if actual is None else None)
    error = actual - tokens if tokens is not None and actual is not None else None
    return dict(tokens=tokens, actual_tokens=actual, kind=kind, error_tokens=error,
                relative_error=ratio(Fraction(error, tokens)) if error is not None and tokens > 0 else None,
                reason=reason)


def _accuracy(keys, facts):
    matched, exclusions = [], []
    for key in keys:
        comparison = facts[key]['forecast']
        reason = comparison['reason']
        if facts[key]['completed'] is not True:
            reason = 'TICKET_UNFINISHED' if facts[key]['completed'] is False else 'COMPLETION_UNKNOWN'
        if reason:
            exclusions.append(dict(ticket_id=key, reason=reason))
        else:
            matched.append(comparison)
    n = len(matched)
    forecast = sum(row['tokens'] for row in matched)
    actual = sum(row['actual_tokens'] for row in matched)
    error = actual - forecast
    return dict(ticket_denominator=len(keys), matched_count=n, excluded_count=len(exclusions),
                exclusions=exclusions, forecast_tokens=forecast if n else None,
                actual_tokens=actual if n else None, error_tokens=error if n else None,
                mean_forecast_tokens=_mean(forecast, n), mean_actual_tokens=_mean(actual, n),
                mean_error_tokens=_mean(error, n),
                mean_absolute_error_tokens=_mean(sum(abs(row['error_tokens']) for row in matched), n),
                relative_error=ratio(Fraction(error, forecast)) if n and forecast > 0 else None,
                basis='COMPLETED_MATCHED_TICKETS')


def _group(identity, keys, tickets, runs, facts, gaps):
    value = dict(id=identity, ticket_ids=list(keys), usage=_usage(keys, runs, gaps),
                cohorts={name: _usage([key for key in keys if tickets[key]['completed'] is state], runs, gaps)
                         for name, state in (('completed', True), ('in_progress', False), ('unknown', None))},
                forecast_comparison=_accuracy(keys, facts))
    if identity is None:
        value.update(status='UNKNOWN', display_name='Unattributed (unknown Epic)')
    return value


def _entity_average(groups):
    known = [group['usage']['actual_tokens'] for group in groups if group['usage']['actual_tokens'] is not None]
    n = len(groups)
    return dict(entity_denominator=n, known_entity_count=len(known), unknown_entity_count=n-len(known),
                mean_tokens=_mean(sum(known), n) if n and len(known) == n else None,
                known_entity_mean_tokens=_mean(sum(known), len(known)))


def _membership_average(identified, unknown, nonentities, population):
    # An unknown bucket can hide any number of entities, including entities
    # already identified. Its observed usage is not another entity's total.
    value = _entity_average(identified)
    if unknown:
        value['mean_tokens'] = None
    value.update(population=population, denominator_basis='identified entities only',
                 all_entity_denominator=None if unknown else len(identified),
                 unknown_membership_bucket_count=len(unknown),
                 unknown_membership_entity_count=None if unknown else 0,
                 nonentity_bucket_count=len(nonentities),
                 known_entity_mean_basis='identified entities with complete observed actuals; '
                    'excludes unattributed consumption; membership may be incomplete',
                 reason='MEMBERSHIP_UNKNOWN' if unknown else None)
    return value


def _epic_average(groups):
    return _membership_average([g for g in groups if g['id'] is not None],
                               [g for g in groups if g['id'] is None], [],
                               'identified Epics; excludes unattributed unknown Epic membership')


def usage_report(rows, tickets, forecasts=(), *, project_id, coverage_start=None, coverage_gaps=()):
    """Report actuals in the declared snapshot, never a claimed lifetime total.

    Duplicate reads of a run/scope/forecast record are idempotent; conflicting
    identities refuse. Distinct retry/failure runs count. Unknown tickets in
    admitted rows/forecasts refuse instead of silently dropping their costs.
    Gaps invalidate complete totals and comparisons, retaining known subtotals.
    Per-group means divide summed actuals by runs/tickets, never other means.
    Entity averages divide entity totals by the stated entity population.
    Completed accuracy uses only complete matched ticket pairs at every level.
    Ratios are exact numerator/denominator objects, including relative errors
    (multiply by 100 for percent); zero forecasts have no relative error.
    """
    require(_id(project_id), 'USAGE_PROJECT_ID_INVALID')
    if coverage_start is not None:
        timestamp(coverage_start)
    gaps = sorted(set(coverage_gaps))
    require(all(_id(gap) for gap in gaps), 'USAGE_COVERAGE_GAP_INVALID')
    scope = _records(tickets, {'ticket_id', 'epic_id', 'completed'}, 'USAGE_TICKET_CONFLICT')
    for item in scope.values():
        require(item['epic_id'] is None or _id(item['epic_id']), 'USAGE_EPIC_ID_INVALID')
        require(item['completed'] is None or type(item['completed']) is bool, 'USAGE_COMPLETION_INVALID')
    baseline = _records(forecasts, {'ticket_id', 'tokens'}, 'USAGE_FORECAST_CONFLICT')
    for key, item in baseline.items():
        require(key in scope, 'USAGE_TICKET_SCOPE')
        require(_tokens(item['tokens']), 'USAGE_FORECAST_TOKENS_INVALID')
    runs, excluded, duplicates = _runs(rows, project_id, scope)
    keys = sorted(scope)
    facts = {}
    for key in keys:
        item = scope[key]
        usage = _usage([key], runs, gaps)
        facts[key] = dict(id=key, epic_id=item['epic_id'], completed=item['completed'], usage=usage,
                          forecast=_comparison(item, usage, baseline))
    epics = defaultdict(list)
    for key in keys:
        epics[scope[key]['epic_id']].append(key)
    groups = dict(tickets=[facts[key] for key in keys],
                  epics=[_group(epic, epics[epic], scope, runs, facts, gaps)
                         for epic in sorted(epics, key=lambda x: (x is not None, x or ''))],
                  projects=[_group(project_id, keys, scope, runs, facts, gaps)])
    return dict(format='awf-usage-report-1', status='USAGE_REPORT',
                scope=dict(project_id=project_id, ticket_ids=keys,
                           attribution_basis='SUPPLIED_TICKET_EPIC_MEMBERSHIP'),
                coverage=dict(basis='SUPPLIED_SNAPSHOT', start=coverage_start, gaps=gaps),
                source='canonical model_runs actual_tokens; provenance is not consumption',
                excluded_run_count=excluded, duplicate_run_count=duplicates,
                entity_averages={level: (_epic_average(items) if level == 'epics' else _entity_average(items))
                                 for level, items in groups.items()}, **groups)


def render_json(report):
    """Lossless deterministic JSON of this pure projection, with no raw rows."""
    return json.dumps(report, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False) + '\n'


def _display(value):
    if value is None:
        return 'Unknown'
    if isinstance(value, dict) and set(value) == {'numerator', 'denominator'}:
        return str(value['numerator']) + '/' + str(value['denominator'])
    return str(value)


def _usage_lines(usage, prefix=''):
    reservations = usage['open_reservations']
    return [prefix + 'actual tokens: ' + _display(usage['actual_tokens'])
            + '; known subtotal: ' + _display(usage['known_subtotal'])
            + '; reason: ' + (usage['reason'] or 'complete within supplied snapshot'),
            prefix + 'mean per run: ' + _display(usage['mean_tokens_per_run'])
            + '; denominator: ' + str(usage['run_denominator'])
            + '; known/unknown runs: ' + str(usage['known_run_count']) + '/' + str(usage['unknown_run_count']),
            prefix + 'mean per ticket: ' + _display(usage['mean_tokens_per_ticket'])
            + '; denominator: ' + str(usage['ticket_denominator'])
            + '; known/unknown tickets: ' + str(usage['known_ticket_count']) + '/' + str(usage['unknown_ticket_count']),
            prefix + 'open reservations (not actuals): ' + _display(reservations['tokens'])
            + '; known subtotal: ' + _display(reservations['known_subtotal'])
            + '; known/unknown runs: ' + str(reservations['known_run_count']) + '/' + str(reservations['unknown_run_count'])]


def render_text(report):
    """Text view of scope, unknowns, cohorts, denominators and comparisons."""
    coverage = report['coverage']
    lines = ['USAGE_REPORT | ' + report['scope']['project_id'],
             'Coverage: supplied snapshot; start: ' + _display(coverage['start'])
             + '; gaps: ' + (', '.join(coverage['gaps']) or 'none supplied'),
             'Attribution: ' + report['scope']['attribution_basis'], report['source'],
             'Excluded runs: ' + str(report['excluded_run_count'])
             + '; duplicate reads: ' + str(report['duplicate_run_count'])]
    for level in ('tickets', 'epics', 'projects'):
        for group in report[level]:
            lines.append(level + ' | ' + group.get('display_name', _display(group['id'])))
            lines.extend(_usage_lines(group['usage'], '  '))
            if level == 'tickets':
                comparison = group['forecast']
                lines.append('  forecast: ' + _display(comparison['tokens']) + '; ' + comparison['kind']
                             + '; error tokens: ' + _display(comparison['error_tokens'])
                             + '; relative error: ' + _display(comparison['relative_error'])
                             + '; reason: ' + (comparison['reason'] or 'available'))
            else:
                for name, usage in group['cohorts'].items():
                    lines.append('  cohort: ' + name)
                    lines.extend(_usage_lines(usage, '    '))
                comparison = group['forecast_comparison']
                lines.append('  completed forecast comparison: matched ' + str(comparison['matched_count'])
                             + '; denominator: ' + str(comparison['ticket_denominator'])
                             + '; excluded: ' + str(comparison['excluded_count']))
                for field in ('mean_forecast_tokens', 'mean_actual_tokens', 'mean_error_tokens',
                              'mean_absolute_error_tokens', 'relative_error'):
                    lines.append('    ' + field + ': ' + _display(comparison[field]))
                for exclusion in comparison['exclusions']:
                    lines.append('    excluded ' + exclusion['ticket_id'] + ': ' + exclusion['reason'])
        average = report['entity_averages'][level]
        lines.append(level + ' entity mean: ' + _display(average['mean_tokens'])
                     + '; denominator: ' + str(average['entity_denominator'])
                     + '; known/unknown entities: ' + str(average['known_entity_count']) + '/' + str(average['unknown_entity_count'])
                     + '; known entity mean: ' + _display(average['known_entity_mean_tokens']))
        if level == 'epics':
            lines.extend(_membership_lines(average))
    return '\n'.join(lines) + '\n'


def _membership_lines(average):
    return ['  population: ' + average['population'] + '; denominator basis: ' + average['denominator_basis'],
            '  all-entity denominator: ' + _display(average['all_entity_denominator'])
            + '; unknown membership buckets: ' + str(average['unknown_membership_bucket_count'])
            + '; reason: ' + (average['reason'] or 'see coverage and identified-entity counts'),
            '  known entity mean basis: ' + average['known_entity_mean_basis']]
