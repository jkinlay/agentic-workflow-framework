"""Dormant person/Sprint projections joined to the slice-1 consumption core.

Operational usage belongs once to each run's assignee and planned Sprint at
start. Missing observations stay in UNKNOWN buckets, never today's Jira owner.
Forecast comparisons instead use unique ticket baselines and ORIGINAL forecast
memberships; they are not errors against reassigned operational usage. Team
views expose only Jira display names, not account IDs or observation payloads.
Inputs require a trusted caller; these functions authenticate no Jira evidence.
"""
from collections import defaultdict
from copy import deepcopy

from ..canonical import timestamp
from .delivery import require
from . import usage as core
from .usage_contracts import (record_digest, text, unknown_membership, validate_attribution,
    validate_chain, validate_estimate, validate_forecast)


def _histories(records, validator, scope, identities):
    grouped, seen = defaultdict(dict), {}
    for source in records:
        value = validator(source)
        _scope(value['scope'], scope, identities)
        identity = value['record_id']
        require(identity not in seen or seen[identity] == value, 'USAGE_METADATA_ID_CONFLICT')
        seen[identity] = value
        grouped[value['scope']['ticket_id']][identity] = value
    return {key: validate_chain(sorted(items.values(), key=lambda v: v['revision']), validator)
            for key, items in grouped.items()}


def _scope(value, scope, identities):
    require(all(value[k] == scope[k] for k in scope), 'USAGE_METADATA_SCOPE')
    key = value['ticket_id']
    require(key in identities, 'USAGE_METADATA_TICKET_SCOPE')
    require(identities[key] is None or identities[key] == value, 'USAGE_METADATA_TICKET_IDENTITY')
    require(not any(other != key and identity is not None and identity['issue_id'] == value['issue_id']
                    for other, identity in identities.items()), 'USAGE_METADATA_ISSUE_ALIAS')
    identities[key] = deepcopy(value)


def _key(membership, level):
    if level == 'persons':
        person = membership['assignee']
        return person['status'], person['person_id'] or ''
    return membership['sprint_status'], membership['sprint_id'] or ''


def _forecast_total(keys, histories, position):
    values = [histories[key][position]['tokens'] if key in histories else None for key in keys]
    known = [value for value in values if value is not None]
    return dict(tokens=sum(known) if values and len(known) == len(values) else None,
                known_subtotal=sum(known) if known else None, ticket_denominator=len(values),
                known_ticket_count=len(known), unknown_ticket_count=len(values) - len(known))


def _baselines(keys, histories, facts):
    return dict(basis='ORIGINAL_FORECAST_MEMBERSHIP; unique ticket baselines', ticket_ids=keys,
                first=_forecast_total(keys, histories, 0), current=_forecast_total(keys, histories, -1),
                completed_comparison=core._accuracy(keys, facts))


def _attribution_average(groups):
    # One Unknown bucket can hide many people/Sprints. Explicit Unassigned and
    # No Sprint buckets are not entities either. Never treat these as one person
    # or one Sprint when computing the entity mean or its denominator.
    known = [group for group in groups if group['status'] == 'KNOWN']
    unknown = [group for group in groups if group['status'] == 'UNKNOWN']
    return core._membership_average(known, unknown,
        [g for g in groups if g['status'] in ('UNASSIGNED', 'NONE')],
        'identified entities; excludes Unassigned/No Sprint/Unknown buckets')


def attributed_report(rows, tickets, attributions=(), forecasts=(), *, project_id,
                      repository_id, tenant_id, estimates=(), coverage_start=None, coverage_gaps=()):
    """Pure supplied snapshot; forecasts confer no budget or routing authority.

    Exact duplicate metadata reads are idempotent, conflicting identities refuse.
    Identity joins include repository/tenant/immutable issue/creation IDs. Optional
    estimate histories, when supplied, must contain the exact forecast estimate.
    A run with no retained start observation is unattributed even if its ticket
    has a known forecast membership. No historical metadata is backfilled.
    """
    rows, tickets, coverage_gaps = [dict(row) for row in rows], list(tickets), list(coverage_gaps)
    scope = dict(project_id=project_id, repository_id=repository_id, tenant_id=tenant_id)
    for value in scope.values():
        text(value)
    # The core validates ticket scope and enrollment before any aggregation.
    core.usage_report(rows, tickets, project_id=project_id, coverage_start=coverage_start,
                      coverage_gaps=coverage_gaps)
    identities = {t['ticket_id']: None for t in tickets}
    histories = _histories(forecasts, validate_forecast, scope, identities)
    estimate_histories = _histories(estimates, validate_estimate, scope, identities)
    for key, chain in histories.items():
        if key in estimate_histories:
            index = {e['record_id']: e for e in estimate_histories[key]}
            for value in chain:
                item = index.get(value['estimate_id'])
                require(item is not None and record_digest(item) == value['estimate_digest'],
                        'USAGE_FORECAST_ESTIMATE_BINDING')
    baseline = [dict(ticket_id=key, tokens=chain[0]['tokens']) for key, chain in histories.items()]
    result = core.usage_report(rows, tickets, baseline, project_id=project_id,
                              coverage_start=coverage_start, coverage_gaps=coverage_gaps)
    runs, _, _ = core._runs(rows, project_id, identities)
    raw = {r['run_id']: r for r in rows}
    attrs, record_ids = {}, {}
    for source in attributions:
        value = validate_attribution(source)
        _scope(value['scope'], scope, identities)
        key, identity = value['run_id'], value['record_id']
        require(identity not in record_ids or record_ids[identity] == value, 'USAGE_ATTRIBUTION_ID_CONFLICT')
        require(key not in attrs or attrs[key] == value, 'USAGE_ATTRIBUTION_RUN_CONFLICT')
        require(key in raw and raw[key]['ticket_id'] == value['scope']['ticket_id'], 'USAGE_ATTRIBUTION_RUN_BINDING')
        # model_runs has reservation created_at, not a launch timestamp. The
        # independently retained start observation is authoritative for start;
        # check any optional start supplied by a future snapshot adapter too.
        if raw[key].get('started_at') is not None:
            require(timestamp(raw[key]['started_at']) == timestamp(value['started_at']),
                    'USAGE_ATTRIBUTION_START_BINDING')
        if raw[key].get('created_at') is not None:
            require(timestamp(raw[key]['created_at']) <= timestamp(value['started_at']),
                    'USAGE_ATTRIBUTION_RESERVATION_TIME')
        record_ids[identity], attrs[key] = value, value
    facts = {t['id']: t for t in result['tickets']}
    for key, fact in facts.items():
        chain = histories.get(key, [])
        fact['forecast_history'] = dict(first_tokens=chain[0]['tokens'] if chain else None,
            current_tokens=chain[-1]['tokens'] if chain else None,
            revisions=[{field: value[field] for field in ('record_id', 'revision', 'made_at', 'estimate_id',
                'method', 'method_version', 'basis', 'tokens', 'sample_ids', 'sample_count',
                'calibration_cutoff', 'measured_threshold')} for value in chain])
        fact['estimate_history'] = [{field: e[field] for field in ('record_id', 'revision', 'made_at',
            'time_value', 'time_unit', 'difficulty', 'setter', 'rationale')} for e in estimate_histories.get(key, [])]
    original_epics = defaultdict(list)
    for key in identities:
        epic = histories[key][0]['membership']['epic_id'] if key in histories else None
        original_epics[epic].append(key)
    epic_runs = defaultdict(lambda: defaultdict(list))
    for ticket_id, records in runs.items():
        for row in records:
            attr = attrs.get(row['id'])
            epic = attr['membership']['epic_id'] if attr else None
            epic_runs[epic][ticket_id].append(row)
    # Keep supplied/forecast-only Epics visible, but never assign their current
    # ticket membership any consumption. A ticket can contribute different runs
    # to different Epics; ticket forecasts still use their original membership.
    epic_ids = {group['id'] for group in result['epics']} | set(original_epics) | set(epic_runs)
    # Forecast-only memberships remain visible for comparisons, but do not
    # create actual-usage entities or unknown actual-membership buckets.
    attributed_epics = set(epic_runs)
    ticket_scope = {ticket['ticket_id']: ticket for ticket in tickets}
    result['epics'] = []
    for epic in sorted(epic_ids, key=lambda value: (value is not None, value or '')):
        records = epic_runs[epic]
        group = core._group(epic, sorted(records), ticket_scope, records, facts, result['coverage']['gaps'])
        group['attribution_basis'] = 'RUN_START_OBSERVATION'
        group['forecast_comparison'] = core._accuracy(sorted(original_epics[epic]), facts)
        result['epics'].append(group)
    result['scope']['attribution_basis'] = 'RUN_START_OBSERVATION'
    result['entity_averages']['epics'] = core._epic_average(
        [group for group in result['epics'] if group['id'] in attributed_epics])
    for level in ('tickets', 'epics', 'projects'):
        for group in result[level]:
            keys = ([group['id']] if level == 'tickets' else sorted(original_epics[group['id']])
                    if level == 'epics' else group['ticket_ids'])
            group['baseline_forecast'] = _baselines(keys, histories, facts)
    missing = sum(r['id'] not in attrs or attrs[r['id']]['observed_at'] is None
                  for records in runs.values() for r in records)
    for level in ('persons', 'sprints'):
        buckets, originals, labels = defaultdict(lambda: defaultdict(list)), defaultdict(list), {}

        def label(member, at):
            key = _key(member, level)
            name = member['assignee']['display_name'] if level == 'persons' else member['sprint_id']
            candidate = (timestamp(at), name or '')
            if key not in labels or candidate > labels[key]:
                labels[key] = candidate
            return key

        for key, chain in histories.items():
            first = chain[0]
            group_key = label(first['membership'], first['made_at'])
            originals[group_key].append(key)
        for key in sorted(set(identities) - set(histories)):
            group_key = label(unknown_membership(), '1970-01-01T00:00:00Z')
            originals[group_key].append(key)
        for ticket_id, records in runs.items():
            for row in records:
                attr = attrs.get(row['id'])
                member = attr['membership'] if attr else unknown_membership()
                at = attr['started_at'] if attr else '1970-01-01T00:00:00Z'
                buckets[label(member, at)][ticket_id].append(row)
        groups = []
        for number, key in enumerate(sorted(set(buckets) | set(originals)), 1):
            records = buckets[key]
            keys = sorted(records)
            status = key[0]
            name = (labels[key][1] if status == 'KNOWN' else 'Unassigned' if status == 'UNASSIGNED'
                    else 'No Sprint' if status == 'NONE' else 'Unknown')
            group = dict(id=('individual:' + str(number) if level == 'persons' else key[1] or None),
                status=status, display_name=name, ticket_ids=keys,
                attribution_basis='RUN_START_OBSERVATION', usage=core._usage(keys, records, result['coverage']['gaps']),
                baseline_forecast=_baselines(sorted(originals[key]), histories, facts))
            if status == 'UNKNOWN':
                group['attribution_label'] = ('Unattributed (Unknown assignee)' if level == 'persons'
                                              else 'Unattributed (unknown Sprint)')
            group['baseline_comparison'] = deepcopy(group['baseline_forecast']['completed_comparison'])
            groups.append(group)
        result[level] = groups
        result['entity_averages'][level] = _attribution_average(
            [group for group in groups if group['ticket_ids']])
    result.update(format='awf-attributed-usage-report-1', visibility='TEAM; Jira display names only',
                  forecast_attribution_basis='ORIGINAL_FORECAST_MEMBERSHIP; operational usage is RUN_START_OBSERVATION',
                  unattributed_run_count=missing)
    return result


def render_json(report):
    """Deterministic JSON sections without private account IDs/raw observations."""
    return core.render_json(report)


def _baseline_lines(value):
    lines = ['  forecast basis: ' + value['basis']]
    for name in ('first', 'current'):
        item = value[name]
        lines.append('  ' + name + ' forecast: ' + core._display(item['tokens'])
                     + '; known subtotal: ' + core._display(item['known_subtotal'])
                     + '; ticket denominator: ' + str(item['ticket_denominator'])
                     + '; known/unknown: ' + str(item['known_ticket_count']) + '/' + str(item['unknown_ticket_count']))
    comparison = value['completed_comparison']
    lines.append('  original-membership completed comparison: matched ' + str(comparison['matched_count'])
                 + '; excluded: ' + str(comparison['excluded_count']))
    for field in ('mean_forecast_tokens', 'mean_actual_tokens', 'mean_error_tokens',
                  'mean_absolute_error_tokens', 'relative_error'):
        lines.append('    ' + field + ': ' + core._display(comparison[field]))
    for excluded in comparison['exclusions']:
        lines.append('    excluded ' + excluded['ticket_id'] + ': ' + excluded['reason'])
    return lines


def render_text(report):
    """Team-visible text sections; missing totals/means remain Unknown."""
    lines = [core.render_text(report).rstrip(), report['visibility'],
             'Missing run-start attribution: ' + str(report['unattributed_run_count']),
             report['forecast_attribution_basis']]
    for level in ('tickets', 'epics', 'projects', 'persons', 'sprints'):
        for group in report[level]:
            lines.append(level + ' | ' + group.get('attribution_label',
                         group.get('display_name', core._display(group['id']))))
            if level in ('persons', 'sprints'):
                lines.extend(core._usage_lines(group['usage'], '  '))
            if level == 'tickets':
                if not group['estimate_history']:
                    lines.append('  ticket estimate: Unknown')
                for item in group['estimate_history']:
                    lines.append('  estimate revision ' + str(item['revision']) + ': '
                        + core._display(item['time_value']) + ' ' + item['time_unit']
                        + '; difficulty: ' + core._display(item['difficulty'])
                        + '; setter: ' + item['setter'] + '; rationale: ' + item['rationale'])
                for item in group['forecast_history']['revisions']:
                    lines.append('  forecast revision ' + str(item['revision']) + ': ' + item['method']
                        + '; tokens: ' + core._display(item['tokens']) + '; ' + item['basis']
                        + '; sample count: ' + str(item['sample_count'])
                        + '; samples: ' + (', '.join(item['sample_ids']) or 'none'))
            lines.extend(_baseline_lines(group['baseline_forecast']))
        if level in ('persons', 'sprints'):
            average = report['entity_averages'][level]
            lines.append(level + ' entity mean: ' + core._display(average['mean_tokens'])
                + '; denominator: ' + str(average['entity_denominator'])
                + '; known/unknown: ' + str(average['known_entity_count']) + '/' + str(average['unknown_entity_count'])
                + '; known entity mean: ' + core._display(average['known_entity_mean_tokens'])
                + '; unknown membership buckets: ' + str(average['unknown_membership_bucket_count'])
                + '; unassigned/no Sprint buckets: ' + str(average['nonentity_bucket_count'])
                + '; reason: ' + (average['reason'] or 'see coverage and identified-entity counts'))
            lines.extend(core._membership_lines(average))
            lines.append('  Unassigned is shown separately and excluded from the per-person average'
                         if level == 'persons' else
                         '  No Sprint is shown separately and excluded from the per-Sprint average')
    return '\n'.join(lines) + '\n'
