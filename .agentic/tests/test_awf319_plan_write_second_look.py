"""Offline regressions for the slice 3 advisory findings."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

import test_awf319_jira_write_ports as base
from agentic import ValidationError


class SecondLookTests(unittest.TestCase):
    host = base.PlanWriteTests.host
    setUp = base.PlanWriteTests.setUp

    def request(self, port):
        request = base.PlanWriteTests.request(self, port)
        if port in ('create_epic', 'create_plan_ticket', 'create_release', 'link_issues'):
            request['plan_item_id'] = port + '-item'
        return request

    def test_item_retry_under_new_operation_reuses_observation_after_restart(self):
        for port in ('create_epic', 'create_plan_ticket', 'create_release', 'link_issues'):
            with self.subTest(port=port):
                adapters, http, config, build = self.host()
                request = self.request(port)
                result = adapters[port](request)
                before = len(http.posts)
                restarted = build(dict(config, _http_transport=http, _runner=base.FakeRunner(), _clock=base.FakeClock()))
                retry = dict(request, operation_id='fresh-operation')
                self.assertEqual(result, restarted[port](retry))
                self.assertEqual(before, len(http.posts))
                changed = dict(retry, summary='Changed') if 'summary' in retry else dict(retry, start_date='2026-12-01') if port == 'create_release' else dict(retry, target='EX-3')
                with self.assertRaisesRegex(ValidationError, 'retained intent'):
                    restarted[port](changed)
                self.assertEqual(before, len(http.posts))

    def test_item_identity_rejects_changed_intent_and_kind_under_new_operation(self):
        adapters, http, _, _ = self.host()
        request = self.request('create_epic')
        adapters['create_epic'](request)
        for changed in (dict(request, operation_id='changed', summary='Different'),
                        dict(self.request('create_plan_ticket'), operation_id='demo', plan_item_id=request['plan_item_id'])):
            port = 'create_plan_ticket' if 'issue_type' in changed else 'create_epic'
            with self.assertRaisesRegex(ValidationError, 'retained intent'):
                adapters[port](changed)
        self.assertEqual(1, len(http.posts))

    def test_missing_item_identity_refuses_before_http(self):
        for port in ('create_epic', 'create_plan_ticket', 'create_release', 'link_issues'):
            adapters, http, _, _ = self.host()
            request = self.request(port)
            request.pop('plan_item_id')
            with self.assertRaises(ValidationError):
                adapters[port](request)
            self.assertEqual([], http.calls)

    def test_demo_story_alias_uses_the_same_item_fence(self):
        adapters, http, config, build = self.host()
        config['usage'] = {}
        adapters = build(dict(config, _http_transport=http, _runner=base.FakeRunner(), _clock=base.FakeClock()))
        request = dict(self.request('create_plan_ticket'), summary='Sprint demo',
                       description='Show the working component and its pass checks')
        before = len(http.calls)
        with self.assertRaisesRegex(ValidationError, 'apply capability'):
            adapters['create_ticket'](request)
        self.assertEqual(before, len(http.calls))
        result = adapters['create_plan_ticket'](request)
        self.assertEqual('Story', result['fields']['issuetype']['name'])
        self.assertEqual(result, adapters['create_plan_ticket'](dict(request, operation_id='demo-reapply')))
        self.assertEqual(1, len(http.posts))
        other = dict(request, operation_id='another-demo', plan_item_id='another-demo')
        self.assertNotEqual(result['key'], adapters['create_plan_ticket'](other)['key'])
        self.assertEqual(2, len(http.posts))

    def transform(self, http, change):
        original = http.respond
        def respond(method, url, *, body):
            status, raw = original(method, url, body=body)
            if method == 'GET' and '/issue/' in url and http.posts:
                value = json.loads(raw)
                change(value['fields'])
                raw = json.dumps(value)
            return status, raw
        http.respond = respond

    def test_provider_shapes_compare_by_normalized_value(self):
        for port in ('create_epic', 'create_plan_ticket'):
            for shape in ('labels', 'team', 'markdown', 'adf', 'values'):
                with self.subTest(port=port, shape=shape):
                    adapters, http, _, _ = self.host()
                    request = self.request(port)
                    request.update(labels=['release-1.9.7', 'tier-3', 'planning', 'jira'], team='team-id')
                    if shape in ('markdown', 'adf'):
                        request['description'] = '# Demo\n\n**Show** [working](https://example.invalid) `checks`'
                    def change(fields):
                        if shape == 'labels':
                            fields['labels'] = sorted(fields['labels'])
                        elif shape == 'team':
                            fields[base.FIELDS['team']] = dict(id='team-id', name='Display name')
                        elif shape == 'markdown':
                            fields['description'] = 'Demo\nShow working checks'
                        elif shape == 'adf':
                            fields['description'] = dict(type='doc', version=1, content=[
                                dict(type='heading', attrs=dict(level=1), content=[dict(type='text', text='Demo')]),
                                dict(type='paragraph', content=[dict(type='text', text='Show', marks=[dict(type='strong')]),
                                     dict(type='text', text=' working checks')])])
                        else:
                            fields[base.FIELDS['story_points']] = 5.0
                            if port == 'create_plan_ticket':
                                fields['priority'] = dict(id='2', name='High')
                    self.transform(http, change)
                    result = adapters[port](request)
                    self.assertEqual(request['summary'], result['fields']['summary'])
                    self.assertEqual(1, len(http.posts))

    def test_genuine_field_difference_stops_all_plan_ports_without_repost(self):
        changes = dict(labels=['different'], customfield_1=dict(id='other-team'), customfield_3=8,
                       customfield_2='2026-12-01', duedate='2026-12-14', priority=dict(name='Low'),
                       description='Different checks')
        for field, value in changes.items():
            with self.subTest(field=field):
                adapters, http, config, _ = self.host()
                self.transform(http, lambda fields: fields.update({field: deepcopy(value)}))
                with self.assertRaisesRegex(ValidationError, 'suspected external automation'):
                    adapters['create_plan_ticket'](self.request('create_plan_ticket'))
                with self.assertRaisesRegex(ValidationError, 'unknown|stopped'):
                    adapters['create_release'](self.request('create_release'))
                self.assertEqual(1, len(http.posts))

    def test_stopped_timestamps_distinguish_controller_and_jira_clocks(self):
        adapters, http, config, _ = self.host()
        http.readback_mismatch = True
        with self.assertRaisesRegex(ValidationError, 'suspected external automation'):
            adapters['create_epic'](self.request('create_epic'))
        records = [json.loads(p.read_text()) for p in Path(config['codex']['run_record_directory']).glob('plan-write-*.json')]
        self.assertTrue(records)
        for record in records:
            self.assertEqual('STOPPED', record['status'])
            self.assertEqual(base.FakeClock().now(), record['observed_at'])
            self.assertEqual('2026-11-30T00:00:00Z', record['jira_updated_at'])

    def test_unknown_outcome_retains_unknown_jira_time_and_controller_clock(self):
        adapters, http, config, _ = self.host()
        http.timeout = True
        request = self.request('create_epic')
        with self.assertRaisesRegex(ValidationError, 'suspected external automation'):
            adapters['create_epic'](request)
        records = [json.loads(p.read_text()) for p in Path(config['codex']['run_record_directory']).glob('plan-write-*.json')]
        self.assertEqual(2, len(records))
        for record in records:
            self.assertEqual('STOPPED', record['status'])
            self.assertEqual(base.FakeClock().now(), record['observed_at'])
            self.assertIsNone(record['jira_updated_at'])
            self.assertEqual('unknown', record['actor'])
            self.assertEqual(request['plan_item_id'], record['plan_item_id'])
        with self.assertRaisesRegex(ValidationError, 'stopped'):
            adapters['create_epic'](dict(request, operation_id='retry-new-operation'))
        self.assertEqual(1, len(http.posts))

    def test_stopped_plan_leaves_legacy_creation_on_its_own_operation_rule(self):
        adapters, http, config, build = self.host()
        http.timeout = True
        with self.assertRaisesRegex(ValidationError, 'suspected external automation'):
            adapters['create_epic'](self.request('create_epic'))
        http.timeout = False
        config['usage'] = {}
        adapters = build(dict(config, _http_transport=http, _runner=base.FakeRunner(), _clock=base.FakeClock()))
        legacy = dict(operation_id='legacy', fields=dict(project=dict(id='project-1'),
            issuetype=dict(name='Task'), summary='Legacy', labels=['admitted']), preparation=None)
        before = len(http.posts)
        result = adapters['create_ticket'](legacy)
        self.assertEqual(before + 1, len(http.posts))
        self.assertEqual(result, adapters['create_ticket'](legacy))
        self.assertEqual(before + 1, len(http.posts))

    def test_release_archived_between_inventory_and_readback_stops(self):
        adapters, http, _, _ = self.host()
        http.versions = [dict(id='9', projectId='project-1', name='Demo release',
            startDate='2026-11-30', releaseDate='2026-12-13')]
        original = http.respond
        def respond(method, url, *, body):
            status, raw = original(method, url, body=body)
            if method == 'GET' and url.endswith('/version/9'):
                raw = json.dumps(dict(json.loads(raw), archived=True))
            return status, raw
        http.respond = respond
        with self.assertRaisesRegex(ValidationError, 'suspected external automation'):
            adapters['create_release'](dict(self.request('create_release'), existing_release_id='9'))
        with self.assertRaisesRegex(ValidationError, 'stopped'):
            adapters['create_epic'](self.request('create_epic'))
        self.assertEqual([], http.posts)

    def test_released_or_archived_milestone_refuses_without_post(self):
        for flag in ('released', 'archived'):
            adapters, http, _, _ = self.host()
            http.versions = [dict(id='9', projectId='project-1', name='Demo release',
                startDate='2026-11-30', releaseDate='2026-12-13', **{flag: True})]
            with self.assertRaisesRegex(ValidationError, 'released|archived'):
                adapters['create_release'](self.request('create_release'))
            self.assertEqual([], http.posts)


if __name__ == '__main__':
    unittest.main()
