"""Offline apply orchestration against the governed ports and fake transport."""
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from types import SimpleNamespace
import unittest

import test_awf319_jira_write_ports as base
from agentic import ValidationError
from agentic.jira_plan_apply import apply_plan


NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                            ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def seal(plan):
    plan.pop('plan_sha256', None)
    plan['plan_sha256'] = digest(plan)
    return plan


def proposal(config):
    common = dict(project='EX', team='Generic team', start_date='2026-11-30',
                  due_date='2026-12-13', labels=['admitted'])
    tickets = [dict(common, id='T-1', epic='E-1', summary='Build component',
        acceptance_criteria=[dict(text='Works', requirements=['REQ-001'])],
        named_test='TEST-001', estimate=dict(working_days=1, assumptions=['One lane']),
        story_points=3, priority='High', dependencies=[], risk_tier=3,
        closure_standard='FULL', files=['src/component.py'], components=['COMP-001']),
        dict(common, id='T-2', epic='E-1', summary='Integrate component',
        acceptance_criteria=[dict(text='Integrated', requirements=['REQ-002'])],
        named_test='TEST-002', estimate=dict(working_days=1, assumptions=['One lane']),
        story_points=5, priority='Medium', dependencies=['T-1'], risk_tier=2,
        closure_standard='FULL', files=['src/integration.py'], components=['COMP-001'])]
    demo = dict(summary='Demonstrate component', what_to_show='Working component',
                pass_checks=['Output is correct'], depends_on=['T-1', 'T-2'],
                sprint_index=1, project='EX', labels=['admitted'], epic='E-1',
                story_points=1, priority='High')
    return seal(dict(format='awf-jira-plan-1', execution_authority=False,
        configuration_sha256=digest(config), source_specification_sha256='a' * 64,
        planning_defaults=dict(team='Generic team', labels=['admitted']),
        epics=[dict(common, id='E-1', summary='Component', component='COMP-001', relative_size=8)],
        tickets=tickets, next_sprint=dict(ticket_ids=['T-1'], start_date='2026-11-30',
        end_date='2026-12-14'), milestones=[dict(id='M-1', sprint_index=1,
        component='COMP-001', what_to_show='Working component', pass_checks=['Output is correct'],
        required_ticket_ids=['T-1', 'T-2'], release_date='2026-12-14', demo_story=demo)]))


def approval(plan, **changes):
    return SimpleNamespace(**dict(dict(verified=True, plan_sha256=plan['plan_sha256'],
        specification_sha256=plan['source_specification_sha256'], review_sha256='b' * 64,
        expires_at='2026-12-01T00:00:00Z'), **changes))


class Crash(BaseException):
    pass


class ApplyTests(unittest.TestCase):
    host = base.PlanWriteTests.host
    setUp = base.PlanWriteTests.setUp

    def capture(self, ports, calls, before=None):
        def bind(kind):
            def call(request):
                if before:
                    before(kind, request)
                calls.append((kind, deepcopy(request)))
                return ports[kind](request)
            return call
        return {kind: bind(kind) for kind in base.PORTS}

    def test_full_order_readback_fields_demo_links_and_retained_replay(self):
        ports, http, config, build = self.host()
        plan = proposal(config)
        original = deepcopy(plan)
        calls = []
        result = apply_plan(plan, approval(plan), self.capture(ports, calls), config, NOW)
        self.assertEqual('APPLIED', result['status'])
        self.assertEqual([], result['stopped'])
        self.assertEqual([], result['not_attempted'])
        self.assertEqual(['create_release', 'create_epic', 'create_plan_ticket',
            'create_plan_ticket', 'link_issues', 'ensure_next_sprint', 'assign_to_sprint',
            'create_plan_ticket', 'assign_to_sprint', 'link_issues', 'link_issues'],
            [kind for kind, _ in calls])
        self.assertEqual(11, len(result['written']))
        self.assertTrue(all(row['result'] for row in result['written']))
        leaf = calls[2][1]
        self.assertEqual(3, leaf['story_points'])
        self.assertEqual('9', leaf['fix_version'])
        self.assertEqual(calls[1][1]['team'], leaf['team'])
        demo = calls[7][1]
        self.assertEqual('Story', demo['issue_type'])
        self.assertIn('Working component', demo['description'])
        self.assertIn('Output is correct', demo['description'])
        self.assertEqual('9', demo['fix_version'])
        self.assertEqual(8, calls[8][1]['sprint_id'])
        self.assertEqual(calls[7][1]['operation_id'], calls[8][1]['creation_operation_id'])
        self.assertEqual(3, len(http.links))
        created = [row['result']['key'] for row in result['written']
                   if row['port'] == 'create_plan_ticket']
        self.assertEqual(created[:2], [link['inwardIssue']['key'] for link in http.links[1:]])
        self.assertEqual([created[2], created[2]], [link['outwardIssue']['key'] for link in http.links[1:]])
        self.assertEqual(8, http.issues[created[2]]['fields'][base.FIELDS['sprint']][0]['id'])
        self.assertEqual(original, plan)
        posts = deepcopy(http.posts)
        restarted = build(dict(config, _http_transport=http, _runner=base.FakeRunner(), _clock=base.FakeClock()))
        self.assertEqual(result, apply_plan(plan, approval(plan), restarted, config, NOW))
        self.assertEqual(posts, http.posts)

    def test_crash_after_each_completed_operation_resumes_without_duplicate_posts(self):
        for count in range(1, 12):
            with self.subTest(count=count):
                ports, http, config, build = self.host()
                plan, calls = proposal(config), []
                def before(kind, request):
                    if len(calls) == count:
                        raise Crash()
                if count < 11:
                    with self.assertRaises(Crash):
                        apply_plan(plan, approval(plan), self.capture(ports, calls, before), config, NOW)
                else:
                    apply_plan(plan, approval(plan), self.capture(ports, calls), config, NOW)
                retained = deepcopy(http.posts)
                restarted = build(dict(config, _http_transport=http, _runner=base.FakeRunner(), _clock=base.FakeClock()))
                result = apply_plan(plan, approval(plan), restarted, config, NOW)
                self.assertEqual('APPLIED', result['status'])
                self.assertEqual(retained, http.posts[:len(retained)])
                self.assertEqual(11, len(http.posts))
                self.assertEqual(4, len(http.issues))

    def test_stopped_midway_and_unknown_outcome_halt_and_never_reissue(self):
        for mode in ('mismatch', 'timeout'):
            with self.subTest(mode=mode):
                ports, http, config, build = self.host()
                plan, calls = proposal(config), []
                def before(kind, request):
                    if len(calls) == 2:
                        http.readback_mismatch = mode == 'mismatch'
                        http.timeout = mode == 'timeout'
                result = apply_plan(plan, approval(plan), self.capture(ports, calls, before), config, NOW)
                self.assertEqual('STOPPED', result['status'])
                self.assertEqual(2, len(result['written']))
                self.assertEqual(1, len(result['stopped']))
                self.assertEqual('T-1', result['stopped'][0]['item_id'])
                self.assertEqual(8, len(result['not_attempted']))
                self.assertIn('suspected external automation', result['stopped'][0]['reason'])
                self.assertEqual(3, len(http.posts))
                http.timeout = http.readback_mismatch = False
                restarted = build(dict(config, _http_transport=http, _runner=base.FakeRunner(), _clock=base.FakeClock()))
                again = apply_plan(plan, approval(plan), restarted, config, NOW)
                self.assertEqual('STOPPED', again['status'])
                self.assertEqual(3, len(http.posts))

    def test_mismatched_expired_unverified_and_malformed_approvals_refuse_before_request(self):
        ports, http, config, _ = self.host()
        plan = proposal(config)
        bad = [None, {}, approval(plan, plan_sha256='c' * 64),
            approval(plan, specification_sha256='c' * 64), approval(plan, verified=1),
            approval(plan, expires_at=NOW.isoformat()), approval(plan, expires_at='invalid'),
            approval(plan, review_sha256=''), approval(plan, expires_at='2026-12-01T00:00:00')]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    apply_plan(plan, value, ports, config, NOW)
        self.assertEqual([], http.calls)

    def test_tampered_seal_and_configuration_refuse_before_request(self):
        ports, http, config, _ = self.host()
        plan = proposal(config)
        tampered = deepcopy(plan)
        tampered['tickets'][0]['summary'] = 'Changed'
        for candidate, settings in ((tampered, config), (plan, dict(config, changed=True))):
            with self.assertRaises(ValidationError):
                apply_plan(candidate, approval(plan), ports, settings, NOW)
        self.assertEqual([], http.calls)

    def test_disabled_returns_local_plan_without_calling_any_port(self):
        _, http, config, _ = self.host(disabled=True)
        plan = proposal(config)
        result = apply_plan(plan, approval(plan), {}, config, NOW)
        self.assertEqual('LOCAL_PROVISIONAL', result['status'])
        self.assertEqual(plan, result['provisional_records'])
        self.assertEqual([], result['written'])
        self.assertEqual([], http.calls)

    def test_existing_future_sprint_is_reused(self):
        ports, http, config, _ = self.host()
        http.sprints[8] = dict(id=8, name='Existing', state='future', originBoardId=5,
            startDate='2026-11-30T00:00:00Z', endDate='2026-12-14T00:00:00Z')
        plan = proposal(config)
        self.assertEqual('APPLIED', apply_plan(plan, approval(plan), ports, config, NOW)['status'])
        self.assertFalse(any(path == '/rest/agile/1.0/sprint' for path, _ in http.posts))

    def test_existing_future_sprint_with_different_dates_stops_before_assignment(self):
        ports, http, config, _ = self.host()
        http.sprints[8] = dict(id=8, name='Different', state='future', originBoardId=5,
            startDate='2027-01-01T00:00:00Z', endDate='2027-01-15T00:00:00Z')
        plan = proposal(config)
        result = apply_plan(plan, approval(plan), ports, config, NOW)
        self.assertEqual('STOPPED', result['status'])
        self.assertEqual('ensure_next_sprint', result['stopped'][0]['port'])
        self.assertEqual(5, len(result['written']))
        self.assertEqual(5, len(result['not_attempted']))
        self.assertEqual(5, len(http.posts))

    def test_crash_after_post_before_readback_retains_intent_and_never_reissues(self):
        ports, http, config, build = self.host()
        plan = proposal(config)
        original = http.respond
        def respond(method, url, *, body):
            response = original(method, url, body=body)
            if method == 'POST' and len(http.posts) == 3:
                raise Crash()
            return response
        http.respond = respond
        with self.assertRaises(Crash):
            apply_plan(plan, approval(plan), ports, config, NOW)
        http.respond = original
        restarted = build(dict(config, _http_transport=http, _runner=base.FakeRunner(), _clock=base.FakeClock()))
        result = apply_plan(plan, approval(plan), restarted, config, NOW)
        self.assertEqual('STOPPED', result['status'])
        self.assertEqual(2, len(result['written']))
        self.assertEqual('T-1', result['stopped'][0]['item_id'])
        self.assertEqual(3, len(http.posts))

    def test_unresolved_release_points_or_later_sprint_refuse_before_requests(self):
        for mode in ('points', 'release', 'sprint', 'existing'):
            ports, http, config, _ = self.host()
            plan = proposal(config)
            if mode == 'points':
                plan['tickets'][0].pop('story_points')
            elif mode == 'release':
                plan['milestones'][0]['required_ticket_ids'].remove('T-2')
            elif mode == 'existing':
                plan['epics'][0]['existing_epic_key'] = 'EX-10'
            else:
                plan['milestones'][0]['sprint_index'] = 2
            seal(plan)
            with self.assertRaises(ValidationError):
                apply_plan(plan, approval(plan), ports, config, NOW)
            self.assertEqual([], http.calls)

    def test_returned_unknown_status_stops_without_calling_later_ports(self):
        _, _, config, _ = self.host()
        plan, calls = proposal(config), []
        def unknown(request):
            calls.append(request)
            return dict(status='UNKNOWN')
        ports = {kind: unknown for kind in base.PORTS}
        result = apply_plan(plan, approval(plan), ports, config, NOW)
        self.assertEqual('STOPPED', result['status'])
        self.assertEqual([], result['written'])
        self.assertEqual(1, len(calls))
        self.assertEqual(10, len(result['not_attempted']))


if __name__ == '__main__':
    unittest.main()
