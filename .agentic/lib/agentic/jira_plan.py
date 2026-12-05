"""Deterministic offline Jira proposals. No adapters, clock, state or writes.

The caller supplies the accepted specification's exact bytes and reviewed
configuration. Acceptance/authenticity is a caller prerequisite, not established
here. All returned plans remain provisional and have execution_authority false.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from graphlib import TopologicalSorter, CycleError
import json
from pathlib import Path
import unicodedata
from zoneinfo import ZoneInfo

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry

from .planning_graph import build_ticket_plan, PlanningGraphError
from .intake_assignment import classify_ticket
from .operating import operating_ceiling
from . import ValidationError
from .specification_checks import bounded_json, fences, safe_path

CRITERIA = ('J-01', 'J-05', 'J-06', 'J-09', 'J-12', 'BOUNDARY')
PRIORITIES = ('Highest', 'High', 'Medium', 'Low', 'Lowest')
# Graph durations use integral centidays as abstract working-time ticks. They
# are never wall-clock minutes. This preserves fractional estimates exactly.
TICKS = 100


class PlanError(ValueError):
    def __init__(self, criterion, detail):
        self.criterion = criterion
        super().__init__(f'{criterion}: {detail}')


def canonical_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=False, allow_nan=False).encode('utf-8')


def digest(value):
    return sha256(canonical_bytes(value)).hexdigest()


def validate_schema(value, name, criterion):
    """Only shipped schemas and a closed reference registry are consulted."""
    path = Path(__file__).absolute().parents[2] / 'schemas' / f'{name}.schema.json'
    schema = bounded_json(path.read_bytes())
    validator = Draft202012Validator(schema, registry=Registry(), format_checker=FormatChecker())
    validator.check_schema(schema)
    if not validator.is_valid(value):
        raise PlanError(criterion, 'schema-invalid input')


def _require(condition, criterion, detail):
    if not condition:
        raise PlanError(criterion, detail)


def _unique(rows, criterion):
    by_id = {row['id']: row for row in rows}
    _require(len(by_id) == len(rows), criterion, 'duplicate identifiers')
    return by_id


def _summary(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def check_boundary(proposal, config, existing, *, require_observed=False):
    """Check supplied inventory and planned scope; never query existing items."""
    jira = config['jira']
    scope = jira['scope']
    _require(type(scope.get('allow_entire_project')) is bool, 'BOUNDARY', 'explicit scope required')
    for field in ('included_epics', 'labels_any', 'components_any'):
        _require(isinstance(scope.get(field), list) and
                 all(isinstance(s, str) and s.strip() for s in scope[field]),
                 'BOUNDARY', 'explicit scope inventories required')
    _require(isinstance(jira['project_key'], str) and bool(jira['project_key'].strip()),
             'BOUNDARY', 'configured project required')
    _require(isinstance(existing, list) and all(isinstance(r, dict)
             and isinstance(r.get('summary'), str) and r['summary'].strip() for r in existing),
             'BOUNDARY', 'complete supplied ticket-summary snapshot required')
    # Arbitrary JQL cannot be evaluated safely by this offline slice.
    _require(scope.get('additional_jql', '') == '' and
             scope.get('selector_mode', 'all') == 'all',
             'BOUNDARY', 'unsupported scope selector requires later adapter evaluation')
    rows = proposal['epics'] + proposal['tickets']
    summaries = {_summary(row['summary']) for row in existing}
    adopted = set()
    seen = set()
    epics = {row['id']: row for row in proposal['epics']}
    for row in rows:
        summary = _summary(row['summary'])
        key = row.get('existing_epic_key', row.get('existing_issue_key'))
        if key:
            _require(key.startswith(jira['project_key'] + '-') and key not in adopted,
                     'BOUNDARY', 'foreign or repeated existing issue key')
            adopted.add(key)
            if require_observed:
                matches = [r for r in existing if r.get('key') == key]
                _require(len(matches) == 1 and _summary(matches[0]['summary']) == summary,
                         'BOUNDARY', 'existing key must match one observed summary')
        duplicate = any(_summary(r['summary']) == summary and r.get('key') != key for r in existing)
        _require(not duplicate and (summary not in summaries or key) and summary not in seen,
                 'BOUNDARY', 'duplicate summary')
        seen.add(summary)
        _require(row['project'] == jira['project_key'], 'BOUNDARY', 'foreign project')
        epic_id = row.get('epic', row['id'])
        _require(epic_id in epics, 'BOUNDARY', 'ticket outside proposed Epic scope')
        existing_key = epics[epic_id].get('existing_epic_key')
        if existing_key:
            _require(existing_key.startswith(jira['project_key'] + '-'),
                     'BOUNDARY', 'foreign existing Epic project')
        if not scope.get('allow_entire_project', False):
            if existing_key and scope['included_epics']:
                _require(existing_key in scope['included_epics'], 'BOUNDARY',
                         'outside configured existing Epic scope')
            selectors = bool(existing_key and scope['included_epics'])
            for field, values in (
                ('labels_any', row['labels']),
                ('components_any', row.get('components', [row.get('component')]))):
                configured = scope.get(field, [])
                if configured:
                    selectors = True
                    _require(bool(set(configured) & set(values)), 'BOUNDARY',
                             'outside configured Epic, label or component scope')
            _require(selectors, 'BOUNDARY', 'empty restricted write scope')


def _settings(proposal, config):
    try:
        # Compare label inventories canonically without changing the reviewed
        # configuration identity that apply independently verifies.
        settings = deepcopy(config['jira']['planning'])
        labels = settings.get('labels')
        _require(isinstance(labels, list) and all(isinstance(s, str) for s in labels)
                 and len(labels) == len(set(labels)), 'J-12', 'unique planning labels required')
        labels.sort()
        _require(isinstance(settings.get('team'), str) and settings['team'].strip()
                 and not settings['team'].strip().upper().startswith('CHANGE_ME')
                 and settings['team'].strip().upper() not in
                 {'UNFILLED', 'UNKNOWN', 'TBD', 'UNSET', 'NONE', 'NULL'},
                 'J-12', 'team must be configured')
        _require(settings == proposal['planning_defaults'], 'J-12', 'configuration defaults differ')
        mapping = settings['field_mapping']
        _require(len(set(mapping.values())) == len(mapping), 'J-12', 'field mappings alias')
        cap = min(settings['lane_capacity'], operating_ceiling(config)['effective_ceiling'])
        _require(type(cap) is int and cap > 0, 'J-12', 'lane capacity required')
        _require(settings['capacity_working_days'] <= cap * settings['sprint_length_working_days'],
                 'J-12', 'Sprint capacity exceeds lane availability')
        calendar = config['operating_calendar']
        ZoneInfo(calendar['timezone'])
        _require(calendar['work_mode'] in ('continuous', 'business_hours'),
                 'J-06', 'unsupported operating calendar mode')
        weekdays = calendar['working_weekdays']
        _require(isinstance(weekdays, list) and weekdays and
                 all(type(d) is int and 1 <= d <= 7 for d in weekdays) and
                 len(set(weekdays)) == len(weekdays), 'J-06', 'working weekdays required')
        holidays = calendar['holidays']
        _require(isinstance(holidays, list) and len(set(holidays)) == len(holidays),
                 'J-06', 'holiday inventory required')
        for value in holidays:
            _require(date.fromisoformat(value).isoformat() == value, 'J-06', 'invalid holiday')
        return settings, cap, calendar
    except (KeyError, TypeError, ValueError, ValidationError) as exc:
        if isinstance(exc, PlanError):
            raise
        raise PlanError('J-12', 'incomplete planning configuration') from exc


def _working_dates(settings, calendar, count):
    current = date.fromisoformat(settings['start_date'])
    result = []
    holidays = set(calendar['holidays'])
    for _ in range(366 * 400):
        if current.isoweekday() in calendar['working_weekdays'] and current.isoformat() not in holidays:
            result.append(current.isoformat())
            if len(result) == count:
                return result
        current += timedelta(days=1)
    raise PlanError('J-06', 'calendar horizon exceeded')


def _ticks(value):
    ticks = Decimal(str(value)) * TICKS
    _require(ticks == ticks.to_integral_value() and ticks > 0,
             'J-12', 'working days require positive centiday precision')
    return int(ticks)


def build_plan(proposal, specification, config):
    """Validate and seal a provisional plan without mutating any input.

    specification is the raw UTF-8 Markdown accepted by the caller. Its digest
    binds prose as well as the structured document. No acceptance is inferred.
    """
    validate_schema(proposal, 'jira-plan-proposal', 'J-12')
    _require(all(type(row[field]) is int
                 for name, field in (('epics', 'relative_size'), ('tickets', 'story_points'),
                                     ('milestones', 'demo_story_points'))
                 for row in proposal[name]), 'J-12', 'Relative sizes and story points require integers')
    # Schema validation above refuses duplicates in every scalar set before
    # sorting; identifier inventories are checked by _unique below. Never
    # deduplicate here: repeated declarations must be refused, not repaired.
    proposal, config = deepcopy(proposal), deepcopy(config)
    for name in ('epics', 'tickets', 'milestones'):
        proposal[name].sort(key=lambda row: row['id'])
    proposal['planning_defaults']['labels'].sort()
    for epic in proposal['epics']:
        epic['labels'].sort()
    for ticket in proposal['tickets']:
        for name in ('dependencies', 'files', 'components', 'labels'):
            ticket[name].sort()
        ticket['estimate']['assumptions'].sort()
        # Criteria retain their author/display order; citations within each
        # criterion are a set. Assumptions/pass checks are schema-declared sets.
        for criterion in ticket['acceptance_criteria']:
            criterion['requirements'].sort()
    for milestone in proposal['milestones']:
        milestone['required_ticket_ids'].sort()
        milestone['pass_checks'].sort()
    _require(isinstance(config, dict) and isinstance(config.get('operating_calendar'), dict),
             'J-12', 'operating calendar required')
    for name in ('working_weekdays', 'holidays'):
        values = config['operating_calendar'].get(name)
        _require(isinstance(values, list), 'J-06', 'calendar inventory required')
        try:
            values.sort()
        except TypeError as exc:
            raise PlanError('J-06', 'invalid calendar inventory') from exc
    settings, lane_cap, calendar = _settings(proposal, config)
    _require(isinstance(specification, bytes), 'J-01', 'exact specification bytes required')
    _require(sha256(specification).hexdigest() == proposal['source_specification_sha256'],
             'J-01', 'source specification digest mismatch')
    try:
        doc = fences(specification.decode('utf-8'))[0]['specification'][2]
        validate_schema(doc, 'specification-document', 'J-01')
    except (ValueError, KeyError, UnicodeError) as exc:
        raise PlanError('J-01', 'invalid supplied specification') from exc
    requirements = _unique(doc['requirements'], 'J-01')
    components = _unique(doc['components'], 'J-01')
    tests = _unique(doc['tests'], 'J-01')
    tickets = _unique(proposal['tickets'], 'J-01')
    epics = _unique(proposal['epics'], 'J-12')
    milestones = _unique(proposal['milestones'], 'J-12')
    identities = [r['id'] for r in proposal['tickets'] + proposal['epics'] + proposal['milestones']]
    _require(len(identities) == len(set(identities)), 'J-12', 'proposed identifiers collide')
    check_boundary(proposal, config, [])
    coverage = {key: [] for key in sorted(requirements)}
    graph_inputs = []
    for epic in epics.values():
        _require(epic['component'] in components and
                 any(t['epic'] == epic['id'] for t in tickets.values()),
                 'J-12', 'unknown component or empty Epic')
    try:
        risk_policy = config['execution']['risk_tiers']
        tier3_cap = risk_policy['tier3_review']['max_rounds']
    except KeyError as exc:
        raise PlanError('J-09', 'risk tier policy required') from exc
    for key, row in sorted(tickets.items()):
        _require(row['milestone'] in milestones, 'J-12', 'unknown ticket milestone Release')
        cited = {r for ac in row['acceptance_criteria'] for r in ac['requirements']}
        _require(cited and cited <= set(requirements), 'J-01', 'missing or unknown requirement')
        _require(row['named_test'] in tests, 'J-01', 'unknown named specification test')
        _require(set(row['components']) <= set(components), 'J-12', 'unknown touched component')
        for req in sorted(cited):
            coverage[req].append(key)
        for path in row['files']:
            try:
                safe_path(path)
            except ValueError as exc:
                raise PlanError('J-12', 'unsafe file scope') from exc
        tier = row['risk_tier']
        _require(f'tier{tier}_review' in risk_policy and
                 risk_policy[f'tier{tier}_review'].get('roles'), 'J-09', 'missing review policy')
        try:
            # Reuse intake's mandatory tier floors, including protected paths,
            # governance text and CI/release files. Component-only work has a
            # conservative Tier 2 floor until exact paths are declared.
            classification = classify_ticket(config, {'key': key,
                'write_paths': row['files'] or [f'components/{c}' for c in row['components']],
                'summary': row['summary']})
            _require(tier >= classification['tier'], 'J-09', 'risk tier below mandatory floor')
        except ValidationError as exc:
            raise PlanError('J-09', 'invalid configured risk policy') from exc
        # Components use reserved exact pseudo-paths, so graph overlap and lane
        # serialization work for component-only tickets too.
        paths = row['files'] + [f'components/{c}' for c in row['components'] if not row['files']]
        graph_inputs.append({'key': key, 'dependencies': row['dependencies'],
            'write_paths': paths, 'duration_minutes': _ticks(row['estimate']['working_days']),
            'risk_tier': tier, 'round_cap': 1, 'owner_review_window': None,
            'lane_class': 'critical', 'owner_lane': 'proposed', 'blockers': [],
            'idle_lane_reason': None, 'phase': 'proposal', 'status': 'backlog', 'in_lane': False})
    _require(all(coverage.values()), 'J-01', 'uncovered specification requirement')
    _require(all(set(t['dependencies']) <= set(tickets) for t in tickets.values()),
             'J-05', 'missing dependency')
    # Generator serialization must respect declared dependencies, including
    # dependencies through ordinary tickets, before the existing graph adds
    # shared-file and generator precedence edges.
    ordering = TopologicalSorter({key: sorted(tickets[key]['dependencies'])
                                 for key in sorted(tickets)})
    try:
        ordering.prepare()
        generator_order = []
        while ordering.is_active():
            ready = sorted(ordering.get_ready())
            generator_order.extend(ready)
            ordering.done(*ready)
    except CycleError as exc:
        raise PlanError('J-05', 'dependency cycle') from exc
    try:
        # Explicit generator order is deterministic; the existing planner also
        # serializes exact shared files and refuses dependency cycles.
        graph = build_ticket_plan(graph_inputs, lane_cap=lane_cap,
            start_gap_minutes=0, tier3_round_cap=tier3_cap, generator_order=generator_order)
    except PlanningGraphError as exc:
        raise PlanError('J-05', exc.reason) from exc
    sprint_length = settings['sprint_length_working_days']
    horizon = max((graph['duration_minutes'] + TICKS - 1) // TICKS,
                  max(m['sprint_index'] for m in proposal['milestones']) * sprint_length)
    dates = _working_dates(settings, calendar, horizon)
    result = deepcopy(proposal)
    result['format'] = 'awf-jira-plan-1'
    result['execution_authority'] = False
    result['configuration_sha256'] = digest(config)
    result['proposal_sha256'] = digest(proposal)
    result['coverage'] = coverage
    result['dependency_graph'] = graph
    result['critical_path'] = graph['critical_path']
    result['operating_calendar'] = deepcopy(calendar)
    result['effective_lane_capacity'] = lane_cap
    result['tickets'] = []
    for node in graph['tickets']:
        row = deepcopy(tickets[node['key']])
        start = node['earliest_start_minute']
        row['start_date'] = dates[start // TICKS]
        row['due_date'] = dates[(start + node['duration_minutes'] - 1) // TICKS]
        row['critical_path'] = node['critical_path']
        if node['critical_path']:
            row['priority'] = PRIORITIES[max(0, PRIORITIES.index(row['priority']) - 1)]
        row['review_policy'] = deepcopy(risk_policy[f"tier{row['risk_tier']}_review"])
        row['team'] = settings['team']
        result['tickets'].append(row)
    result['epics'] = []
    for key, epic in sorted(epics.items()):
        row = deepcopy(epic)
        children = [t for t in result['tickets'] if t['epic'] == key]
        row.update(start_date=min(t['start_date'] for t in children),
                   due_date=max(t['due_date'] for t in children), team=settings['team'])
        result['epics'].append(row)
    selected, remaining = [], _ticks(settings['capacity_working_days'])
    for row in sorted(result['tickets'], key=lambda t: (
            not t['critical_path'], PRIORITIES.index(t['priority']), t['id'])):
        size = _ticks(row['estimate']['working_days'])
        if (not row['dependencies'] and size <= remaining and size <= sprint_length * TICKS
                and row['due_date'] <= dates[sprint_length - 1]):
            selected.append(row['id'])
            remaining -= size
    result['next_sprint'] = {'ticket_ids': selected, 'goal': settings['sprint_goal'],
        'start_date': dates[0], 'end_date': dates[sprint_length - 1],
        'capacity_working_days': settings['capacity_working_days']}
    if 'existing_sprint_id' in proposal:
        result['next_sprint']['existing_sprint_id'] = proposal['existing_sprint_id']
    by_id = {t['id']: t for t in result['tickets']}
    result['milestones'] = []
    for milestone in sorted(proposal['milestones'], key=lambda m: (m['sprint_index'], m['id'])):
        _require(set(milestone['required_ticket_ids']) <= set(tickets)
                 and milestone['component'] in components, 'J-12', 'unknown milestone reference')
        row = deepcopy(milestone)
        row['start_date'] = dates[(row['sprint_index'] - 1) * sprint_length]
        row['release_date'] = dates[row['sprint_index'] * sprint_length - 1]
        _require(all(t['due_date'] <= row['release_date'] for t in result['tickets']
                     if t['milestone'] == row['id']), 'J-06', 'ticket finishes after its milestone Release')
        _require(all(by_id[k]['due_date'] <= row['release_date'] for k in row['required_ticket_ids']),
                 'J-06', 'milestone precedes required work')
        # This slice selects only the next Sprint. Later assignments are not
        # inferred from dates: refuse until the brief selects all prerequisites.
        _require(row['sprint_index'] != 1 or set(row['required_ticket_ids']) <= set(selected), 'J-06',
                 'milestone prerequisites absent from Sprint selection; select them before planning the demo')
        row['demo_story'] = {'what_to_show': row['what_to_show'],
            'pass_checks': row['pass_checks'], 'depends_on': row['required_ticket_ids'],
            'sprint_index': row['sprint_index'], 'project': config['jira']['project_key'],
            'labels': deepcopy(settings['labels']),
            'story_points': row['demo_story_points'], 'priority': row['demo_priority'],
            'epic': by_id[row['required_ticket_ids'][0]]['epic'],
            'summary': f"Demonstrate {row['component']}: {row['what_to_show']}"}
        if 'existing_demo_issue_key' in row:
            row['demo_story']['existing_issue_key'] = row['existing_demo_issue_key']
        result['milestones'].append(row)
    # Later work is dated backlog, without a Sprint milestone Release.
    for ticket in result['tickets']:
        if ticket['id'] not in selected:
            ticket['milestone'] = None
    result['overlap_warnings'] = []
    def reachable(before, after):
        pending, seen = list(tickets[after]['dependencies']), set()
        while pending:
            key = pending.pop()
            if key == before:
                return True
            if key not in seen:
                seen.add(key)
                pending.extend(tickets[key]['dependencies'])
        return False
    keys = sorted(tickets)
    for i, left in enumerate(keys):
        for right in keys[i + 1:]:
            a, b = tickets[left], tickets[right]
            if (({p.casefold() for p in a['files']} & {p.casefold() for p in b['files']}
                    or set(a['components']) & set(b['components']))
                    and not reachable(left, right) and not reachable(right, left)):
                result['overlap_warnings'].append([left, right])
    result['plan_sha256'] = digest(result)
    return result


def check_plan(proposal, specification, config, plan, existing_tickets):
    """Recompute five mechanical criteria and boundary from explicit inputs.

    PASS describes supplied records only, never an observed Jira inventory or
    accepted specification, review, approval or permission to execute writes.
    """
    if not isinstance(plan, dict):
        raise ValueError('plan must be an object')
    if not isinstance(existing_tickets, list) or not all(
            isinstance(row, dict) and isinstance(row.get('summary'), str)
            and row['summary'].strip() for row in existing_tickets):
        raise ValueError('complete ticket-summary snapshot must be an array')
    checks = {key: {'status': 'UNEVALUATED', 'errors': []} for key in CRITERIA}
    from .jira_plan_writes import without_person_identifiers

    report = {'format': 'awf-jira-plan-mechanical-1', 'execution_authority': False,
        'checks': checks, 'plan_sha256': None,
        'snapshot_sha256': digest(without_person_identifiers(existing_tickets))}
    try:
        expected = build_plan(proposal, specification, config)
        report['plan_sha256'] = expected['plan_sha256']
        for row in checks.values():
            row['status'] = 'PASS'
        groups = {
            'J-01': ('coverage', 'source_specification_sha256'),
            'J-05': ('dependency_graph', 'overlap_warnings'),
            'J-06': ('critical_path', 'tickets', 'epics', 'milestones', 'next_sprint'),
            'J-09': ('tickets',),
            'J-12': ('planning_defaults', 'configuration_sha256', 'proposal_sha256')}
        for criterion, fields in groups.items():
            if any(plan.get(k) != expected[k] for k in fields):
                checks[criterion] = {'status': 'FAIL', 'errors': ['recomputed fields differ']}
        if plan != expected:
            checks['J-12'] = {'status': 'FAIL', 'errors': ['sealed plan differs']}
        if expected['overlap_warnings']:
            checks['J-05'] = {'status': 'FAIL', 'errors': ['overlapping scopes lack dependencies']}
        # Include inert demo-Story intents in the same duplicate/scope boundary.
        boundary_input = deepcopy(proposal)
        boundary_input['tickets'].extend({
            **m['demo_story'], 'id': m['id'], 'components': [m['component']]}
            for m in expected['milestones'])
        check_boundary(boundary_input, config, existing_tickets, require_observed=True)
    except PlanError as exc:
        checks[exc.criterion] = {'status': 'FAIL', 'errors': [str(exc)]}
    except (KeyError, TypeError, ValueError, OSError):
        checks['J-12'] = {'status': 'UNEVALUATED', 'errors': ['invalid or unavailable inputs']}
    report['status'] = 'PASS' if all(r['status'] == 'PASS' for r in checks.values()) else 'FAIL'
    return report
