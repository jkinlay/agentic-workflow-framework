"""Offline approved-plan write boundary regressions; no live provider."""
from copy import deepcopy
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic import ValidationError
from agentic.canonical import sha256
from test_reference_controller_adapter import _base_config, FakeClock, FakeHttp, FakeRunner

PORTS = ('create_epic', 'create_plan_ticket', 'create_release', 'link_issues',
         'ensure_next_sprint', 'assign_to_sprint')
FIELDS = dict(team='customfield_1', start_date='customfield_2',
              story_points='customfield_3', sprint='customfield_4')


class PlanHttp(FakeHttp):
    def __init__(self):
        super().__init__()
        self.posts = []
        self.issues = {}
        self.versions = []
        self.sprints = {7: dict(id=7, name='Current', state='active', originBoardId=5,
                               startDate='2026-11-16T00:00:00Z', endDate='2026-11-29T18:00:00Z')}
        self.links = []
        self.timeout = False
        self.readback_mismatch = False
        self.normalize_sprint_dates = False

    def issue(self, key, kind='Task'):
        return dict(id=key.split('-')[1], key=key, fields=dict(project=dict(id='project-1', key='EX'),
            issuetype=dict(name=kind), summary='Synthetic', labels=['admitted'], components=[],
            customfield_4=[], issuelinks=[], updated='2026-11-30T00:00:00Z'))

    def respond(self, method, url, *, body):
        from urllib.parse import urlsplit
        path = urlsplit(url).path
        if '/ex/jira/cloud-1' in path:
            path = path.split('/ex/jira/cloud-1')[1]
        data = None if body is None else json.loads(body)
        if method == 'POST':
            self.posts.append((path, data))
            if self.timeout:
                raise TimeoutError('synthetic uncertain outcome')
            if path == '/rest/api/3/issue':
                key = 'EX-' + str(100 + len(self.issues))
                value = self.issue(key)
                value['fields'].update(deepcopy(data['fields']))
                value['fields']['project']['key'] = 'EX'
                self.issues[key] = value
                return 201, json.dumps(dict(id=value['id'], key=key))
            if path == '/rest/api/3/version':
                value = dict(data, id='9', projectId='project-1')
                self.versions.append(value)
                return 201, json.dumps(value)
            if path == '/rest/api/3/issueLink':
                self.links.append(data)
                return 201, '{}'
            if path == '/rest/agile/1.0/sprint':
                value = dict(data, id=8, state='future')
                self.sprints[8] = value
                return 201, json.dumps(value)
            if path == '/rest/agile/1.0/sprint/8/issue':
                for key in data['issues']:
                    self.issues[key]['fields']['customfield_4'] = [deepcopy(self.sprints[8])]
                return 204, ''
            raise AssertionError(path)
        if path.startswith('/rest/api/3/issue/'):
            key = path.rsplit('/', 1)[1]
            value = deepcopy(self.issues.setdefault(key, self.issue(key, 'Epic' if key == 'EX-10' else 'Task')))
            value['fields']['issuelinks'] = [dict(id=str(i), type=dict(name='Blocks', outward='blocks', inward='is blocked by'),
                outwardIssue=dict(key=link['outwardIssue']['key'])) for i, link in enumerate(self.links)
                if link['inwardIssue']['key'] == key]
            if self.readback_mismatch and self.posts:
                value['fields']['summary'] = 'external change'
                value['fields']['customfield_4'] = []
                value['fields']['issuelinks'] = []
            return 200, json.dumps(value)
        if path.endswith('/project/project-1/versions'):
            return 200, json.dumps(self.versions)
        if path == '/rest/api/3/version/9':
            value = deepcopy(self.versions[-1]) if self.versions else dict(id='9', projectId='project-1')
            if self.readback_mismatch:
                value['releaseDate'] = '2027-01-01'
            return 200, json.dumps(value)
        if path == '/rest/agile/1.0/board/5/configuration':
            return 200, json.dumps(dict(id=5, location=dict(projectId='project-1', projectKey='EX')))
        if path == '/rest/agile/1.0/board/5/sprint':
            return 200, json.dumps(dict(values=list(self.sprints.values()), isLast=True, startAt=0))
        if path.startswith('/rest/agile/1.0/sprint/'):
            value = deepcopy(self.sprints[int(path.rsplit('/', 1)[1])])
            if self.normalize_sprint_dates:
                for name in ('startDate', 'endDate'):
                    value[name] = value[name].replace('Z', '.000+0000')
            if self.readback_mismatch and self.posts:
                value['name'] = 'external change'
            return 200, json.dumps(value)
        return super().respond(method, url, body=body)


class PlanWriteTests(unittest.TestCase):
    def host(self, *, scope=True, disabled=False, missing=None, raw=False):
        root = Path(tempfile.gettempdir()) / ('awf319-' + uuid.uuid4().hex)
        root.mkdir()
        config = _base_config(root)
        path = Path(config['observations']['accepted_project_config']['path'])
        policy = json.loads(path.read_text())
        policy['jira']['scope'].update(allow_entire_project=scope, labels_any=['admitted'])
        policy['jira']['enabled'] = not disabled
        path.write_text(json.dumps(policy))
        config['observations']['accepted_project_config']['sha256'] = sha256(path.read_bytes())
        config['jira']['enabled'] = not disabled
        config['jira']['plan_writes'] = dict(field_ids=deepcopy(FIELDS), board_id=5,
            sprint_name_pattern='Sprint {start_date}', sprint_length_days=14)
        if missing:
            config['jira']['plan_writes']['field_ids'].pop(missing)
        http = PlanHttp()
        build = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))['build_adapters']
        adapters = build(dict(config, _http_transport=http, _runner=FakeRunner(), _clock=FakeClock()))
        if raw:
            return adapters, http, config, build
        original_build = build
        def unit_ports(values):
            for name in PORTS:
                original = values[name]
                def call(request, before_write=None, capability=None, original=original):
                    with patch('agentic.jira_plan_apply.require_apply_capability', return_value=before_write or (lambda: None)):
                        return original(request, before_write=before_write, capability=capability)
                values[name] = call
            return values
        def build(settings):
            return unit_ports(original_build(settings))
        return unit_ports(adapters), http, config, build

    def request(self, port):
        common = dict(operation_id=port, plan_id='approved-plan-digest', project_id='project-1')
        if port in ('create_epic', 'create_plan_ticket', 'create_release', 'link_issues'):
            common['plan_item_id'] = port + '-item'
        if port in ('create_epic', 'create_plan_ticket'):
            common.update(summary='Synthetic', description='Demo checks', team='Generic team',
                start_date='2026-11-30', due_date='2026-12-13', story_points=5, labels=['admitted'])
            if port == 'create_plan_ticket':
                common.update(issue_type='Story', priority='High', parent_epic='EX-10', fix_version='9')
        elif port == 'create_release':
            common.update(name='Demo release', start_date='2026-11-30', release_date='2026-12-13')
        elif port == 'link_issues':
            common.update(source='EX-1', target='EX-2', relationship='blocks')
        elif port == 'assign_to_sprint':
            common.update(issue='EX-100', creation_operation_id='create_plan_ticket', sprint_id=8)
        return common

    def prepare(self, port, adapters, http):
        if port == 'assign_to_sprint':
            adapters['create_plan_ticket'](self.request('create_plan_ticket'))
            # Parent read creates EX-10 in the transport; use the actual observed key.
            self.assignment_key = next(key for key in http.issues if key != 'EX-10')
            http.sprints[8] = dict(id=8, name='Next', state='future', originBoardId=5,
                startDate='2026-11-30T00:00:00Z', endDate='2026-12-14T00:00:00Z')
        else:
            self.assignment_key = None

    def payload(self, port):
        value = self.request(port)
        if port == 'assign_to_sprint':
            value['issue'] = self.assignment_key
        return value

    def setUp(self):
        self.env = patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_success_readback_and_identical_retry_after_adapter_restart(self):
        for port in PORTS:
            with self.subTest(port=port):
                adapters, http, config, build = self.host()
                self.prepare(port, adapters, http)
                before = len(http.posts)
                request = self.payload(port)
                result = adapters[port](request)
                self.assertEqual(before + 1, len(http.posts))
                restarted = build(dict(config, _http_transport=http, _runner=FakeRunner(), _clock=FakeClock()))
                self.assertEqual(result, restarted[port](request))
                self.assertEqual(before + 1, len(http.posts))
                self.assertTrue(any(call[0] == 'GET' for call in http.calls))

    def test_different_intent_refuses(self):
        for port in PORTS:
            with self.subTest(port=port):
                adapters, http, _, _ = self.host()
                self.prepare(port, adapters, http)
                request = self.payload(port)
                adapters[port](request)
                before = len(http.posts)
                with self.assertRaisesRegex(ValidationError, 'retained intent'):
                    adapters[port](dict(request, plan_id='another-plan'))
                self.assertEqual(before, len(http.posts))

    def test_unknown_outcome_never_reissues_even_under_new_operation(self):
        for port in PORTS:
            with self.subTest(port=port):
                adapters, http, _, _ = self.host()
                self.prepare(port, adapters, http)
                request = self.payload(port)
                http.timeout = True
                with self.assertRaisesRegex(ValidationError, 'suspected external automation'):
                    adapters[port](request)
                before = len(http.posts)
                for retry in (request, dict(request, operation_id='new-operation'),
                              dict(request, operation_id='replacement-operation', plan_id='replacement-plan')):
                    with self.assertRaisesRegex(ValidationError, 'unknown|stopped'):
                        adapters[port](retry)
                self.assertEqual(before, len(http.posts))

    def test_readback_mismatch_durably_stops(self):
        for port in PORTS:
            with self.subTest(port=port):
                adapters, http, config, _ = self.host()
                self.prepare(port, adapters, http)
                http.readback_mismatch = True
                request = self.payload(port)
                with self.assertRaisesRegex(ValidationError, 'suspected external automation'):
                    adapters[port](request)
                before = len(http.posts)
                with self.assertRaisesRegex(ValidationError, 'unknown|stopped'):
                    adapters[port](request)
                self.assertEqual(before, len(http.posts))
                records = [json.loads(p.read_text()) for p in Path(config['codex']['run_record_directory']).glob('plan-write-*.json')]
                self.assertTrue(any(r.get('status') == 'STOPPED' and 'actor' in r and 'observed_at' in r for r in records))
                if port in ('create_epic', 'create_plan_ticket', 'link_issues', 'assign_to_sprint'):
                    self.assertTrue(any(r.get('status') == 'STOPPED' and r['jira_updated_at'] == '2026-11-30T00:00:00Z' for r in records))
                self.assertTrue(all(r['observed_at'] == FakeClock().now()
                                    for r in records if r.get('status') == 'STOPPED'))

    def test_other_project_disabled_and_missing_mapping_make_no_request(self):
        for port in PORTS:
            for mode in ('project', 'disabled', 'mapping'):
                with self.subTest(port=port, mode=mode):
                    adapters, http, _, _ = self.host(disabled=mode == 'disabled', missing='team' if mode == 'mapping' else None)
                    request = self.request(port)
                    if mode == 'project':
                        request['project_id'] = 'foreign'
                    with self.assertRaises(ValidationError):
                        adapters[port](request)
                    self.assertEqual([], http.calls)

    def test_out_of_scope_refuses_before_post(self):
        for port in PORTS:
            with self.subTest(port=port):
                adapters, http, _, _ = self.host(scope=False)
                request = self.request(port)
                if 'labels' in request:
                    request['labels'] = ['unrelated']
                if port in ('link_issues', 'assign_to_sprint'):
                    if port == 'assign_to_sprint':
                        self.prepare(port, adapters, http)
                        request = self.payload(port)
                        http.issues[request['issue']]['fields']['labels'] = []
                    else:
                        http.issues['EX-1'] = http.issue('EX-1')
                        http.issues['EX-1']['fields']['labels'] = []
                before = len(http.posts)
                with self.assertRaises(ValidationError):
                    adapters[port](request)
                self.assertEqual(before, len(http.posts))

    def test_future_sprint_reused_and_release_date_clash_refused(self):
        adapters, http, _, _ = self.host()
        http.sprints[8] = dict(id=8, name='Existing', state='future', originBoardId=5,
            startDate='2026-11-30T00:00:00Z', endDate='2026-12-14T00:00:00Z')
        self.assertEqual(8, adapters['ensure_next_sprint'](self.request('ensure_next_sprint'))['id'])
        self.assertEqual([], http.posts)
        http.versions = [dict(id='9', projectId='project-1', name='Demo release',
            startDate='2026-11-30', releaseDate='2026-12-14')]
        with self.assertRaisesRegex(ValidationError, 'different dates'):
            adapters['create_release'](self.request('create_release'))
        self.assertEqual([], http.posts)

    def test_assignment_refuses_active_and_closed_membership_and_unowned_issue(self):
        for state in ('active', 'closed', 'unowned'):
            adapters, http, _, _ = self.host()
            self.prepare('assign_to_sprint', adapters, http)
            request = self.payload('assign_to_sprint')
            if state == 'unowned':
                request['creation_operation_id'] = 'not-from-plan'
            else:
                http.issues[request['issue']]['fields']['customfield_4'] = [dict(id=7, state=state)]
            before = len(http.posts)
            with self.assertRaises(ValidationError):
                adapters['assign_to_sprint'](request)
            self.assertEqual(before, len(http.posts))

    def test_identical_release_and_existing_directed_links_are_observed_without_post(self):
        adapters, http, _, _ = self.host()
        http.versions = [dict(id='9', projectId='project-1', name='Demo release',
            startDate='2026-11-30', releaseDate='2026-12-13')]
        release = dict(self.request('create_release'), existing_release_id='9')
        self.assertEqual('9', adapters['create_release'](release)['id'])
        request = self.request('link_issues')
        adapters['link_issues'](request)
        self.assertEqual(dict(type={'name': 'Blocks'}, inwardIssue={'key': 'EX-1'}, outwardIssue={'key': 'EX-2'}), http.posts[-1][1])
        reverse = dict(request, operation_id='reverse', source='EX-2', target='EX-1', relationship='is blocked by')
        adapters['link_issues'](reverse)
        self.assertEqual(1, len(http.posts))

    def test_both_link_endpoints_and_parent_version_board_are_project_bound(self):
        for port in ('create_plan_ticket', 'link_issues', 'ensure_next_sprint', 'assign_to_sprint'):
            with self.subTest(port=port):
                adapters, http, _, _ = self.host()
                self.prepare(port, adapters, http)
                if port in ('create_plan_ticket', 'link_issues'):
                    target = 'EX-10' if port == 'create_plan_ticket' else 'EX-2'
                    http.issues[target] = http.issue(target, 'Epic' if port == 'create_plan_ticket' else 'Task')
                    http.issues[target]['fields']['project'] = dict(id='foreign', key='OTHER')
                else:
                    original = http.respond
                    def foreign(method, url, *, body):
                        status, raw = original(method, url, body=body)
                        if url.endswith('/configuration'):
                            value = json.loads(raw)
                            value['location']['projectId'] = 'foreign'
                            raw = json.dumps(value)
                        return status, raw
                    http.respond = foreign
                before = len(http.posts)
                with self.assertRaises(ValidationError):
                    adapters[port](self.payload(port))
                self.assertEqual(before, len(http.posts))

    def test_missing_board_and_each_field_mapping_refuse_without_http(self):
        for mapping in FIELDS:
            adapters, http, _, _ = self.host(missing=mapping)
            with self.assertRaises(ValidationError):
                adapters['create_epic'](self.request('create_epic'))
            self.assertEqual([], http.calls)
        for port in ('ensure_next_sprint', 'assign_to_sprint'):
            adapters, http, config, build = self.host()
            config['jira']['plan_writes'].pop('board_id')
            adapters = build(dict(config, _http_transport=http, _runner=FakeRunner(), _clock=FakeClock()))
            with self.assertRaises(ValidationError):
                adapters[port](self.request(port))
            self.assertEqual([], http.calls)

    def test_planned_leaf_extension_on_create_ticket_and_legacy_id_collision(self):
        adapters, http, config, build = self.host()
        config['usage'] = {}
        adapters = build(dict(config, _http_transport=http, _runner=FakeRunner(), _clock=FakeClock()))
        request = self.request('create_plan_ticket')
        before = len(http.calls)
        with self.assertRaisesRegex(ValidationError, 'apply capability'):
            adapters['create_ticket'](request)
        self.assertEqual(before, len(http.calls))
        result = adapters['create_plan_ticket'](request)
        self.assertEqual(result, adapters['create_plan_ticket'](request))
        self.assertEqual('Story', result['fields']['issuetype']['name'])
        self.assertEqual('doc', result['fields']['description']['type'])
        legacy = dict(operation_id=request['operation_id'], fields=dict(project={'id': 'project-1'},
            issuetype={'name': 'Task'}, summary='Synthetic', labels=['admitted']), preparation=None)
        with self.assertRaisesRegex(ValidationError, 'retained intent'):
            adapters['create_ticket'](legacy)
        self.assertEqual(1, len(http.posts))

    def test_equivalent_provider_sprint_timestamps_allow_creation_and_reuse(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                adapters, http, _, _ = self.host()
                if existing:
                    http.sprints[8] = dict(id=8, name='Next', state='future', originBoardId=5,
                        startDate='2026-11-30T00:00:00Z', endDate='2026-12-14T00:00:00Z')
                http.normalize_sprint_dates = True
                result = adapters['ensure_next_sprint'](self.request('ensure_next_sprint'))
                self.assertEqual(8, result['id'])
                self.assertEqual(0 if existing else 1, len(http.posts))
                if not existing:
                    self.assertEqual('2026-11-30T00:00:00Z', http.posts[-1][1]['startDate'])
                    self.assertEqual('2026-12-14T00:00:00Z', http.posts[-1][1]['endDate'])

    def test_approved_sprint_dates_refuse_creation_and_reuse_before_write(self):
        for existing in (False, True):
            adapters, http, _, _ = self.host()
            if existing:
                http.sprints[8] = dict(id=8, name='Next', state='future', originBoardId=5,
                    startDate='2026-11-30T00:00:00Z', endDate='2026-12-14T00:00:00Z')
            request = dict(self.request('ensure_next_sprint'), start_date='2026-12-01', end_date='2026-12-15')
            with self.assertRaisesRegex(ValidationError, 'approved plan'):
                adapters['ensure_next_sprint'](request)
            self.assertEqual([], http.posts)

    def test_release_name_alone_refuses_but_explicit_id_can_be_adopted(self):
        adapters, http, _, _ = self.host()
        http.versions = [dict(id='9', projectId='project-1', name='Demo release',
            startDate='2026-11-30', releaseDate='2026-12-13')]
        request = self.request('create_release')
        with self.assertRaisesRegex(ValidationError, 'existing_release_id'):
            adapters['create_release'](request)
        self.assertEqual([], http.posts)
        result = adapters['create_release'](dict(request, existing_release_id='9'))
        self.assertEqual('9', result['id'])
        self.assertFalse(result.wrote)
        self.assertEqual([], http.posts)

    def test_sprint_calendar_dates_across_site_dst_changes(self):
        for end, start, finish in (
                ('2026-03-28T23:30:00Z', '2026-03-29', '2026-04-12'),
                ('2026-10-24T22:30:00Z', '2026-10-25', '2026-11-08')):
            adapters, http, config, build = self.host()
            config['jira']['plan_writes']['site_timezone'] = 'Europe/London'
            http.sprints[7]['endDate'] = end
            adapters = build(dict(config, _http_transport=http, _runner=FakeRunner(), _clock=FakeClock()))
            request = dict(self.request('ensure_next_sprint'), start_date=start, end_date=finish)
            result = adapters['ensure_next_sprint'](request)
            self.assertEqual(8, result['id'])
            self.assertTrue(result.wrote)
            self.assertEqual(start, result['startDate'][:10])
            self.assertEqual(finish, result['endDate'][:10])

    def test_cached_release_requires_creation_proof_or_explicit_id(self):
        ports, http, config, _ = self.host()
        request = self.request('create_release')
        ports['create_release'](request)
        for path in Path(config['codex']['run_record_directory']).glob('plan-write-*.json'):
            record = json.loads(path.read_text())
            record.pop('did_write', None)
            path.write_text(json.dumps(record))
        http.calls.clear()
        for retry in (request, dict(request, operation_id='legacy-item-alias')):
            with self.assertRaisesRegex(ValidationError, 'creation proof'):
                ports['create_release'](retry)
        self.assertEqual([], http.calls)

    def test_adopted_assignment_requires_matching_specification_and_provider_creation(self):
        ports, http, config, _ = self.host()
        metadata = dict(specification_sha256='a' * 64, specification_item_id='["T-1","issue"]')
        creation = dict(self.request('create_plan_ticket'), **metadata)
        value = ports['create_plan_ticket'](creation)
        http.sprints[8] = dict(id=8, name='Next', state='future', originBoardId=5,
            startDate='2026-11-30T00:00:00Z', endDate='2026-12-14T00:00:00Z')
        request = dict(self.request('assign_to_sprint'), plan_id='revised-plan',
                       issue=value['key'], existing_issue_key=value['key'], **metadata)
        missing_marker = dict(request)
        missing_marker.pop('existing_issue_key')
        for bad in (missing_marker, dict(request, specification_sha256='b' * 64),
                    dict(request, specification_item_id='["T-2","issue"]'),
                    dict(request, creation_operation_id='unobserved'),
                    dict(request, existing_issue_key='EX-999')):
            before = len(http.posts)
            with self.assertRaises(ValidationError):
                ports['assign_to_sprint'](bad)
            self.assertEqual(before, len(http.posts))
        saved = {}
        for path in Path(config['codex']['run_record_directory']).glob('plan-write-*.json'):
            record = json.loads(path.read_text())
            saved[path] = deepcopy(record)
            binding = record['provider_binding']
            record['provider_binding'] = ('0' if binding[0] != '0' else '1') + binding[1:]
            path.write_text(json.dumps(record))
        before = len(http.posts)
        with self.assertRaises(ValidationError):
            ports['assign_to_sprint'](request)
        self.assertEqual(before, len(http.posts))
        for path, record in saved.items():
            path.write_text(json.dumps(record))
        result = ports['assign_to_sprint'](request)
        self.assertEqual(value['key'], result['key'])
        self.assertEqual([8], [v['id'] for v in result['fields'][FIELDS['sprint']]])
        self.assertEqual(before + 1, len(http.posts))


if __name__ == '__main__':
    unittest.main()
