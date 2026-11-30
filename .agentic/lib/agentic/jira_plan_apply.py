"""Apply a sealed, independently approved plan through governed controller ports.

The caller supplies the real slice-2 verifier's opaque result and trusted time.
This module never authenticates an owner, persists state, or accesses Jira. The
ports own durable intent, read-back and no-reissue fencing, including after a
process crash. Replaying completed operations retrieves their retained results.
Unresolved write fields refuse before the first port call; estimates in working
days are not story points and later Sprints cannot be inferred by these ports.
"""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import re
from typing import Protocol

from agentic import ValidationError
from agentic.canonical import jira_timestamp


class VerifiedApproval(Protocol):
    """Trusted verifier output, never a raw approval request or dictionary."""

    plan_sha256: str
    specification_sha256: str
    review_sha256: str
    expires_at: str
    verified: bool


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
        request = dict(operation_id=identity, plan_id=plan_id, project_id=project, **fields)
        steps.append(dict(operation_id=identity, item_id=item, step=step, port=kind, request=request))
        return identity

    releases = {}
    owners = {key: [] for key in ticket_ids}
    for row in milestones:
        _require(row['sprint_index'] == 1 and row['demo_story']['sprint_index'] == 1,
                 'Only the next Sprint is resolvable; later milestone Sprint unavailable')
        required = row['required_ticket_ids']
        _require(required and len(set(required)) == len(required) and set(required) <= ticket_ids,
                 'Invalid milestone ticket references')
        _require(row['release_date'] == plan['next_sprint']['end_date'],
                 'Milestone Release must be dated at its Sprint end')
        for key in required:
            owners[key].append(row['id'])
        releases[row['id']] = add(row['id'], 'release', 'create_release',
            plan_item_id=operation(row['id'], 'release-item'), name=row['id'],
            start_date=plan['next_sprint']['start_date'], release_date=row['release_date'])
    _require(all(len(values) == 1 for values in owners.values()),
             'Every ticket needs an unambiguous milestone Release')

    def issue_fields(row, points, description):
        _require(row['project'] == project_key, 'Foreign planned issue project')
        _require(type(points) is int and points in (1, 2, 3, 5, 8, 13, 21),
                 'Explicit story_points on the accepted scale required')
        return dict(summary=row['summary'], description=description, team=row['team'],
                    start_date=row['start_date'], due_date=row['due_date'],
                    story_points=points, labels=deepcopy(row['labels']))

    created_epics = {}
    for row in epics:
        _require(not row.get('existing_epic_key'), 'Existing Epic reuse is not a creation operation')
        created_epics[row['id']] = add(row['id'], 'epic', 'create_epic',
            plan_item_id=operation(row['id'], 'epic-item'),
            **issue_fields(row, row['relative_size'], row.get('description', row['summary'])))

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
            **issue_fields(row, row['story_points'], description),
            issue_type=row.get('issue_type', 'Task'), priority=row['priority'],
            parent_epic=_Ref(created_epics[row['epic']], 'key'),
            fix_version=_Ref(releases[owners[row['id']][0]], 'id'))
    for row in tickets:
        for dependency in sorted(row['dependencies']):
            step = 'dependency:' + dependency
            add(row['id'], step, 'link_issues', plan_item_id=operation(row['id'], step + '-item'),
                source=_Ref(created_tickets[dependency], 'key'),
                target=_Ref(created_tickets[row['id']], 'key'), relationship='blocks')
    sprint = add('next-sprint', 'ensure', 'ensure_next_sprint')

    def assign(item, creation):
        add(item, 'sprint', 'assign_to_sprint', issue=_Ref(creation, 'key'),
            creation_operation_id=creation, sprint_id=_Ref(sprint, 'id'))

    for key in selected:
        assign(key, created_tickets[key])
    for row in milestones:
        demo = row['demo_story']
        _require(set(demo['depends_on']) == set(row['required_ticket_ids'])
                 and demo['epic'] in epic_ids and demo['what_to_show'] == row['what_to_show']
                 and demo['pass_checks'] == row['pass_checks'], 'Milestone demo intent differs')
        fields = dict(demo, team=plan['planning_defaults']['team'],
            start_date=plan['next_sprint']['start_date'], due_date=row['release_date'])
        description = 'What to show: ' + demo['what_to_show'] + '\nPass checks:\n' + '\n'.join(demo['pass_checks'])
        creation = add(row['id'], 'demo', 'create_plan_ticket',
            plan_item_id=operation(row['id'], 'demo-item'),
            **issue_fields(fields, demo['story_points'], description),
            issue_type='Story', priority=demo['priority'],
            parent_epic=_Ref(created_epics[demo['epic']], 'key'), fix_version=_Ref(releases[row['id']], 'id'))
        assign(row['id'], creation)
        for dependency in sorted(row['required_ticket_ids']):
            step = 'demo-dependency:' + dependency
            add(row['id'], step, 'link_issues', plan_item_id=operation(row['id'], step + '-item'),
                source=_Ref(created_tickets[dependency], 'key'), target=_Ref(creation, 'key'), relationship='blocks')
    return steps


def apply_plan(plan, verified_approval: VerifiedApproval, ports, config, now):
    """Return observed operations, the stopped operation and unattempted tail.

    Admission errors raise ValidationError without calling any port. Exceptions
    from a port stop the plan; they are never retried here. A stopped operation
    may have written: its external outcome stays unknown, never claimed unwritten.
    Process termination propagates; restart with the same durable port store.
    """
    try:
        plan, config = deepcopy(plan), deepcopy(config)
        _require(isinstance(plan, dict) and plan.get('format') == 'awf-jira-plan-1'
                 and plan.get('execution_authority') is False, 'Sealed provisional plan required')
        bound = plan.get('plan_sha256')
        unsigned = {key: value for key, value in plan.items() if key != 'plan_sha256'}
        _require(_hash(bound) and _digest(unsigned) == bound, 'Plan seal differs')
        _require(not isinstance(verified_approval, dict)
                 and getattr(verified_approval, 'verified', None) is True, 'Verified approval required')
        _require(verified_approval.plan_sha256 == bound
                 and _hash(verified_approval.specification_sha256)
                 and verified_approval.specification_sha256 == plan['source_specification_sha256']
                 and _hash(verified_approval.review_sha256), 'Approval digest binding differs')
        _require(_time(now) < _time(verified_approval.expires_at), 'Approval expired')
        _require(plan['configuration_sha256'] == _digest(config), 'Plan configuration binding differs')
        enabled = config['jira']['enabled']
        _require(type(enabled) is bool, 'Explicit Jira enabled setting required')
        if not enabled:
            return dict(status='LOCAL_PROVISIONAL', plan_sha256=bound, written=[], stopped=[],
                        not_attempted=[], provisional_records=plan)
        steps = _compile(plan, config)
        _require(all(callable(ports.get(step['port'])) for step in steps), 'Required plan port unavailable')
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise ValidationError('Plan apply admission refused: ' + str(exc)) from None

    results = {}
    report = dict(status='APPLIED', plan_sha256=bound, written=[], stopped=[], not_attempted=[])

    def resolve(value):
        if isinstance(value, _Ref):
            return results[value.operation][value.field]
        return value

    def identity(step):
        return {key: step[key] for key in ('operation_id', 'item_id', 'step', 'port')}

    for index, step in enumerate(steps):
        try:
            request = {key: resolve(value) for key, value in step['request'].items()}
            observed = ports[step['port']](deepcopy(request))
            _require(isinstance(observed, dict) and observed.get('status') not in
                     ('STOPPED', 'UNKNOWN', 'INTENT', 'CREATED'), 'Port outcome unknown or STOPPED; never reissue')
            field = 'key' if step['port'] in ('create_epic', 'create_plan_ticket', 'assign_to_sprint') else 'id'
            _require(observed.get(field) is not None, 'Port observation identity unavailable; never reissue')
            if step['port'] == 'ensure_next_sprint':
                _require(observed.get('state') == 'future'
                         and jira_timestamp(observed['startDate']).date().isoformat() == plan['next_sprint']['start_date']
                         and jira_timestamp(observed['endDate']).date().isoformat() == plan['next_sprint']['end_date'],
                         'Observed Sprint dates differ from approved plan; no assignments permitted')
            results[step['operation_id']] = deepcopy(observed)
            report['written'].append(dict(identity(step), result=deepcopy(observed)))
        except Exception as exc:
            report['status'] = 'STOPPED'
            report['stopped'] = [dict(identity(step), outcome='UNKNOWN',
                reason='suspected external automation conflict; stopped without reissue: ' + str(exc))]
            report['not_attempted'] = [identity(pending) for pending in steps[index + 1:]]
            break
    return report
