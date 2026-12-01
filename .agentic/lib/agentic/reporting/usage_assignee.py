"""Dormant projection of reference Jira observations, with Unknown fallback.

The existing adapter returns issue_key/observed_at from observe_issue_identity,
and issue_key/issue_type/snapshot/observed_at from observe_issue_policy. Neither
carries assignee evidence, so both yield Unknown. read_assignment recovers
labels/comments only. This module performs no transport, storage or writes.

KNOWN/UNASSIGNED await the adapter slice: an observation-only GET must request
?fields=assignee,project,updated and retain response id/key plus fields.assignee,
fields.project and fields.updated in its observation record. No current adapter
reader produces that record. Missing fields.assignee must never mean null.

An independent trusted-host verifier must bind the complete request, including
accepted scope, run start, response digest and provider identity. Neither worker
JSON nor a digest authenticates it. The verifier supplies a tenant-scoped opaque
person ID from a protected mapping. Raw account IDs never enter the projection.
The in-memory capability cannot be reconstructed from serialized report input.
"""
from collections.abc import Mapping
from copy import deepcopy

from ..canonical import canonical, jira_timestamp, timestamp
from .delivery import require
from .usage_contracts import (closed, membership as make_membership, record_digest,
    run_attribution, text, unknown_membership, validate_context, validate_membership)


_TOKEN = object()
_PROVIDER = {'cloud_id', 'site', 'project_id', 'project_key', 'controller_actor_id'}


class _Observation(Mapping):
    """Process-local verified result, not a JSON trust assertion."""
    def __init__(self, value, token):
        require(token is _TOKEN, 'USAGE_OBSERVATION_CAPABILITY')
        self._value = deepcopy(value)

    def __getitem__(self, key):
        return deepcopy(self._value[key])

    def __iter__(self):
        return iter(self._value)

    def __len__(self):
        return len(self._value)

    def __deepcopy__(self, memo):
        return self

    def __repr__(self):
        return repr(self._value)


def assignee_observation(*, scope, run_id, started_at, observed_at, jira_enabled,
                         provider_project_id, project_key, provider=None, issue=None, verify=None):
    """Return run-start attribution inputs; never fetch or restate historical Jira.

    Disabled/unavailable/stale reads yield Unknown. Explicit authenticated null
    means Unassigned. Identity mismatches and forged verifier responses refuse.
    verify(request) is infrastructure supplied, never loaded from records/config.
    Exact start equality deliberately rejects even recent pre-start observations;
    no freshness interval is guessed and no intra-run split is inferred.
    """
    scope = validate_context(scope)
    text(run_id)
    start = timestamp(started_at)
    require(type(jira_enabled) is bool, 'USAGE_JIRA_ENABLED')
    result = dict(kind='ticket_attribution_observation', version=1, scope=scope,
        run_id=run_id, started_at=started_at, observed_at=None, evidence_id=None,
        observation_id=None, response_digest=None, assignee=unknown_membership()['assignee'], reason=None)

    def unknown(reason):
        result['reason'] = reason
        return _Observation(result, _TOKEN)

    if not jira_enabled:
        return unknown('JIRA_DISABLED')
    for value in (provider_project_id, project_key):
        text(value)
    if issue is None:
        return unknown('JIRA_UNAVAILABLE')
    provider, issue = deepcopy(provider), deepcopy(issue)
    closed(provider, _PROVIDER)
    for value in provider.values():
        text(value, 2048)
    require(provider['cloud_id'] == scope['tenant_id']
            and provider['project_id'] == provider_project_id and provider['project_key'] == project_key,
            'USAGE_JIRA_PROVIDER_MISMATCH')
    if isinstance(issue, dict) and 'issue_key' in issue:
        # Admit the existing readers exactly; these records cannot establish a
        # person or immutable provider issue ID. Never promote names or labels.
        if 'snapshot' in issue:
            closed(issue, {'issue_key', 'issue_type', 'snapshot', 'observed_at'})
            snapshot = issue['snapshot']
            closed(snapshot, {'issue_id', 'project_key', 'epic_ids', 'labels',
                              'component_ids', 'summary'})
            require(snapshot['issue_id'] == scope['ticket_id'], 'USAGE_JIRA_ISSUE_MISMATCH')
            require(snapshot['project_key'] == project_key, 'USAGE_JIRA_PROJECT_MISMATCH')
            require(issue['issue_type'] in ('LEAF', 'EPIC'), 'USAGE_JIRA_ISSUE_TYPE')
        else:
            closed(issue, {'issue_key', 'observed_at'})
        require(issue['issue_key'] == scope['ticket_id'], 'USAGE_JIRA_ISSUE_MISMATCH')
        require(timestamp(issue['observed_at']) <= start, 'USAGE_JIRA_FUTURE_OBSERVATION')
        return unknown('ASSIGNEE_UNAVAILABLE')
    # Future adapter slice only: authenticated raw response evidence, including
    # fields.assignee, remains bound to the independent verifier's full request.
    require(isinstance(issue, dict) and issue.get('id') == scope['issue_id']
            and issue.get('key') == scope['ticket_id'], 'USAGE_JIRA_ISSUE_MISMATCH')
    fields = issue.get('fields')
    require(isinstance(fields, dict) and isinstance(fields.get('project'), dict)
            and fields['project'].get('id') == provider_project_id
            and fields['project'].get('key') == project_key, 'USAGE_JIRA_PROJECT_MISMATCH')
    if 'assignee' not in fields:
        return unknown('ASSIGNEE_UNAVAILABLE')
    if observed_at is None:
        return unknown('JIRA_OBSERVATION_TIME_MISSING')
    observed = timestamp(observed_at)
    require(observed <= start, 'USAGE_JIRA_FUTURE_OBSERVATION')
    if observed != start:
        return unknown('NOT_AT_RUN_START')
    if fields.get('updated') is None:
        return unknown('JIRA_UPDATE_TIME_MISSING')
    require(jira_timestamp(fields['updated']) <= observed, 'USAGE_JIRA_FUTURE_UPDATE')
    request = dict(scope=scope, run_id=run_id, started_at=started_at, observed_at=observed_at,
        provider_project_id=provider_project_id, project_key=project_key,
        provider=deepcopy(provider), issue=deepcopy(issue), response_digest=record_digest(issue))
    require(callable(verify), 'USAGE_ASSIGNEE_INDEPENDENT_VERIFIER_REQUIRED')
    verified = deepcopy(verify(deepcopy(request)))
    closed(verified, {'status', 'evidence_id', 'observation_id', 'request', 'person_id'})
    require(verified['status'] == 'VERIFIED' and canonical(verified['request']) == canonical(request),
            'USAGE_ASSIGNEE_VERIFIER_MISMATCH')
    for field in ('evidence_id', 'observation_id'):
        text(verified[field])
    result.update(observed_at=observed_at, evidence_id=verified['evidence_id'],
        observation_id=verified['observation_id'], response_digest=request['response_digest'])
    if 'assignee' in fields and fields['assignee'] is None:
        result['assignee'] = dict(status='UNASSIGNED', person_id=None, display_name=None)
    else:
        assignee = fields.get('assignee')
        if not (isinstance(assignee, dict) and isinstance(assignee.get('accountId'), str)
                and assignee['accountId'] and isinstance(assignee.get('displayName'), str)
                and assignee['displayName']):
            return unknown('ASSIGNEE_UNAVAILABLE')
        text(verified['person_id'])
        require(verified['person_id'] != assignee['accountId'], 'USAGE_PERSON_MAPPING_REQUIRED')
        result['assignee'] = dict(status='KNOWN', person_id=verified['person_id'],
                                  display_name=assignee['displayName'])
    make_membership(assignee=result['assignee'])
    return _Observation(result, _TOKEN)


def attribution_input(observation, *, record_id, membership):
    """Freeze one verified start; caller supplies independently accepted Sprint/Epic.

    Missing Jira observations cannot borrow today's person or memberships. The
    returned standard record can be retained by a future protected writer; this
    function stores nothing. Serialized dictionaries cannot grant trust here.
    """
    require(type(observation) is _Observation, 'USAGE_OBSERVATION_CAPABILITY')
    value = dict(observation)
    member = validate_membership(membership)
    if value['observed_at'] is None:
        member = unknown_membership()
    else:
        member['assignee'] = value['assignee']
    return run_attribution(record_id=record_id, scope=value['scope'], run_id=value['run_id'],
        started_at=value['started_at'], observed_at=value['observed_at'],
        evidence_id=value['evidence_id'], membership=member)
