"""Reference controller ports for an already approved plan.

This transport boundary confers no planning/owner authority. The controller
must admit the approved plan before calling it. Intent files fence POSTs even
across restarts; uncertain outcomes require independent reconciliation.
"""
from copy import deepcopy
from datetime import date, timedelta
from html import unescape
import os
import re
from urllib.parse import quote

from agentic import ValidationError
from agentic.canonical import canonical, fingerprint, jira_timestamp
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


def sprint_matches(observed, expected, names):
    for name in names:
        actual, wanted = observed.get(name), expected.get(name)
        if name in ('startDate', 'endDate') and actual is not None and wanted is not None:
            if jira_timestamp(actual) != jira_timestamp(wanted):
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


def build_plan_write_ports(jira, record_dir, scope_config, provider_identity,
                           api, observe_issue_policy, read_record, write_record, clock):
    """Bind only trusted adapter dependencies; no caller-provided transports."""
    kinds = ('create_epic', 'create_plan_ticket', 'create_release', 'link_issues',
             'ensure_next_sprint', 'assign_to_sprint')
    envelope = {'operation_id', 'plan_id', 'project_id'}
    shapes = {
        'create_epic': {'plan_item_id', 'summary', 'description', 'team', 'start_date', 'due_date', 'story_points', 'labels'},
        'create_plan_ticket': {'summary', 'description', 'team', 'start_date', 'due_date', 'story_points',
                               'plan_item_id', 'labels', 'issue_type', 'priority', 'parent_epic', 'fix_version'},
        'create_release': {'plan_item_id', 'name', 'start_date', 'release_date'},
        'link_issues': {'plan_item_id', 'source', 'target', 'relationship'},
        'ensure_next_sprint': set(),
        'assign_to_sprint': {'issue', 'creation_operation_id', 'sprint_id'},
    }

    def path_for(operation):
        return record_dir / ('plan-write-' + fingerprint('jira-plan-operation', operation) + '.json')

    def key(value):
        require(isinstance(value, str) and re.fullmatch(re.escape(jira['project_key']) + r'-[1-9][0-9]*', value),
                'Issue must belong to the accepted project')
        return value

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

    def issue_read(issue):
        value = api('GET', '/rest/api/3/issue/' + quote(key(issue), safe='') + '?fields=*all')
        fields = value.get('fields', {})
        require(value.get('key') == issue and isinstance(value.get('id'), str)
                and fields.get('project', {}).get('id') == jira['provider_project_id']
                and fields['project'].get('key') == jira['project_key'], 'Plan issue readback identity differs')
        return value

    def version_read(identity):
        value = api('GET', '/rest/api/3/version/' + quote(identity, safe=''))
        require(value.get('id') == identity and str(value.get('projectId')) == jira['provider_project_id'],
                'Release readback project differs')
        return value

    def sprint_read(identity, board):
        value = api('GET', '/rest/agile/1.0/sprint/' + str(identity))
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

    def execute(kind, request):
        require(isinstance(request, dict) and set(request) == envelope | shapes[kind], 'Invalid plan write request')
        for name in envelope:
            text(request[name], name)
        if 'plan_item_id' in request:
            text(request['plan_item_id'], 'Plan item ID')
        policy = scope_config()
        require(jira['enabled'] is True and policy['jira']['enabled'] is True, 'JIRA_DISABLED')
        require(request['project_id'] == jira['provider_project_id'] == policy['jira']['provider_project_id']
                and jira['project_key'] == policy['jira']['project_key'], 'Plan write requires accepted project')
        settings = jira.get('plan_writes', {})
        mappings = settings.get('field_ids', {})
        require(isinstance(mappings, dict) and set(mappings) == {'team', 'start_date', 'story_points', 'sprint'}
                and all(isinstance(v, str) and re.fullmatch(r'customfield_[1-9][0-9]*', v) for v in mappings.values())
                and len(set(mappings.values())) == 4, 'Missing or invalid configured Jira field mapping')
        if kind in ('ensure_next_sprint', 'assign_to_sprint'):
            require(type(settings.get('board_id')) is int and settings['board_id'] > 0, 'Missing configured board ID')
        if kind == 'ensure_next_sprint':
            pattern = settings.get('sprint_name_pattern')
            require(isinstance(pattern, str) and '{start_date}' in pattern
                    and '{' not in pattern.replace('{start_date}', '') and '}' not in pattern.replace('{start_date}', ''),
                    'Missing configured sprint name pattern')
            text(pattern, 'Sprint name pattern')
            require(type(settings.get('sprint_length_days')) is int and 1 <= settings['sprint_length_days'] <= 365,
                    'Missing configured sprint length')
        fields = None
        if kind in ('create_epic', 'create_plan_ticket'):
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
                text(request['fix_version'], 'Plan fix version')
                key(request['parent_epic'])
                fields.update(parent={'key': request['parent_epic']}, priority={'name': request['priority']},
                              fixVersions=[{'id': request['fix_version']}])
        elif kind == 'create_release':
            text(request['name'], 'Release name')
            require(day(request['start_date']) <= day(request['release_date']), 'Release dates are reversed')
        elif kind == 'link_issues':
            key(request['source']); key(request['target'])
            require(request['source'] != request['target'] and request['relationship'] in ('blocks', 'is blocked by'),
                    'Invalid issue relationship')
        elif kind == 'assign_to_sprint':
            key(request['issue'])
            text(request['creation_operation_id'], 'Creation operation')
            require(type(request['sprint_id']) is int and request['sprint_id'] > 0, 'Invalid sprint ID')
        path = path_for(request['operation_id'])
        if kind == 'create_plan_ticket':
            require(not (record_dir / ('ticket-create-' + record_digest(request['operation_id']) + '.json')).exists(),
                    'Plan write retry differs from retained intent for legacy ticket creation')
        digest = fingerprint('jira-plan-write', dict(kind=kind, request=request, settings=settings, policy=policy))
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
            require(old['request_digest'] == digest, 'Plan write retry differs from retained intent')
            require(old['status'] == 'OBSERVED', 'Plan write outcome unknown; reconcile without another POST')
            return deepcopy(old['response'])
        for other in record_dir.glob('plan-write-*.json'):
            prior = read_record(other)
            require(prior['status'] == 'OBSERVED',
                    'Plan writes stopped after unknown outcome; reconcile without another POST')
        reuse = None
        if item_path is not None and item_path.exists():
            prior = read_record(item_path)
            require(prior['item_digest'] == item_digest, 'Plan item differs from retained intent')
            reuse = prior['response']
        # Project resources have no issue selectors: only whole-project scope
        # admits them. Candidate-supplied labels cannot admit a board/version.
        if kind in ('create_release', 'ensure_next_sprint'):
            scope(policy)
        elif kind == 'create_epic':
            scope(policy, labels=request['labels'])
        retained = dict(kind=kind, plan_id=request['plan_id'], request_digest=digest,
                        request=deepcopy(request), status='INTENT')
        if item_path is not None:
            retained.update(plan_item_id=request['plan_item_id'], item_digest=item_digest)
        record_paths = (path,) if item_path is None or reuse is not None else (item_path, path)
        created_paths = []
        fenced = False
        observations = []

        def read_issue(issue):
            value = issue_read(issue)
            # Jira number fields may return 5.0 for an integer estimate. The
            # controller's canonical records support integer JSON numbers only.
            points = value['fields'].get(mappings['story_points'])
            if type(points) is float:
                value['fields'][mappings['story_points']] = int(points) if points.is_integer() else str(points)
            observations.append(value)
            return value

        def read_version(identity):
            value = version_read(identity)
            observations.append(value)
            return value

        def read_sprint(identity, board):
            value = sprint_read(identity, board)
            observations.append(value)
            return value

        def retain():
            nonlocal fenced
            try:
                for destination in record_paths:
                    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    fenced = True
                    created_paths.append(destination)
                    with os.fdopen(fd, 'wb') as stream:
                        stream.write(canonical(retained) + b'\n')
                        stream.flush()
                        os.fsync(stream.fileno())
            except FileExistsError:
                raise ValidationError('Plan write intent already exists; reconcile without another POST') from None

        def post(url, body):
            retain()
            response = api('POST', url, body)
            retained.update(status='CREATED', response=response)
            for destination in created_paths:
                write_record(destination, retained)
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
                    parent = read_issue(request['parent_epic'])
                    require(parent['fields'].get('issuetype', {}).get('name', '').casefold() == 'epic'
                            or parent['fields'].get('issuetype', {}).get('hierarchyLevel') == 1,
                            'Planned parent must be an Epic')
                    scope(policy, labels=request['labels'], epics=[parent['key']])
                    read_version(request['fix_version'])
                response = post('/rest/api/3/issue', {'fields': fields})
                require(isinstance(response, dict) and isinstance(response.get('id'), str), 'Missing created issue identity')
                value = read_issue(response.get('key'))
                require(value['id'] == response['id'], 'Created issue identity differs')
                actual = value['fields']
                # Jira enriches references with names/IDs; compare the requested
                # identity fields, not provider-owned display metadata.
                for name, expected in fields.items():
                    found = actual.get(name)
                    if name == 'description':
                        require(description_text(found) == description_text(request['description']),
                                'Created issue description differs')
                    elif name == 'labels':
                        require(isinstance(found, list) and all(isinstance(v, str) for v in found)
                                and set(found) == set(expected), 'Created issue labels differ')
                    elif name == mappings['team']:
                        require((found.get('id') if isinstance(found, dict) else found) == expected,
                                'Created issue team differs')
                    elif name == mappings['story_points']:
                        require(type(found) is int and found == expected, 'Created issue story points differ')
                    elif isinstance(expected, dict):
                        require(isinstance(found, dict) and all(found.get(k) == v for k, v in expected.items()),
                                'Created issue fields differ')
                    elif name == 'fixVersions':
                        require(isinstance(found, list) and [v.get('id') for v in found] == [v['id'] for v in expected],
                                'Created issue fix version differs')
                    else:
                        require(found == expected, 'Created issue fields differ')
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
                    retain()
                    result = read_version(text(matches[0].get('id'), 'Version ID'))
                    require(not result.get('released') and not result.get('archived'),
                            'Release is released or archived; cannot reuse as a new milestone')
                    require(all(result.get(k) == v for k, v in expected.items()), 'Release reuse readback differs')
                else:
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
                    retain()
                    result = read_sprint(selected['id'], board)
                    require(sprint_matches(result, selected, ('name', 'state', 'startDate', 'endDate')),
                            'Future sprint readback differs')
                else:
                    active = [v for v in sprints if v['state'] == 'active']
                    require(len(active) == 1, 'Exactly one active sprint is required to derive next dates')
                    start = jira_timestamp(active[0]['endDate']).date() + timedelta(days=1)
                    end = start + timedelta(days=settings['sprint_length_days'])
                    expected = dict(name=settings['sprint_name_pattern'].replace('{start_date}', start.isoformat()),
                                    startDate=start.isoformat() + 'T00:00:00Z',
                                    endDate=end.isoformat() + 'T00:00:00Z', originBoardId=board)
                    response = post('/rest/agile/1.0/sprint', expected)
                    require(type(response.get('id')) is int and response['id'] > 0, 'Sprint creation identity unavailable')
                    result = read_sprint(response['id'], board)
                    require(result.get('state') == 'future' and sprint_matches(result, expected, expected),
                            'Sprint readback differs')
            else:
                creation_path = path_for(request['creation_operation_id'])
                require(creation_path.exists(), 'Assignment requires an observed creation by this plan')
                creation = read_record(creation_path)
                require(creation['status'] == 'OBSERVED' and creation['kind'] == 'create_plan_ticket'
                        and creation['plan_id'] == request['plan_id'] and creation['response']['key'] == request['issue']
                        and creation['request']['project_id'] == request['project_id'],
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
            retained.update(status='OBSERVED', response=result, observed_at=clock())
            for destination in created_paths:
                write_record(destination, retained)
            return deepcopy(result)
        except Exception:
            if fenced:
                # Actor/time remain explicitly unknown unless independently
                # observed. Never infer them from the controller's own POST.
                last = observations[-1] if observations else {}
                data = last.get('fields', {})
                retained.update(status='STOPPED', actor=data.get('updatedBy', {}).get('accountId'),
                                observed_at=clock(), jira_updated_at=data.get('updated'), read_back=last or None,
                                reason='suspected external automation conflict; outcome unknown or readback mismatch')
                for destination in created_paths:
                    write_record(destination, retained)
                raise ValidationError('Plan write stopped: suspected external automation conflict; outcome unknown or readback mismatch; never reissue') from None
            raise

    return {kind: (lambda request, kind=kind: execute(kind, request)) for kind in kinds}
