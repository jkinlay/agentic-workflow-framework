"""Apply a sealed, independently approved plan through governed controller ports.

The caller supplies the real slice-2 verifier's opaque result and trusted time.
This module never authenticates an owner, persists state, or accesses Jira. The
ports own durable intent, read-back and no-reissue fencing, including after a
process crash. Replaying completed operations retrieves their retained results.
Sprint resolution now precedes Releases, Epics, tickets and every other write;
Release conflict preflight reads precede Sprint resolution. Approved dates are
checked before Sprint creation/reuse, in the configured site calendar.
Unresolved write fields refuse before the first port call; estimates in working
days are not story points and later Sprints cannot be inferred by these ports.
"""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re
import time
from weakref import WeakKeyDictionary

from agentic import ValidationError
from agentic.child_process import render_bounded_diagnostic
from agentic.jira_plan_writes import (PlanWriteStopped, require_sprint_dates,
                                     validate_write_request, normalized_observation,
                                     safe_retained, stop_reason, value_sha256)


_APPLY_CAPABILITIES = WeakKeyDictionary()


def require_apply_capability(capability, plan_ids):
    try:
        binding = _APPLY_CAPABILITIES.get(capability)
    except TypeError:
        binding = None
    _require(binding is not None and set(plan_ids) <= {binding[0]},
             'Verified apply capability required')
    return binding[1]


def _require(condition, reason):
    if not condition:
        raise ValidationError(reason)


def _digest(value):
    # Match the proposal builder's seal, including fractional working days.
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                            ensure_ascii=False, allow_nan=False).encode('utf-8')).hexdigest()


def _hash(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def _time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    _require(isinstance(value, datetime) and value.tzinfo is not None
             and value.utcoffset() is not None, 'Trusted timezone-aware time required')
    return value


@dataclass(frozen=True)
class _Ref:
    operation: str
    field: str


def _compile(plan, config):
    """Resolve every local reference/field before any external request."""
    steps = []
    identities = []
    plan_id = plan['plan_sha256']
    project = config['jira']['provider_project_id']
    project_key = config['jira']['project_key']
    mapping = plan['planning_defaults'].get('field_mapping')
    if mapping is not None:
        _require(all(value == config['jira']['plan_writes']['field_ids'][key]
                     for key, value in mapping.items()), 'Planning and write field mappings differ')
    epics, tickets, milestones = plan['epics'], plan['tickets'], plan['milestones']
    _require(epics and tickets and milestones, 'Plan inventories must not be empty')
    for row in epics + tickets + milestones:
        _require(isinstance(row['id'], str) and row['id'], 'Missing plan item identity')
        identities.append(row['id'])
    _require(len(set(identities)) == len(identities), 'Plan item identities collide')
    epic_ids = {row['id'] for row in epics}
    ticket_ids = {row['id'] for row in tickets}
    selected = plan['next_sprint']['ticket_ids']
    _require(isinstance(selected, list) and len(set(selected)) == len(selected)
             and set(selected) <= ticket_ids, 'Invalid Sprint selection')

    def operation(item, step):
        return 'jira-plan-' + _digest([plan_id, item, step])

    def add(item, step, kind, **fields):
        identity = operation(item, step)
        spec_item = json.dumps([item, step if step in ('release', 'demo', 'ensure') else 'issue'],
                               separators=(',', ':'))
        request = dict(operation_id=identity, plan_id=plan_id, project_id=project,
            specification_sha256=plan['source_specification_sha256'], specification_item_id=spec_item, **fields)
        steps.append(dict(operation_id=identity, item_id=item, step=step, port=kind, request=request, existing=None))
        return identity

    releases = {}
    milestone_ids = {row['id'] for row in milestones}
    owners = {row['id']: row.get('milestone') for row in tickets}
    _require(set(owners.values()) - {None} <= milestone_ids, 'Unknown ticket milestone Release')
    for row in milestones:
        _require(type(row['sprint_index']) is int and row['sprint_index'] >= 1
                 and row['demo_story']['sprint_index'] == row['sprint_index'], 'Invalid milestone Sprint')
        required = row['required_ticket_ids']
        _require(required and len(set(required)) == len(required) and set(required) <= ticket_ids,
                 'Invalid milestone ticket references')
        _require(row['sprint_index'] != 1 or row['release_date'] == plan['next_sprint']['end_date'],
                 'Milestone Release must be dated at its Sprint end')
        releases[row['id']] = add(row['id'], 'release', 'create_release',
            plan_item_id=operation(row['id'], 'release-item'), name=row['id'],
            start_date=row['start_date'], release_date=row['release_date'],
            **({'existing_release_id': row['existing_release_id']} if row.get('existing_release_id') is not None else {}))
        steps[-1]['existing'] = row.get('existing_release_id')

    def issue_fields(row, points, description):
        _require(row['project'] == project_key, 'Foreign planned issue project')
        _require(type(points) is int and points in (1, 2, 3, 5, 8, 13, 21),
                 'Explicit story_points on the accepted scale required')
        return dict(summary=row['summary'], description=description, team=row['team'],
                    start_date=row['start_date'], due_date=row['due_date'],
                    story_points=points, labels=deepcopy(row['labels']))

    created_epics = {}
    for row in epics:
        created_epics[row['id']] = add(row['id'], 'epic', 'create_epic',
            plan_item_id=operation(row['id'], 'epic-item'),
            **({'existing_issue_key': row['existing_epic_key']} if row.get('existing_epic_key') else {}),
            **issue_fields(row, row['relative_size'], row.get('description', row['summary'])))
        steps[-1]['existing'] = row.get('existing_epic_key')

    created_tickets = {}
    for row in tickets:
        _require(row['epic'] in epic_ids and set(row['dependencies']) <= ticket_ids
                 and row['id'] not in row['dependencies'], 'Invalid ticket references')
        description = '\n'.join([row['summary'], 'Acceptance criteria:', *[
            ac['text'] + ' [' + ', '.join(ac['requirements']) + ']'
            for ac in row['acceptance_criteria']], 'Named test: ' + row['named_test'],
            'Estimate: ' + str(row['estimate']['working_days']) + ' working days',
            'Assumptions: ' + '; '.join(row['estimate']['assumptions']),
            'Risk tier: ' + str(row['risk_tier']), 'Closure: ' + row['closure_standard']])
        created_tickets[row['id']] = add(row['id'], 'ticket', 'create_plan_ticket',
            plan_item_id=operation(row['id'], 'ticket-item'),
            **({'existing_issue_key': row['existing_issue_key']} if row.get('existing_issue_key') else {}),
            **issue_fields(row, row['story_points'], description),
            issue_type=row.get('issue_type', 'Task'), priority=row['priority'],
            parent_epic=_Ref(created_epics[row['epic']], 'key'),
            **({'fix_version': _Ref(releases[owners[row['id']]], 'id')}
               if row['id'] in selected and owners[row['id']] is not None else {}))
        steps[-1]['existing'] = row.get('existing_issue_key')
    for row in tickets:
        for dependency in sorted(row['dependencies']):
            step = 'dependency:' + dependency
            add(row['id'], step, 'link_issues', plan_item_id=operation(row['id'], step + '-item'),
                source=_Ref(created_tickets[dependency], 'key'),
                target=_Ref(created_tickets[row['id']], 'key'), relationship='blocks')
    sprint = add('next-sprint', 'ensure', 'ensure_next_sprint',
        start_date=plan['next_sprint']['start_date'], end_date=plan['next_sprint']['end_date'],
        **({'existing_sprint_id': plan['next_sprint']['existing_sprint_id']}
           if plan['next_sprint'].get('existing_sprint_id') is not None else {}))
    steps[-1]['existing'] = plan['next_sprint'].get('existing_sprint_id')
    steps.insert(0, steps.pop())

    def assign(item, creation):
        origin = next(step for step in steps if step['operation_id'] == creation)
        add(item, 'sprint', 'assign_to_sprint', issue=_Ref(creation, 'key'),
            creation_operation_id=creation, sprint_id=_Ref(sprint, 'id'),
            **({'existing_issue_key': origin['existing']} if origin['existing'] is not None else {}))
        steps[-1]['request']['specification_item_id'] = origin['request']['specification_item_id']

    for key in selected:
        assign(key, created_tickets[key])
    for row in milestones:
        demo = row['demo_story']
        _require(set(demo['depends_on']) == set(row['required_ticket_ids'])
                 and demo['epic'] in epic_ids and demo['what_to_show'] == row['what_to_show']
                 and demo['pass_checks'] == row['pass_checks'], 'Milestone demo intent differs')
        fields = dict(demo, team=plan['planning_defaults']['team'],
            start_date=row['start_date'], due_date=row['release_date'])
        description = 'What to show: ' + demo['what_to_show'] + '\nPass checks:\n' + '\n'.join(demo['pass_checks'])
        creation = add(row['id'], 'demo', 'create_plan_ticket',
            plan_item_id=operation(row['id'], 'demo-item'),
            **({'existing_issue_key': demo['existing_issue_key']} if demo.get('existing_issue_key') else {}),
            **issue_fields(fields, demo['story_points'], description),
            issue_type=demo.get('issue_type', 'Story'), priority=demo['priority'],
            parent_epic=_Ref(created_epics[demo['epic']], 'key'),
            **({'fix_version': _Ref(releases[row['id']], 'id')} if row['sprint_index'] == 1 else {}))
        _require(demo.get('issue_type', 'Story') == 'Story', 'Milestone demo must be a Story')
        steps[-1]['existing'] = demo.get('existing_issue_key')
        if row['sprint_index'] == 1:
            assign(row['id'], creation)
        for dependency in sorted(row['required_ticket_ids']):
            step = 'demo-dependency:' + dependency
            add(row['id'], step, 'link_issues', plan_item_id=operation(row['id'], step + '-item'),
                source=_Ref(created_tickets[dependency], 'key'), target=_Ref(creation, 'key'), relationship='blocks')
    # Reference values are not yet observed. Validate with canonical typed
    # placeholders, preserving distinct reference identities (including links).
    refs = {}
    origins = {step['operation_id']: step for step in steps}
    for step in steps:
        request = {}
        for name, value in step['request'].items():
            if isinstance(value, _Ref):
                token = (value.operation, value.field)
                refs.setdefault(token, len(refs) + 1)
                existing = origins[value.operation]['existing']
                value = existing if existing is not None else (
                    project_key + '-' + str(refs[token]) if value.field == 'key'
                    else refs[token] if name == 'sprint_id' else str(refs[token]))
            request[name] = value
        validate_write_request(step['port'], request, config['jira'])
        step['validation_request'] = request
    return steps


def apply_plan(plan, verified_approval, ports, config, now):
    """Return observed operations, the stopped operation and unattempted tail.

    Admission errors raise ValidationError without calling any port. Exceptions
    from a port stop the plan; they are never retried here. Reports distinguish
    pre-request refusal, observed mismatch and unknown external outcome.
    Process termination propagates; restart with the same durable port store.
    """
    started = time.monotonic()
    admitted_now = _time(now() if callable(now) else now)

    def check_approval():
        from .jira_plan_commands import VerifiedPlanApproval
        _require(type(verified_approval) is VerifiedPlanApproval, 'Verified approval required')
        current = _time(now()) if callable(now) else admitted_now + timedelta(seconds=time.monotonic() - started)
        if current >= _time(verified_approval.expires_at):
            raise PlanWriteStopped('VALIDATION_REFUSED', 'Approval expired')
        verified_approval.recheck(plan, config, current)

    try:
        plan, config = deepcopy(plan), deepcopy(config)
        _require(isinstance(plan, dict) and plan.get('format') == 'awf-jira-plan-1'
                 and plan.get('execution_authority') is False, 'Sealed provisional plan required')
        bound = plan.get('plan_sha256')
        unsigned = {key: value for key, value in plan.items() if key != 'plan_sha256'}
        _require(_hash(bound) and _digest(unsigned) == bound, 'Plan seal differs')
        from .jira_plan_commands import VerifiedPlanApproval
        _require(type(verified_approval) is VerifiedPlanApproval
                 and verified_approval.verified is True, 'Verified approval required')
        _require(verified_approval.plan_sha256 == bound
                 and _hash(verified_approval.specification_sha256)
                 and verified_approval.specification_sha256 == plan['source_specification_sha256']
                 and _hash(verified_approval.review_sha256), 'Approval digest binding differs')
        check_approval()
        sealed_config = deepcopy(config)
        for name in ('working_weekdays', 'holidays'):
            if name in sealed_config.get('operating_calendar', {}):
                sealed_config['operating_calendar'][name].sort()
        _require(plan['configuration_sha256'] == _digest(sealed_config), 'Plan configuration binding differs')
        enabled = config['jira']['enabled']
        _require(type(enabled) is bool, 'Explicit Jira enabled setting required')
        if not enabled:
            return safe_retained(dict(status='LOCAL_PROVISIONAL', plan_sha256=bound, written=[], stopped=[],
                        not_attempted=[], replayed=[], adopted=[], observed=[], provisional_records=plan), config['jira'])
        steps = _compile(plan, config)
        _require(all(callable(ports.get(step['port'])) for step in steps), 'Required plan port unavailable')
        _require(callable(ports.get('prepare_plan_apply')) and callable(ports.get('check_plan_releases')),
                 'Governed plan admission ports required')
        # No importable capability value or constructor: only verified apply
        # can issue one, scoped to this plan and its live approval recheck.
        class ApplyCapability:
            pass
        capability = ApplyCapability()
        _APPLY_CAPABILITIES[capability] = (bound, check_approval)
        adopted = ports['prepare_plan_apply'](steps, capability=capability)
    except BaseException as exc:
        if 'capability' in locals():
            _APPLY_CAPABILITIES.pop(capability, None)
        if not isinstance(exc, (KeyError, TypeError, ValueError, AttributeError, OverflowError)):
            raise
        # Every refusal class has fixed public details. Even validation
        # exceptions can contain provider values; never retain their text.
        refusals = (
            (ValidationError, 'validation failed'),
            (KeyError, 'required input missing'),
            (TypeError, 'input type invalid'),
            (ValueError, 'input value invalid'),
            (AttributeError, 'input shape invalid'),
            (OverflowError, 'input numeric range invalid'),
        )
        detail = next(message for kind, message in refusals if isinstance(exc, kind))
        reason = 'Plan apply admission refused: ' + detail
        raise ValidationError(render_bounded_diagnostic(
            reason, code='PLAN_APPLY_ADMISSION_REFUSED')) from None

    try:
        results = {}
        report = dict(status='APPLIED', plan_sha256=bound, written=[], replayed=[], adopted=[], observed=[], stopped=[], not_attempted=[])

        def resolve(value):
            if isinstance(value, _Ref):
                return results[value.operation][value.field]
            return value

        def identity(step):
            return {key: step[key] for key in ('operation_id', 'item_id', 'step', 'port')}

        def stop(step, exc, pending):
            if isinstance(exc, PlanWriteStopped):
                outcome = exc.stop_kind
            elif isinstance(exc, ValidationError):
                outcome = 'VALIDATION_REFUSED'
            else:
                outcome = 'UNKNOWN_OUTCOME'
            report['status'] = 'STOPPED'
            report['stopped'] = [dict(identity(step), outcome=outcome,
                                      reason=stop_reason(outcome), reason_sha256=value_sha256(stop_reason(outcome)))]
            report['not_attempted'] = [identity(row) for row in pending]

        try:
            check_approval()
            ports['check_plan_releases'](steps, adopted, capability=capability)
        except Exception as exc:
            release = next(step for step in steps if step['port'] == 'create_release')
            stop(release, exc, [step for step in steps if step is not release])
            return safe_retained(report, config['jira'])

        for index, step in enumerate(steps):
            try:
                check_approval()
                request = {key: resolve(value) for key, value in step['request'].items()}
                observed = ports[step['port']](deepcopy(request), before_write=check_approval, capability=capability)
                category = 'replayed' if getattr(observed, 'replayed', False) else 'written'
                if hasattr(observed, 'wrote') and not observed.wrote and not observed.replayed:
                    category = 'adopted' if step['existing'] is not None else 'observed'
                if not isinstance(observed, dict) or observed.get('status') in ('STOPPED', 'UNKNOWN', 'INTENT', 'CREATED'):
                    raise PlanWriteStopped('UNKNOWN_OUTCOME', 'Port outcome unknown or STOPPED; never reissue')
                field = 'key' if step['port'] in ('create_epic', 'create_plan_ticket', 'assign_to_sprint') else 'id'
                if observed.get(field) is None:
                    raise PlanWriteStopped('UNKNOWN_OUTCOME', 'Port observation identity unavailable; never reissue')
                if step['port'] == 'ensure_next_sprint':
                    try:
                        _require(observed.get('state') == 'future', 'Observed Sprint is not future')
                        require_sprint_dates(observed, step['request'], config['jira']['plan_writes'])
                    except (ValidationError, KeyError, ValueError) as exc:
                        raise PlanWriteStopped('OBSERVED_MISMATCH', str(exc)) from None
                results[step['operation_id']] = deepcopy(observed)
                report[category].append(dict(identity(step), result=normalized_observation(
                    step['port'], observed, config['jira']['plan_writes'])))
            except Exception as exc:
                stop(step, exc, steps[index + 1:])
                break
        return safe_retained(report, config['jira'])
    finally:
        _APPLY_CAPABILITIES.pop(capability, None)
