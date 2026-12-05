"""Reference controller ports for an already approved plan.

This transport boundary confers no planning/owner authority. The controller
must admit the approved plan before calling it. Intent files fence POSTs even
across restarts; uncertain outcomes require independent reconciliation.
"""
from copy import deepcopy
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from html import unescape
from hashlib import sha256
import json
import os
import re
from urllib.parse import quote

from agentic import ValidationError
from agentic.canonical import canonical, fingerprint, jira_timestamp
from agentic.child_process import redact_retention_credentials, render_diagnostic
from agentic.policy import inside_scope
from agentic.provider_identity import require_jira_write_identity
from agentic.reporting.usage_contracts import record_digest


def require(condition, message):
    if not condition:
        raise ValidationError(message)


def text(value, name):
    require(isinstance(value, str) and 0 < len(value) <= 4096
            and not any(ord(c) < 32 for c in value), name + ' is invalid')
    return value


def day(value):
    require(isinstance(value, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value), 'Invalid plan date')
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValidationError('Invalid plan date') from None


def sprint_matches(observed, expected, names, settings):
    for name in names:
        actual, wanted = observed.get(name), expected.get(name)
        if name in ('startDate', 'endDate') and actual is not None and wanted is not None:
            if sprint_day(actual, settings) != sprint_day(wanted, settings):
                return False
        elif actual != wanted:
            return False
    return True


def description_text(value):
    """Compare textual content across Markdown and Jira document rendering."""
    def content_text(node):
        if isinstance(node, str):
            return node
        require(isinstance(node, dict), 'Description text is unavailable')
        if node.get('type') == 'text':
            return node.get('text')
        if node.get('type') == 'hardBreak':
            return ' '
        children = node.get('content')
        require(isinstance(children, list), 'Description text is unavailable')
        separator = '' if node.get('type') in ('paragraph', 'heading') else ' '
        return separator.join(content_text(child) for child in children)
    value = content_text(value)
    require(isinstance(value, str), 'Description text is unavailable')
    value = unescape(value)
    value = re.sub(r'(?m)^\s*(?:#{1,6}\s+|[-+*]\s+|\d+[.)]\s+|>\s*)', '', value)
    value = re.sub(r'(?m)^\s*```[^\n]*$', '', value)
    value = re.sub(r'!?\[([^\]]+)\]\([^\n)]*\)', r'\1', value)
    value = re.sub(r'(\*\*|__|~~|`)', '', value)
    value = re.sub(r'(?<!\w)[*_](\S(?:.*?\S)?)[*_](?!\w)', r'\1', value)
    return ' '.join(value.split())


kinds = ('create_epic', 'create_plan_ticket', 'create_release', 'link_issues',
         'ensure_next_sprint', 'assign_to_sprint')
envelope = {'operation_id', 'plan_id', 'project_id'}
shapes = {
    'create_epic': {'plan_item_id', 'summary', 'description', 'team', 'start_date', 'due_date', 'story_points', 'labels'},
    'create_plan_ticket': {'summary', 'description', 'team', 'start_date', 'due_date', 'story_points',
                           'plan_item_id', 'labels', 'issue_type', 'priority', 'parent_epic'},
    'create_release': {'plan_item_id', 'name', 'start_date', 'release_date'},
    'link_issues': {'plan_item_id', 'source', 'target', 'relationship'},
    'ensure_next_sprint': set(),
    'assign_to_sprint': {'issue', 'creation_operation_id', 'sprint_id'},
}
optional = {kind: {'specification_sha256', 'specification_item_id'} for kind in kinds}
optional['create_epic'] |= {'existing_issue_key'}
optional['create_plan_ticket'] |= {'existing_issue_key', 'fix_version'}
optional['create_release'] |= {'existing_release_id'}
optional['ensure_next_sprint'] |= {'start_date', 'end_date', 'existing_sprint_id'}
optional['assign_to_sprint'] |= {'existing_issue_key'}

STOP_KINDS = ('VALIDATION_REFUSED', 'OBSERVED_MISMATCH', 'UNKNOWN_OUTCOME')


class PlanWriteStopped(ValidationError):
    def __init__(self, stop_kind, reason):
        self.stop_kind = stop_kind if stop_kind in STOP_KINDS else 'UNKNOWN_OUTCOME'
        super().__init__(reason)


def stop_reason(kind):
    if kind == 'VALIDATION_REFUSED':
        return 'validation refused before POST; reconcile without another POST'
    if kind == 'OBSERVED_MISMATCH':
        return 'suspected external automation conflict; observed read-back mismatch; never reissue'
    return 'suspected external automation conflict; outcome unknown; never reissue'


class WriteResult(dict):
    """Expose the minimal normalized observation and write/replay provenance."""
    def __init__(self, value, *, wrote=False, replayed=False):
        super().__init__(deepcopy(value))
        self.wrote, self.replayed = wrote, replayed


def value_sha256(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                             ensure_ascii=False, allow_nan=False).encode('utf-8')).hexdigest()


def without_person_identifiers(value):
    """Discard person metadata before retention or digesting; never pseudonymize it."""
    if isinstance(value, dict):
        result = {}
        for name, item in value.items():
            normalized = re.sub(r'[^a-z0-9]', '', name.casefold()) if isinstance(name, str) else ''
            if normalized in ('actor', 'observedactor'):
                result[name] = 'unknown'
            elif normalized.removesuffix('sha256').removesuffix('hash').removesuffix('hmac') not in (
                    'actor', 'observedactor', 'accountid', 'email', 'emailaddress', 'displayname',
                    'updatedby', 'creator', 'reporter', 'assignee', 'author', 'user', 'users',
                    'actorid', 'actorlogin', 'observedactorid', 'observedactorlogin',
                    'avatarurl', 'avatarurls'):
                result[name] = without_person_identifiers(item)
        return result
    if isinstance(value, list):
        return [without_person_identifiers(item) for item in value]
    return value


def safe_retained(value, jira):
    """Apply the existing diagnostic redactors at every retention boundary.

    Drop person and credential fields recursively, including their entire values. Preserve
    safe approved multiline text. Other unsafe strings and keys become digests
    of their entire original value, rather than partially disclosing diagnostics.
    """
    value = without_person_identifiers(value)
    if isinstance(value, dict):
        result = {}
        for name, item in value.items():
            normalized = re.sub(r'[^a-z0-9]', '', name.casefold()) if isinstance(name, str) else ''
            if normalized in ('auth', 'pwd') or any(part in normalized for part in (
                    'token', 'password', 'passwd', 'authorization', 'cookie',
                    'apikey', 'secret', 'bearer', 'credential', 'passphrase',
                    'privatekey', 'accesskey', 'sessionkey')):
                continue
            retained_name = safe_retained(name, jira) if isinstance(name, str) else name
            require(retained_name not in result, 'Retained diagnostic key collision')
            result[retained_name] = safe_retained(item, jira)
        return result
    if isinstance(value, list):
        return [safe_retained(item, jira) for item in value]
    if isinstance(value, str):
        credentials = tuple(os.environ.get(jira.get(name, '')) for name in ('token_env', 'email_env'))
        redacted = redact_retention_credentials(value, credentials=credentials)
        escaped = ''.join(f'\\x{ord(c):02x}' if ord(c) < 32 or 127 <= ord(c) <= 159 else c for c in value)
        if redacted != value or render_diagnostic(value, credentials=credentials) != escaped:
            return 'sha256:' + value_sha256(value)
    if type(value) is float:
        return int(value) if value.is_integer() else str(value)
    return value


def issue_read_fields(kind, settings):
    """Closed selectors, including only comparison and stop-evidence fields."""
    names = ['project', 'updated']
    if kind in ('create_epic', 'create_plan_ticket'):
        names += ['issuetype', 'summary', 'description', 'labels', 'duedate']
        names += [settings['field_ids'][name] for name in ('team', 'start_date', 'story_points')]
        if kind == 'create_plan_ticket':
            names += ['parent', 'priority', 'fixVersions']
    elif kind == 'parent':
        names += ['issuetype']
    elif kind == 'link_issues':
        names += ['issuelinks']
    elif kind == 'assign_to_sprint':
        names += [settings['field_ids']['sprint']]
    return names


def normalized_observation(kind, value, settings):
    """Project only compared fields; never carry provider display metadata."""
    def pick(source, names):
        return {name: deepcopy(source[name]) for name in names if name in source}

    if kind == 'link_issues':
        result = pick(value, ('id',))
        result['type'] = pick(value.get('type', {}), ('outward', 'inward'))
        result['outwardIssue'] = pick(value.get('outwardIssue', {}), ('key',))
        return result
    if kind == 'create_release':
        return pick(value, ('id', 'projectId', 'name', 'startDate', 'releaseDate', 'released', 'archived'))
    if kind == 'ensure_next_sprint':
        return pick(value, ('id', 'originBoardId', 'name', 'state', 'startDate', 'endDate'))
    result = pick(value, ('id', 'key'))
    fields = value.get('fields', {})
    names = [name for name in issue_read_fields(kind, settings) if name not in ('updated', 'updatedBy')]
    result['fields'] = pick(fields, names)
    shapes = {'project': ('id', 'key'), 'issuetype': ('name',), 'parent': ('key',), 'priority': ('name',)}
    for name, shape in shapes.items():
        if name in result['fields']:
            result['fields'][name] = pick(fields[name], shape)
    mapping = settings['field_ids']
    team = mapping['team']
    if isinstance(result['fields'].get(team), dict):
        result['fields'][team] = fields[team].get('id')
    if 'description' in result['fields']:
        rendered = description_text(fields['description'])
        result['fields']['description'] = dict(type='doc', version=1, content=[
            dict(type='paragraph', content=[dict(type='text', text=rendered)] if rendered else [])])
    if 'fixVersions' in result['fields']:
        result['fields']['fixVersions'] = [pick(item, ('id',)) for item in fields['fixVersions']]
    if isinstance(result['fields'].get(mapping['sprint']), list):
        result['fields'][mapping['sprint']] = [pick(item, ('id', 'state')) for item in fields[mapping['sprint']]]
    return result


def hashed_observation(value):
    """Hash comparison evidence only after discarding person metadata."""
    value = without_person_identifiers(value)
    result = {name: {'sha256': value_sha256(item)} for name, item in value.items() if name != 'fields'}
    if isinstance(value.get('fields'), dict):
        result['fields'] = {name: {'sha256': value_sha256(item)} for name, item in value['fields'].items()}
    return result


def issue_key(jira, value):
    require(isinstance(value, str) and re.fullmatch(re.escape(jira['project_key']) + r'-[1-9][0-9]*', value),
            'Issue must belong to the accepted project')
    return value


def site_zone(settings):
    try:
        return ZoneInfo(settings.get('site_timezone') or 'UTC')
    except (ValueError, KeyError, TypeError):
        raise ValidationError('Invalid configured site timezone') from None


def sprint_day(value, settings):
    return jira_timestamp(value).astimezone(site_zone(settings)).date()


def require_sprint_dates(value, request, settings):
    if 'start_date' in request:
        require(sprint_day(value['startDate'], settings) == day(request['start_date'])
                and sprint_day(value['endDate'], settings) == day(request['end_date']),
                'Sprint dates differ from approved plan')
    if 'existing_sprint_id' in request:
        require(value['id'] == request['existing_sprint_id'], 'Existing Sprint identity differs')


def validate_write_request(kind, request, jira, policy=None):
    """Pure port admission, shared with whole-plan preflight; makes no requests."""
    require(isinstance(request, dict) and envelope | shapes[kind] <= set(request) <= envelope | shapes[kind] | optional[kind], 'Invalid plan write request')
    for name in envelope:
        text(request[name], name)
    if 'plan_item_id' in request:
        text(request['plan_item_id'], 'Plan item ID')
    policy = policy or {'jira': jira}
    require(jira['enabled'] is True and policy['jira']['enabled'] is True, 'JIRA_DISABLED')
    require(request['project_id'] == jira['provider_project_id'] == policy['jira']['provider_project_id']
            and jira['project_key'] == policy['jira']['project_key'], 'Plan write requires accepted project')
    if 'specification_sha256' in request or 'specification_item_id' in request:
        require(isinstance(request.get('specification_sha256'), str) and re.fullmatch('[0-9a-f]{64}', request['specification_sha256']), 'Invalid specification digest')
        text(request.get('specification_item_id'), 'Specification item ID')
    settings = jira.get('plan_writes', {})
    mappings = settings.get('field_ids', {})
    require(isinstance(mappings, dict) and set(mappings) == {'team', 'start_date', 'story_points', 'sprint'}
            and all(isinstance(v, str) and re.fullmatch(r'customfield_[1-9][0-9]*', v) for v in mappings.values())
            and len(set(mappings.values())) == 4, 'Missing or invalid configured Jira field mapping')
    if kind in ('ensure_next_sprint', 'assign_to_sprint'):
        require(type(settings.get('board_id')) is int and settings['board_id'] > 0, 'Missing configured board ID')
    if kind == 'ensure_next_sprint':
        site_zone(settings)
        require(('start_date' in request) == ('end_date' in request), 'Both approved Sprint dates required')
        if 'start_date' in request:
            require(day(request['start_date']) < day(request['end_date']), 'Sprint dates are reversed')
        if 'existing_sprint_id' in request:
            require(type(request['existing_sprint_id']) is int and request['existing_sprint_id'] > 0, 'Invalid existing Sprint ID')
        pattern = settings.get('sprint_name_pattern')
        require(isinstance(pattern, str) and '{start_date}' in pattern
                and '{' not in pattern.replace('{start_date}', '') and '}' not in pattern.replace('{start_date}', ''),
                'Missing configured sprint name pattern')
        text(pattern, 'Sprint name pattern')
        require(type(settings.get('sprint_length_days')) is int and 1 <= settings['sprint_length_days'] <= 365,
                'Missing configured sprint length')
    fields = None
    if kind in ('create_epic', 'create_plan_ticket'):
        if 'existing_issue_key' in request:
            issue_key(jira, request['existing_issue_key'])
        for name in ('summary', 'team'):
            text(request[name], name)
        description = request['description']
        require(isinstance(description, str) and 0 < len(description) <= 32768
                and not any(ord(c) < 32 and c not in '\n\r\t' for c in description), 'Invalid plan description')
        require(day(request['start_date']) <= day(request['due_date']), 'Plan dates are reversed')
        require(type(request['story_points']) is int and request['story_points'] in (1, 2, 3, 5, 8, 13, 21),
                'Plan relative size is outside the accepted scale')
        labels = request['labels']
        require(isinstance(labels, list) and all(isinstance(v, str) and v for v in labels)
                and len(set(labels)) == len(labels), 'Invalid plan labels')
        for label in labels:
            text(label, 'Plan label')
        fields = dict(project={'id': jira['provider_project_id']},
                      issuetype={'name': 'Epic' if kind == 'create_epic' else request['issue_type']},
                      summary=request['summary'], description=dict(type='doc', version=1, content=[
                          dict(type='paragraph', content=[dict(type='text', text=line)]) if line
                          else dict(type='paragraph', content=[])
                          for line in description.splitlines()]), labels=labels,
                      duedate=request['due_date'])
        fields.update({mappings['team']: request['team'], mappings['start_date']: request['start_date'],
                       mappings['story_points']: request['story_points']})
        if kind == 'create_plan_ticket':
            require(request['issue_type'] in ('Task', 'Story'), 'Planned leaf must be Task or Story')
            text(request['priority'], 'Plan priority')
            if 'fix_version' in request:
                text(request['fix_version'], 'Plan fix version')
            issue_key(jira, request['parent_epic'])
            fields.update(parent={'key': request['parent_epic']}, priority={'name': request['priority']},
                          fixVersions=[{'id': request['fix_version']}] if 'fix_version' in request else [])
    elif kind == 'create_release':
        text(request['name'], 'Release name')
        if 'existing_release_id' in request:
            text(request['existing_release_id'], 'Existing Release ID')
        require(day(request['start_date']) <= day(request['release_date']), 'Release dates are reversed')
    elif kind == 'link_issues':
        issue_key(jira, request['source']); issue_key(jira, request['target'])
        require(request['source'] != request['target'] and request['relationship'] in ('blocks', 'is blocked by'),
                'Invalid issue relationship')
    elif kind == 'assign_to_sprint':
        issue_key(jira, request['issue'])
        if 'existing_issue_key' in request:
            issue_key(jira, request['existing_issue_key'])
            require(request['existing_issue_key'] == request['issue']
                    and 'specification_sha256' in request and 'specification_item_id' in request,
                    'Assignment adoption requires the matching issue and specification identity')
        text(request['creation_operation_id'], 'Creation operation')
        require(type(request['sprint_id']) is int and request['sprint_id'] > 0, 'Invalid sprint ID')
    return fields


def require_issue_fields(value, fields, request, jira):
    """Compare requested identity fields, allowing provider display metadata."""
    actual = value['fields']
    mappings = jira['plan_writes']['field_ids']
    for name, expected in fields.items():
        found = actual.get(name)
        if name == 'description':
            require(description_text(found) == description_text(request['description']), 'Created issue description differs')
        elif name == 'labels':
            require(isinstance(found, list) and all(isinstance(v, str) for v in found)
                    and set(found) == set(expected), 'Created issue labels differ')
        elif name == mappings['team']:
            require((found.get('id') if isinstance(found, dict) else found) == expected, 'Created issue team differs')
        elif name == mappings['story_points']:
            require(type(found) in (int, float) and found == expected, 'Created issue story points differ')
        elif isinstance(expected, dict):
            require(isinstance(found, dict) and all(found.get(k) == v for k, v in expected.items()), 'Created issue fields differ')
        elif name == 'fixVersions':
            require(isinstance(found, list) and [v.get('id') for v in found] == [v['id'] for v in expected],
                    'Created issue fix version differs')
        else:
            require(found == expected, 'Created issue fields differ')


def build_plan_write_ports(jira, record_dir, scope_config, provider_identity,
                           api, observe_issue_policy, read_record, write_record, clock):
    """Bind only trusted adapter dependencies; no caller-provided transports."""
    provider_binding = fingerprint('jira-plan-provider', {
        name: jira.get(name) for name in ('cloud_id', 'site', 'provider_project_id', 'project_key')})

    def path_for(operation):
        return record_dir / ('plan-write-' + fingerprint('jira-plan-operation', operation) + '.json')

    def key(value):
        return issue_key(jira, value)

    def scope(policy, *, labels=(), epics=()):
        require(not policy['jira']['scope']['additional_jql'], 'Unqualified additional-JQL scope')
        require(inside_scope(dict(project_key=jira['project_key'], labels=labels,
                                  epic_ids=epics, component_ids=[]), policy), 'Plan write scope is not admitted')

    def admitted_issue(issue, policy, expected_type=None):
        observed = observe_issue_policy(key(issue))
        require(inside_scope(observed['snapshot'], policy), 'Plan write issue scope is not admitted')
        if expected_type:
            require(observed['issue_type'] == expected_type, 'Plan issue type differs')
        return observed

    def issue_read(issue, kind, observe=None):
        names = issue_read_fields(kind, jira['plan_writes'])
        value = api('GET', '/rest/api/3/issue/' + quote(key(issue), safe='')
                    + '?fields=' + quote(','.join(names), safe=','))
        # Filter even if the provider ignores the selector. Keep the selected
        # raw values until all original comparisons have completed.
        value = {name: value[name] for name in ('id', 'key', 'fields') if name in value}
        if isinstance(value.get('fields'), dict):
            value['fields'] = {name: value['fields'][name] for name in names if name in value['fields']}
        if observe is not None:
            observe(value)
        fields = value.get('fields', {})
        require(value.get('key') == issue and isinstance(value.get('id'), str)
                and fields.get('project', {}).get('id') == jira['provider_project_id']
                and fields['project'].get('key') == jira['project_key'], 'Plan issue readback identity differs')
        return value

    def version_read(identity, observe=None):
        value = api('GET', '/rest/api/3/version/' + quote(identity, safe=''))
        value = normalized_observation('create_release', value, jira['plan_writes'])
        if observe is not None:
            observe(value)
        require(value.get('id') == identity and str(value.get('projectId')) == jira['provider_project_id'],
                'Release readback project differs')
        return value

    def sprint_read(identity, board, observe=None):
        value = api('GET', '/rest/agile/1.0/sprint/' + str(identity))
        value = normalized_observation('ensure_next_sprint', value, jira['plan_writes'])
        if observe is not None:
            observe(value)
        require(value.get('id') == identity and value.get('originBoardId') == board,
                'Sprint readback board differs')
        return value

    def board_read(settings):
        board = settings['board_id']
        value = api('GET', '/rest/agile/1.0/board/' + str(board) + '/configuration')
        location = value.get('location', {})
        require(value.get('id') == board and str(location.get('projectId')) == jira['provider_project_id']
                and location.get('projectKey') == jira['project_key'], 'Board belongs to another project')
        return board

    def require_observed(record):
        if record['status'] != 'OBSERVED':
            kind = record.get('stop_kind', 'UNKNOWN_OUTCOME')
            if kind not in STOP_KINDS:
                kind = 'UNKNOWN_OUTCOME'
            raise PlanWriteStopped(kind, 'Plan writes stopped: ' + stop_reason(kind))

    def require_release_proof(kind, request, record):
        if kind == 'create_release':
            require(record.get('did_write') is True or (
                    'existing_release_id' in request
                    and request['existing_release_id'] == record['response'].get('id')),
                    'Release reuse requires retained creation proof or explicit existing_release_id')

    def write_digest(kind, request, policy):
        return fingerprint('jira-plan-write', dict(kind=kind, request=request,
                           settings=jira['plan_writes'], policy=policy))

    def cached_result(kind, request, record, digest):
        require(record['request_digest'] == digest, 'Plan write retry differs from retained intent')
        require_observed(record)
        require_release_proof(kind, request, record)
        return safe_retained(normalized_observation(kind, record['response'], jira['plan_writes']), jira)

    def prepare_plan_apply(steps, *, capability=None):
        from .jira_plan_apply import require_apply_capability
        require_apply_capability(capability, [step['request']['plan_id'] for step in steps])
        policy = scope_config()
        for step in steps:
            validate_write_request(step['port'], step['validation_request'], jira, policy)
        current = {step['request']['specification_item_id']: step for step in steps
                   if step['port'] in ('create_epic', 'create_plan_ticket', 'create_release', 'ensure_next_sprint')}
        sample = steps[0]['request']
        ledger = {}
        for path in record_dir.glob('plan-write-*.json'):
            record = read_record(path)
            request = record.get('request', {})
            if request.get('specification_sha256') != sample['specification_sha256']:
                continue
            if record['status'] != 'OBSERVED':
                continue  # Execution retains the durable no-reissue fence.
            retained_identity = {
                'create_epic': 'existing_issue_key', 'create_plan_ticket': 'existing_issue_key',
                'create_release': 'existing_release_id', 'ensure_next_sprint': 'existing_sprint_id',
            }.get(record['kind'])
            if retained_identity and (record.get('did_write') or request.get(retained_identity) is not None):
                ledger.setdefault(request['specification_item_id'], []).append(record)
        missing, adopted = [], {}
        for item, records in sorted(ledger.items()):
            foreign = [r for r in records if r['plan_id'] != sample['plan_id']]
            if not foreign:
                continue
            step = current.get(item)
            values = {r['response']['key' if r['kind'] in ('create_epic', 'create_plan_ticket') else 'id'] for r in records}
            if (step is None or step.get('existing') is None or len(values) != 1
                    or step['existing'] not in values or any(
                        r['kind'] != step['port'] or r.get('provider_binding') != provider_binding
                        or r['request']['project_id'] != step['request']['project_id'] for r in records)):
                label, role = json.loads(item)
                missing.append(label + ':' + role if role in ('release', 'demo') else label)
            elif step['port'] != 'ensure_next_sprint':
                adopted[step['operation_id']] = dict(result=deepcopy(foreign[0]['response']),
                    creation_operation_id=foreign[0]['request']['operation_id'])
        require(not missing, 'Specification has retained items requiring matching existing identities and provider ownership: ' + ', '.join(sorted(missing)))
        for step in current.values():
            if step['port'] in ('create_epic', 'create_plan_ticket'):
                require(step.get('existing') == step['validation_request'].get('existing_issue_key'),
                        'Adoption requires an explicitly listed existing issue key')
            if step.get('existing') is not None and step['port'] in ('create_epic', 'create_plan_ticket'):
                request = step['validation_request']
                fields = validate_write_request(step['port'], request, jira, policy)
                admitted_issue(step['existing'], policy, 'EPIC' if step['port'] == 'create_epic' else 'LEAF')
                value = issue_read(step['existing'], step['port'])
                require_issue_fields(value, fields, request, jira)
                if step['operation_id'] in adopted:
                    require(value['id'] == adopted[step['operation_id']]['result']['id'], 'Adopted issue identity changed')
        return adopted

    def check_plan_releases(steps, adopted, *, capability=None):
        from .jira_plan_apply import require_apply_capability
        require_apply_capability(capability, [step['request']['plan_id'] for step in steps])
        # Read all Release conflicts before Sprint resolution can create anything.
        policy = scope_config()
        scope(policy)
        for step in steps:
            path = path_for(step['operation_id'])
            if step['port'] == 'create_release' and path.exists():
                cached_result(step['port'], step['request'], read_record(path),
                              write_digest(step['port'], step['request'], policy))
        for step in steps:
            if step['port'] != 'create_release' or step['operation_id'] in adopted or path_for(step['operation_id']).exists():
                continue
            request = step['request']
            versions = api('GET', '/rest/api/3/project/' + quote(jira['provider_project_id'], safe='') + '/versions')
            require(isinstance(versions, list) and len(versions) <= 10000, 'Release inventory unavailable')
            matches = [v for v in versions if v.get('name') == request['name']]
            require(len(matches) <= 1, 'Release name is ambiguous')
            if matches:
                require(request.get('existing_release_id') == matches[0].get('id'),
                        'Release name exists; explicit existing_release_id required')
                require(not matches[0].get('released') and not matches[0].get('archived'), 'Release is released or archived')
                require(matches[0].get('startDate') == request['start_date']
                        and matches[0].get('releaseDate') == request['release_date'], 'Release name exists with different dates')
                value = version_read(request['existing_release_id'])
                if not all(value.get(k) == matches[0].get(k) for k in ('id', 'name', 'startDate', 'releaseDate', 'released', 'archived')):
                    raise PlanWriteStopped('OBSERVED_MISMATCH', 'Release changed during preflight')
            else:
                require('existing_release_id' not in request, 'Existing Release ID not found')

    def execute(kind, request, before_write=None, capability=None):
        from .jira_plan_apply import require_apply_capability
        before_write = require_apply_capability(capability, [request.get('plan_id')])
        policy = scope_config()
        fields = validate_write_request(kind, request, jira, policy)
        settings = jira['plan_writes']
        mappings = settings['field_ids']
        path = path_for(request['operation_id'])
        if kind == 'create_plan_ticket':
            require(not (record_dir / ('ticket-create-' + record_digest(request['operation_id']) + '.json')).exists(),
                    'Plan write retry differs from retained intent for legacy ticket creation')
        digest = write_digest(kind, request, policy)
        item_path, item_digest = None, None
        if 'plan_item_id' in request:
            item_path = record_dir / ('plan-write-item-' + fingerprint('jira-plan-item',
                dict(plan_id=request['plan_id'], item_id=request['plan_item_id'])) + '.json')
            intent = {k: v for k, v in request.items() if k != 'operation_id'}
            if kind == 'link_issues' and intent['relationship'] == 'is blocked by':
                intent.update(source=request['target'], target=request['source'], relationship='blocks')
            item_digest = fingerprint('jira-plan-item-intent', dict(kind=kind, request=intent,
                                                                   settings=settings, policy=policy))
        if path.exists():
            old = read_record(path)
            return WriteResult(cached_result(kind, request, old, digest), replayed=True)
        for other in record_dir.glob('plan-write-*.json'):
            prior = read_record(other)
            require_observed(prior)
        reuse = None
        if item_path is not None and item_path.exists():
            prior = read_record(item_path)
            require(prior['item_digest'] == item_digest, 'Plan item differs from retained intent')
            require_release_proof(kind, request, prior)
            reuse = prior['response']
        # Project resources have no issue selectors: only whole-project scope
        # admits them. Candidate-supplied labels cannot admit a board/version.
        if kind in ('create_release', 'ensure_next_sprint'):
            scope(policy)
        elif kind == 'create_epic':
            scope(policy, labels=request['labels'])
        retained = dict(kind=kind, plan_id=request['plan_id'], request_digest=digest, did_write=False,
                        provider_binding=provider_binding,
                        request=deepcopy(request), status='INTENT')
        if item_path is not None:
            retained.update(plan_item_id=request['plan_item_id'], item_digest=item_digest)
        record_paths = (path,) if item_path is None or reuse is not None else (item_path, path)
        created_paths = []
        fenced = False
        sent = False
        observations = []

        def read_issue(issue, role=None):
            return issue_read(issue, role or kind, observations.append)

        def read_version(identity):
            return version_read(identity, observations.append)

        def read_sprint(identity, board):
            return sprint_read(identity, board, observations.append)

        def retain():
            nonlocal fenced
            try:
                for destination in record_paths:
                    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    fenced = True
                    created_paths.append(destination)
                    with os.fdopen(fd, 'wb') as stream:
                        stream.write(canonical(safe_retained(retained, jira)) + b'\n')
                        stream.flush()
                        os.fsync(stream.fileno())
            except FileExistsError:
                raise ValidationError('Plan write intent already exists; reconcile without another POST') from None

        def post(url, body):
            nonlocal sent
            before_write()
            retain()
            observations.clear()
            before_write()
            sent = True
            retained['did_write'] = True
            response = api('POST', url, body)
            # POST bodies are not read-back evidence. Retain identity only,
            # including in the transient crash-fencing record.
            retained.update(status='CREATED', response={name: response[name] for name in ('id', 'key') if name in response})
            for destination in created_paths:
                write_record(destination, safe_retained(retained, jira))
            return response

        def observed_reuse(value):
            retain()
            return value

        if reuse is None:
            require_jira_write_identity(policy, provider_identity())
        try:
            if reuse is not None:
                result = observed_reuse(reuse)
            elif fields is not None:
                if kind == 'create_plan_ticket':
                    parent = read_issue(request['parent_epic'], 'parent')
                    require(parent['fields'].get('issuetype', {}).get('name', '').casefold() == 'epic'
                            or parent['fields'].get('issuetype', {}).get('hierarchyLevel') == 1,
                            'Planned parent must be an Epic')
                    scope(policy, labels=request['labels'], epics=[parent['key']])
                    if 'fix_version' in request:
                        read_version(request['fix_version'])
                if 'existing_issue_key' in request:
                    admitted_issue(request['existing_issue_key'], policy, 'EPIC' if kind == 'create_epic' else 'LEAF')
                    value = read_issue(request['existing_issue_key'])
                    response = observed_reuse(value)
                else:
                    response = post('/rest/api/3/issue', {'fields': fields})
                    require(isinstance(response, dict) and isinstance(response.get('id'), str), 'Missing created issue identity')
                    value = read_issue(response.get('key'))
                require(value['id'] == response['id'], 'Created issue identity differs')
                require_issue_fields(value, fields, request, jira)
                admitted_issue(value['key'], policy, 'EPIC' if kind == 'create_epic' else 'LEAF')
                result = value
            elif kind == 'create_release':
                versions = api('GET', '/rest/api/3/project/' + quote(jira['provider_project_id'], safe='') + '/versions')
                require(isinstance(versions, list) and len(versions) <= 10000, 'Release inventory unavailable')
                matches = [v for v in versions if v.get('name') == request['name']]
                require(len(matches) <= 1, 'Release name is ambiguous')
                expected = dict(name=request['name'], startDate=request['start_date'], releaseDate=request['release_date'])
                if matches:
                    require(not matches[0].get('released') and not matches[0].get('archived'),
                            'Release is released or archived; cannot reuse as a new milestone')
                    require(all(matches[0].get(k) == v for k, v in expected.items()), 'Release name exists with different dates')
                    require(request.get('existing_release_id') == matches[0].get('id'),
                            'Release name exists; explicit existing_release_id required')
                    retain()
                    result = read_version(text(matches[0].get('id'), 'Version ID'))
                    require(not result.get('released') and not result.get('archived'),
                            'Release is released or archived; cannot reuse as a new milestone')
                    require(all(result.get(k) == v for k, v in expected.items()), 'Release reuse readback differs')
                else:
                    require('existing_release_id' not in request, 'Existing Release ID not found')
                    response = post('/rest/api/3/version', dict(expected, project=jira['provider_project_id']))
                    result = read_version(text(response.get('id'), 'Version ID'))
                    require(not result.get('released') and not result.get('archived'),
                            'Release is released or archived; cannot use as a new milestone')
                    require(all(result.get(k) == v for k, v in expected.items()), 'Release readback differs')
            elif kind == 'link_issues':
                source, target = request['source'], request['target']
                if request['relationship'] == 'is blocked by':
                    source, target = target, source
                admitted_issue(source, policy); admitted_issue(target, policy)

                def read_link():
                    value = read_issue(source)
                    links = value['fields'].get('issuelinks')
                    require(isinstance(links, list), 'Issue links unavailable')
                    matches = [v for v in links if v.get('type', {}).get('outward') == 'blocks'
                               and v.get('type', {}).get('inward') == 'is blocked by'
                               and v.get('outwardIssue', {}).get('key') == target]
                    require(len(matches) <= 1, 'Duplicate issue links observed')
                    return matches[0] if matches else None

                result = read_link()
                if result is None:
                    admitted_issue(source, policy); admitted_issue(target, policy)
                    # On the blocking issue, GET exposes the blocked endpoint
                    # as outwardIssue, matching the directed POST endpoints.
                    post('/rest/api/3/issueLink', dict(type={'name': 'Blocks'},
                        inwardIssue={'key': source}, outwardIssue={'key': target}))
                    result = read_link()
                    require(result is not None, 'Issue link readback differs')
                    admitted_issue(source, policy); admitted_issue(target, policy)
                else:
                    observed_reuse(result)
            elif kind == 'ensure_next_sprint':
                board = board_read(settings)
                sprints, offset = [], 0
                for _ in range(20):
                    page = api('GET', '/rest/agile/1.0/board/' + str(board)
                               + '/sprint?state=active,future&maxResults=50&startAt=' + str(offset))
                    values = page.get('values')
                    require(isinstance(values, list) and page.get('startAt') == offset
                            and type(page.get('isLast')) is bool, 'Sprint inventory incomplete')
                    for value in values:
                        require(type(value.get('id')) is int and value['id'] > 0
                                and value.get('originBoardId') == board and value.get('state') in ('future', 'active')
                                and value['id'] not in {s['id'] for s in sprints}, 'Sprint inventory identity differs')
                        sprints.append(value)
                    if page['isLast']:
                        break
                    require(values, 'Sprint inventory made no progress')
                    offset += len(values)
                else:
                    raise ValidationError('Sprint inventory exceeded its page bound')
                future = [v for v in sprints if v['state'] == 'future']
                if future:
                    selected = min(future, key=lambda v: (v.get('startDate', '9999'), v['id']))
                    require_sprint_dates(selected, request, settings)
                    retain()
                    result = read_sprint(selected['id'], board)
                    require(sprint_matches(result, selected, ('name', 'state', 'startDate', 'endDate'), settings),
                            'Future sprint readback differs')
                else:
                    active = [v for v in sprints if v['state'] == 'active']
                    require(len(active) == 1, 'Exactly one active sprint is required to derive next dates')
                    start = sprint_day(active[0]['endDate'], settings) + timedelta(days=1)
                    end = start + timedelta(days=settings['sprint_length_days'])
                    expected = dict(name=settings['sprint_name_pattern'].replace('{start_date}', start.isoformat()),
                                    startDate=datetime.combine(start, datetime.min.time(), site_zone(settings)).isoformat(),
                                    endDate=datetime.combine(end, datetime.min.time(), site_zone(settings)).isoformat(), originBoardId=board)
                    if site_zone(settings) == ZoneInfo('UTC'):
                        expected.update(startDate=start.isoformat() + 'T00:00:00Z', endDate=end.isoformat() + 'T00:00:00Z')
                    require_sprint_dates(dict(expected, id=None), request, settings)
                    response = post('/rest/agile/1.0/sprint', expected)
                    require(type(response.get('id')) is int and response['id'] > 0, 'Sprint creation identity unavailable')
                    result = read_sprint(response['id'], board)
                    require(result.get('state') == 'future' and sprint_matches(result, expected, expected, settings),
                            'Sprint readback differs')
            else:
                creation_path = path_for(request['creation_operation_id'])
                require(creation_path.exists(), 'Assignment requires an observed creation by this plan')
                creation = read_record(creation_path)
                origin = creation['request']
                adopted = (request.get('existing_issue_key') == request['issue']
                           and creation.get('did_write') is True
                           and request.get('specification_sha256') is not None
                           and origin.get('specification_sha256') == request['specification_sha256']
                           and origin.get('specification_item_id') == request.get('specification_item_id'))
                require(creation['status'] == 'OBSERVED' and creation['kind'] == 'create_plan_ticket'
                        and (creation['plan_id'] == request['plan_id'] or adopted)
                        and creation.get('provider_binding') == provider_binding
                        and creation['response']['key'] == request['issue']
                        and origin['project_id'] == request['project_id'],
                        'Assignment requires an observed leaf creation by this plan')
                board = board_read(settings)
                sprint = read_sprint(request['sprint_id'], board)
                require(sprint.get('state') == 'future', 'Assignment target sprint must be future')
                admitted_issue(request['issue'], policy, 'LEAF')
                value = read_issue(request['issue'])
                require(value['id'] == creation['response']['id'], 'Created issue identity changed before assignment')

                def memberships(value):
                    require(mappings['sprint'] in value['fields'], 'Sprint membership field unavailable')
                    members = value['fields'][mappings['sprint']]
                    if members is None:
                        members = []
                    require(isinstance(members, list) and all(isinstance(v, dict) and type(v.get('id')) is int
                            and v.get('state') in ('future', 'active', 'closed') for v in members),
                            'Sprint membership unavailable')
                    require(not any(v['state'] in ('active', 'closed') for v in members),
                            'Issue is in an active or closed sprint')
                    return members

                current = memberships(value)
                if any(v['id'] == sprint['id'] for v in current):
                    result = observed_reuse(value)
                else:
                    # Observe again immediately before mutation; no existing
                    # sprint is started, closed or modified by this port.
                    require(read_sprint(sprint['id'], board).get('state') == 'future', 'Target sprint changed')
                    admitted_issue(request['issue'], policy, 'LEAF')
                    fresh = read_issue(request['issue'])
                    require(fresh['id'] == creation['response']['id'], 'Created issue identity changed before assignment')
                    memberships(fresh)
                    post('/rest/agile/1.0/sprint/' + str(sprint['id']) + '/issue', {'issues': [request['issue']]})
                    result = read_issue(request['issue'])
                    require(result['id'] == creation['response']['id']
                            and any(v['id'] == sprint['id'] for v in memberships(result)), 'Sprint assignment readback differs')
                    admitted_issue(request['issue'], policy, 'LEAF')
            if kind == 'ensure_next_sprint':
                require_sprint_dates(result, request, settings)
            result = safe_retained(normalized_observation(kind, result, settings), jira)
            retained.update(status='OBSERVED', response=result, observed_at=clock())
            for destination in created_paths:
                write_record(destination, safe_retained(retained, jira))
            return WriteResult(result, wrote=sent, replayed=reuse is not None)
        except Exception as exc:
            if fenced:
                # Retain the observed time, but never a person identifier or
                # any derived identifier. Never infer time from our own POST.
                last = observations[-1] if observations else {}
                data = last.get('fields', {})
                stop_kind = 'OBSERVED_MISMATCH' if observations else 'UNKNOWN_OUTCOME'
                if isinstance(exc, PlanWriteStopped) and (not sent or exc.stop_kind != 'VALIDATION_REFUSED'):
                    stop_kind = exc.stop_kind
                reason = stop_reason(stop_kind)
                updated = data.get('updated')
                try:
                    jira_timestamp(updated)
                except (ValidationError, TypeError, ValueError):
                    updated = None
                evidence = dict(status='STOPPED', stop_kind=stop_kind, actor='unknown',
                                observed_at=clock(), jira_updated_at=updated,
                                read_back=hashed_observation(last) if last else None,
                                reason=reason, reason_sha256=value_sha256(reason))
                from .jira_plan import validate_schema
                validate_schema(evidence, 'jira-plan-stop-evidence', 'BOUNDARY')
                retained.update(evidence)
                retained.pop('response', None)
                for destination in created_paths:
                    write_record(destination, safe_retained(retained, jira))
                raise PlanWriteStopped(stop_kind, 'Plan write stopped: ' + reason) from None
            raise

    return dict({kind: (lambda request, before_write=None, capability=None, kind=kind: execute(kind, request, before_write, capability)) for kind in kinds},
                prepare_plan_apply=prepare_plan_apply, check_plan_releases=check_plan_releases)
