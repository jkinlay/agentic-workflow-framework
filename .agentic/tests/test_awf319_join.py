"""Joined planning, protected owner authorization and fake-Jira delivery."""
from copy import deepcopy
from datetime import datetime
import contextlib
import io
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_jira_plan_commands as commands
import test_awf319_jira_write_ports as writes
from agentic import ValidationError
from agentic.jira_plan import build_plan, check_plan
from agentic.jira_plan_apply import apply_plan
from agentic.jira_plan_commands import (CommandError, VerifiedPlanApproval, apply,
    approve_request, load_verified_approval, propose, record_review, verify_approval)

NOW = commands.NOW


class JoinTests(unittest.TestCase):
    write = commands.CommandsTests.write
    sha = commands.CommandsTests.sha
    request = commands.CommandsTests.request
    sign = commands.CommandsTests.sign
    approval = commands.CommandsTests.approval
    verify = commands.CommandsTests.verify

    def setUp(self):
        commands.CommandsTests.setUp(self)
        writes.PlanWriteTests.setUp(self)
        self.ports, self.http, host, self.build = writes.PlanWriteTests.host(self, raw=True)
        original = self.c
        self.c = host
        for key in ('execution', 'operating_calendar', 'merge_gate'):
            self.c[key] = original[key]
        policy_path = Path(host['observations']['accepted_project_config']['path'])
        policy = json.loads(policy_path.read_text())
        self.c['jira']['scope'] = deepcopy(policy['jira']['scope'])
        self.c['jira']['planning'] = self.p['planning_defaults']
        self.p['planning_defaults'].update(start_date='2026-11-30', sprint_length_working_days=15,
            labels=['admitted'], field_mapping={k: writes.FIELDS[k] for k in ('team', 'start_date', 'story_points')})
        self.c['operating_calendar'].update(work_mode='continuous', working_weekdays=list(range(1, 8)))
        for row in self.p['epics'] + self.p['tickets']:
            row.update(project='EX', labels=['admitted'])
        for key in ('enabled', 'cloud_id', 'site', 'provider_project_id', 'project_key', 'controller_actor_id', 'scope'):
            self.accepted['jira'][key] = deepcopy(self.c['jira'][key])
        from agentic.authorization import ready_authorization_config_sha256
        self.provider.config_sha256 = ready_authorization_config_sha256(self.accepted)
        self.write('proposal.json', self.p)
        self.write('config.json', self.c)
        # Exercise the authoring command rather than hand-assembling its result.
        result = propose(self.root, spec='spec.md', proposal='proposal.json', config='config.json',
                         output='proposed.json', preview='proposed.md')
        self.plan = json.loads((self.root / result['plan']).read_bytes())
        self.write('plan.json', self.plan)
        self.mechanical = check_plan(self.p, self.s, self.c, self.plan, [])
        self.assertEqual('PASS', self.mechanical['status'])
        self.write('mechanical.json', self.mechanical)
        self.review.update(plan_sha256=self.sha('plan.json'), mechanical_sha256=self.sha('mechanical.json'))
        self.write('review.json', self.review)

    def authorize(self):
        result, code = record_review(self.root, review='review.json', ticket='AWF-319')
        self.assertEqual(('PASS', 0), (result['gate'], code))
        self.approval()
        self.assertEqual('VERIFIED', self.verify()['owner_authenticity'])

    def deliver(self):
        return apply(self.root, plan='plan.json', approval='approval.json', ports=self.ports, clock=lambda: NOW)

    def read_every_item(self, result):
        for row in result['written'] + result['adopted'] + result['replayed']:
            value, kind = row['result'], row['port']
            if kind in ('create_epic', 'create_plan_ticket', 'assign_to_sprint'):
                status, raw = self.http.respond('GET', '/rest/api/3/issue/' + value['key'] + '?fields=*all', body=None)
                self.assertEqual(200, status)
                self.assertEqual(value['id'], json.loads(raw)['id'])
            elif kind == 'create_release':
                self.assertTrue(any(v['id'] == value['id'] for v in self.http.versions))
            elif kind == 'ensure_next_sprint':
                self.assertEqual(value, self.http.sprints[value['id']])
            else:
                self.assertTrue(any(v['outwardIssue']['key'] == value['outwardIssue']['key'] for v in self.http.links))

    def test_end_to_end_replay_and_revised_plan_adopts_observed_keys(self):
        self.authorize()
        result = self.deliver()
        self.assertEqual('APPLIED', result['status'])
        self.assertEqual(5, len(self.http.issues))
        self.read_every_item(result)
        posts = deepcopy(self.http.posts)
        rerun = self.deliver()
        self.assertEqual('APPLIED', rerun['status'])
        self.assertEqual([], rerun['written'])
        self.assertEqual(posts, self.http.posts)
        self.read_every_item(rerun)
        proposal = deepcopy(self.p)
        observed = {v['fields']['summary']: key for key, v in self.http.issues.items()}
        proposal['epics'][0]['existing_epic_key'] = observed[proposal['epics'][0]['summary']]
        for row in proposal['tickets']:
            row['existing_issue_key'] = observed[row['summary']]
        milestone = proposal['milestones'][0]
        milestone.update(existing_release_id=self.http.versions[0]['id'],
            existing_demo_issue_key=observed[self.plan['milestones'][0]['demo_story']['summary']])
        proposal['existing_sprint_id'] = 8
        plan = build_plan(proposal, self.s, self.c)
        existing = [dict(key=key, summary=value['fields']['summary']) for key, value in self.http.issues.items()]
        mechanical = check_plan(proposal, self.s, self.c, plan, existing)
        self.assertEqual('PASS', mechanical['status'])
        for name, value in [('proposal2.json', proposal), ('plan2.json', plan),
                            ('existing2.json', existing), ('mechanical2.json', mechanical)]:
            self.write(name, value)
        review = deepcopy(self.review)
        review.update(round=2, previous_record_sha256=self.sha('review.json'),
                      plan_sha256=self.sha('plan2.json'), mechanical_sha256=self.sha('mechanical2.json'))
        review['inputs'].update(proposal='proposal2.json', plan='plan2.json',
                                existing='existing2.json', mechanical='mechanical2.json')
        self.write('review2.json', review)
        result, code = record_review(self.root, review='review2.json', previous=['review.json'], ticket='AWF-319')
        self.assertEqual(('PASS', 0), (result['gate'], code))
        request = approve_request(self.root, plan='plan2.json', spec='spec.md', review='review2.json',
            config='config.json', previous=['review.json'], actor=7, number=7, ticket='AWF-319', now=NOW)
        self.sign(request)
        verify_approval(self.root, request='request.json', approval='approval.json', plan='plan2.json',
            spec='spec.md', review='review2.json', config='config.json', now=NOW, provider_verifier=self.observe)
        result = apply(self.root, plan='plan2.json', approval='approval.json', ports=self.ports, clock=lambda: NOW)
        self.assertEqual('APPLIED', result['status'])
        self.assertEqual([], result['written'])
        self.assertEqual(posts, self.http.posts)
        self.assertEqual(5, len(self.http.issues))
        self.read_every_item(result)

    def test_only_next_sprint_assigned_later_demo_stays_dated_in_backlog(self):
        self.p['milestones'][0]['sprint_index'] = 2
        self.p['milestones'][0]['required_ticket_ids'] = ['PLAN-2']
        plan = build_plan(self.p, self.s, self.c)
        # Same in-process unit verifier fixture as the orchestration module;
        # the preceding test exercises the real protected verifier end-to-end.
        from test_awf319_plan_apply import approval
        result = apply_plan(plan, approval(plan), self.ports, self.c, datetime.fromisoformat(NOW.replace('Z', '+00:00')))
        self.assertEqual('APPLIED', result['status'])
        self.assertEqual(1, len([p for p, _ in self.http.posts if p == '/rest/agile/1.0/sprint']))
        demo = next(v for v in self.http.issues.values() if v['fields']['issuetype']['name'] == 'Story')
        self.assertEqual([], demo['fields'][writes.FIELDS['sprint']])
        self.assertEqual(plan['milestones'][0]['start_date'], demo['fields'][writes.FIELDS['start_date']])
        self.assertEqual(plan['milestones'][0]['release_date'], demo['fields']['duedate'])
        assigned = [body['issues'][0] for path, body in self.http.posts if path.endswith('/issue') and '/sprint/' in path]
        self.assertEqual(len(plan['next_sprint']['ticket_ids']), len(assigned))

    def test_raw_forged_unverified_and_expired_approval_refuse_without_requests(self):
        self.approval()
        with self.assertRaisesRegex(CommandError, 'retained'):
            self.deliver()
        self.verify()
        now = datetime.fromisoformat(NOW.replace('Z', '+00:00'))
        for value in ({'verified': True}, SimpleNamespace(verified=True), object.__new__(VerifiedPlanApproval)):
            with self.subTest(value=type(value).__name__), self.assertRaises(ValidationError):
                apply_plan(self.plan, value, self.ports, self.c, now)
        with self.assertRaisesRegex(CommandError, 'expired'):
            apply(self.root, plan='plan.json', approval='approval.json', ports=self.ports, clock=lambda: commands.EXPIRES)
        self.assertEqual([], self.http.calls)

    def test_preview_exposes_sizes_release_mapping_adoptions_and_backlog_rule(self):
        from agentic.jira_plan_commands import render_preview
        proposal = deepcopy(self.p)
        proposal['epics'][0]['existing_epic_key'] = 'EX-44'
        proposal['tickets'][0]['existing_issue_key'] = 'EX-45'
        proposal['milestones'][0].update(existing_release_id='9', existing_demo_issue_key='EX-46', sprint_index=2)
        proposal['existing_sprint_id'] = 8
        preview = render_preview(build_plan(proposal, self.s, self.c))
        for value in ('| Points | Release |', 'Team: Example team', 'EX-44', 'EX-45', 'EX-46',
                      'Existing Sprint ID: 8', 'Existing Release ID: 9',
                      'Demo points: 1; Priority: High', 'Demo assignment: dated backlog',
                      'Only the next Sprint is assigned'):
            self.assertIn(value, preview)
        self.assertEqual([], self.http.calls)

    def test_direct_plan_ports_and_legacy_creation_refuse_before_requests(self):
        for name in writes.PORTS:
            request = writes.PlanWriteTests.request(self, name)
            for forged in (None, object()):
                with self.subTest(port=name, forged=forged), self.assertRaises(ValidationError):
                    self.ports[name](request, capability=forged)
        legacy = self.build(dict(self.c, usage={}, _http_transport=self.http,
                                _runner=writes.FakeRunner(), _clock=writes.FakeClock()))
        with self.assertRaisesRegex(ValidationError, 'apply capability'):
            legacy['create_ticket'](writes.PlanWriteTests.request(self, 'create_plan_ticket'))
        for name, args in [('prepare_plan_apply', ([],)), ('check_plan_releases', ([], {}))]:
            with self.subTest(port=name), self.assertRaises(ValidationError):
                self.ports[name](*args)
        self.assertEqual([], self.http.calls)

    def test_backlog_omits_milestone_release_and_unlisted_issue_is_not_adopted(self):
        backlog = [row for row in self.plan['tickets'] if row['id'] not in self.plan['next_sprint']['ticket_ids']]
        self.assertTrue(backlog)
        self.assertTrue(all(row.get('milestone') is None for row in backlog))
        epic = self.plan['epics'][0]
        proposal = deepcopy(self.p)
        mechanical = check_plan(proposal, self.s, self.c, self.plan,
                                [dict(key='EX-44', summary=epic['summary'])])
        self.assertEqual('FAIL', mechanical['checks']['BOUNDARY']['status'])
        self.assertEqual([], self.http.calls)
        self.authorize()
        self.assertEqual('APPLIED', self.deliver()['status'])
        for row in backlog:
            issue = next(v for v in self.http.issues.values() if v['fields']['summary'] == row['summary'])
            self.assertFalse(issue['fields'].get('fixVersions'))
            self.assertFalse(issue['fields'][writes.FIELDS['sprint']])

    def test_adoption_requires_observed_keys_and_unchanged_fields(self):
        proposal = deepcopy(self.p)
        proposal['epics'][0]['existing_epic_key'] = 'EX-44'
        plan = build_plan(proposal, self.s, self.c)
        report = check_plan(proposal, self.s, self.c, plan, [])
        self.assertEqual('FAIL', report['checks']['BOUNDARY']['status'])
        # An unrelated existing Epic can be adopted by observed key; it is
        # read and matched before any Sprint/Release can be created.
        epic = plan['epics'][0]
        observed = self.http.issue('EX-44', 'Epic')
        observed['fields'].update(summary=epic['summary'], description=epic['summary'],
            duedate=epic['due_date'], labels=epic['labels'])
        observed['fields'].update({writes.FIELDS['team']: epic['team'],
            writes.FIELDS['start_date']: epic['start_date'], writes.FIELDS['story_points']: epic['relative_size']})
        self.http.issues['EX-44'] = observed
        report = check_plan(proposal, self.s, self.c, plan,
                            [dict(key='EX-44', summary=epic['summary'])])
        self.assertEqual('PASS', report['status'])
        from test_awf319_plan_apply import approval
        now = datetime.fromisoformat(NOW.replace('Z', '+00:00'))
        observed['fields']['summary'] = 'External change'
        with self.assertRaises(ValidationError) as caught:
            apply_plan(plan, approval(plan), self.ports, self.c, now)
        self.assertEqual('PLAN_APPLY_ADMISSION_REFUSED: Plan apply admission refused: validation failed', str(caught.exception))
        self.assertNotIn(observed['fields']['summary'], str(caught.exception))
        self.assertEqual([], self.http.posts)
        observed['fields']['summary'] = epic['summary']
        result = apply_plan(plan, approval(plan), self.ports, self.c, now)
        self.assertEqual('APPLIED', result['status'])
        self.assertEqual(1, sum(v['fields']['issuetype']['name'] == 'Epic' for v in self.http.issues.values()))
        self.assertEqual(1, len([v for v in result['adopted'] if v['port'] == 'create_epic']))

    def test_accepted_policy_identity_and_write_field_mapping_cannot_be_swapped(self):
        self.authorize()
        self.accepted['jira']['provider_project_id'] = 'other-project'
        with self.assertRaises(CommandError):
            self.deliver()
        self.assertEqual([], self.http.calls)
        self.accepted['jira']['provider_project_id'] = self.c['jira']['provider_project_id']
        plan = deepcopy(self.plan)
        plan['planning_defaults']['field_mapping']['team'] = 'customfield_999'
        config = deepcopy(self.c)
        config['jira']['planning'] = plan['planning_defaults']
        from test_awf319_plan_apply import approval, seal, digest
        plan['configuration_sha256'] = digest(config)
        seal(plan)
        with self.assertRaises(ValidationError) as caught:
            apply_plan(plan, approval(plan), self.ports, config, datetime.fromisoformat(NOW.replace('Z', '+00:00')))
        self.assertEqual('PLAN_APPLY_ADMISSION_REFUSED: Plan apply admission refused: validation failed', str(caught.exception))
        self.assertNotIn(plan['planning_defaults']['field_mapping']['team'], str(caught.exception))
        self.assertEqual([], self.http.calls)

    def test_adopted_epic_remains_in_cross_plan_ledger_after_interruption(self):
        proposal = deepcopy(self.p)
        proposal['epics'][0]['existing_epic_key'] = 'EX-44'
        plan = build_plan(proposal, self.s, self.c)
        epic = plan['epics'][0]
        value = self.http.issue('EX-44', 'Epic')
        value['fields'].update(summary=epic['summary'], description=epic['summary'],
            duedate=epic['due_date'], labels=epic['labels'])
        value['fields'].update({writes.FIELDS['team']: epic['team'],
            writes.FIELDS['start_date']: epic['start_date'], writes.FIELDS['story_points']: epic['relative_size']})
        self.http.issues['EX-44'] = value
        class Crash(BaseException):
            pass
        def crash(*args, **kwargs):
            raise Crash()
        from test_awf319_plan_apply import approval
        now = datetime.fromisoformat(NOW.replace('Z', '+00:00'))
        with self.assertRaises(Crash):
            apply_plan(plan, approval(plan), dict(self.ports, create_plan_ticket=crash), self.c, now)
        self.assertEqual(2, len(self.http.posts))
        proposal['epics'][0].pop('existing_epic_key')
        proposal['existing_sprint_id'] = 8
        proposal['milestones'][0]['existing_release_id'] = '9'
        revised = build_plan(proposal, self.s, self.c)
        posts, calls = deepcopy(self.http.posts), len(self.http.calls)
        with self.assertRaises(ValidationError) as caught:
            apply_plan(revised, approval(revised), self.ports, self.c, now)
        self.assertEqual('PLAN_APPLY_ADMISSION_REFUSED: Plan apply admission refused: validation failed', str(caught.exception))
        self.assertNotIn('EPIC-1', str(caught.exception))
        self.assertEqual(posts, self.http.posts)
        self.assertEqual(calls, len(self.http.calls))
        self.assertEqual(1, len(self.http.issues))

    def test_provider_observation_holds_no_controller_write_transaction(self):
        from agentic import jira_plan_state
        self.approval()
        original, active = jira_plan_state.controller_state, [0]
        @contextlib.contextmanager
        def tracked(*args, **kwargs):
            with original(*args, **kwargs) as db:
                active[0] += 1
                try:
                    yield db
                finally:
                    active[0] -= 1
        def observe(source, request):
            self.assertEqual(0, active[0], 'provider read must be outside controller transaction')
            return self.observe(source, request)
        with patch('agentic.jira_plan_state.controller_state', side_effect=tracked):
            result = verify_approval(self.root, request='request.json', approval='approval.json',
                plan='plan.json', spec='spec.md', review='review.json', config='config.json',
                now=NOW, provider_verifier=observe)
        self.assertEqual('VERIFIED', result['owner_authenticity'])
        self.assertEqual([], self.http.calls)

    def test_observation_drift_and_late_expiry_do_not_consume_authorization(self):
        from agentic.jira_plan_state import accepted_configuration, controller_state
        request, _ = self.approval()
        raw = (self.root / 'plan.json').read_bytes()
        def observe(source, request):
            (self.root / 'plan.json').write_bytes(raw + b'\n')
            return self.observe(source, request)
        try:
            with self.assertRaises(CommandError):
                verify_approval(self.root, request='request.json', approval='approval.json',
                    plan='plan.json', spec='spec.md', review='review.json', config='config.json',
                    now=NOW, provider_verifier=observe)
        finally:
            (self.root / 'plan.json').write_bytes(raw)
        with patch('agentic.canonical.now_text', side_effect=[NOW, NOW, commands.EXPIRES]):
            with self.assertRaisesRegex(CommandError, 'expired'):
                verify_approval(self.root, request='request.json', approval='approval.json',
                    plan='plan.json', spec='spec.md', review='review.json', config='config.json',
                    provider_verifier=self.observe)
        cfg, _, _ = accepted_configuration(self.root)
        with controller_state(self.root, cfg) as db:
            self.assertEqual((0,), db.execute('SELECT consumed FROM requests WHERE id=?',
                                              (request['request_id'],)).fetchone())
        self.assertEqual('VERIFIED', self.verify()['owner_authenticity'])
        self.assertEqual([], self.http.calls)

    def test_enabled_cli_dispatches_only_apply_through_injected_ports(self):
        from agentic.cli import main
        self.authorize()
        with patch('agentic.canonical.now_text', return_value=NOW), \
                patch('agentic.jira_plan_commands._apply_ports', return_value=self.ports) as loader, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = main(['--root', str(self.root), 'jira-plan', 'apply', '--plan', 'plan.json', '--approval', 'approval.json'])
        self.assertEqual(0, code)
        self.assertEqual('APPLIED', json.loads(output.getvalue())['status'])
        self.assertEqual(1, loader.call_count)
        self.assertTrue(self.http.posts)

    def test_changed_plan_spec_review_policy_or_retained_record_refuses(self):
        self.authorize()
        for path in ('plan.json', 'spec.md', 'review.json', 'approval.json'):
            original = (self.root / path).read_bytes()
            try:
                (self.root / path).write_bytes(original + b'\n')
                with self.subTest(path=path), self.assertRaises(CommandError):
                    self.deliver()
            finally:
                (self.root / path).write_bytes(original)
        self.accepted['merge_gate']['trusted_owner_ids'] = [8]
        with self.assertRaises(CommandError):
            self.deliver()
        self.assertEqual([], self.http.calls)

    def test_expiry_and_changed_bytes_rechecked_immediately_before_write(self):
        self.authorize()
        verified, config = load_verified_approval(self.root, plan='plan.json', approval='approval.json', now=NOW)
        self.assertIsNone(verified.recheck(self.plan, config,
            datetime.fromisoformat('2026-11-30T23:00:00+13:00')))
        original = self.http.respond
        current = [NOW]
        def respond(method, url, *, body):
            result = original(method, url, body=body)
            if method == 'GET' and '/board/5/sprint?' in url:
                current[0] = commands.EXPIRES
            return result
        self.http.respond = respond
        result = apply_plan(self.plan, verified, self.ports, config,
                            lambda: datetime.fromisoformat(current[0].replace('Z', '+00:00')))
        self.assertEqual('VALIDATION_REFUSED', result['stopped'][0]['outcome'])
        self.assertEqual([], self.http.posts)

    def test_cli_apply_registration_dispatch_and_disabled_provisional_output(self):
        from agentic.cli import main
        self.c['jira']['enabled'] = False
        self.write('config.json', self.c)
        self.plan = build_plan(self.p, self.s, self.c)
        self.write('plan.json', self.plan)
        self.write('mechanical.json', check_plan(self.p, self.s, self.c, self.plan, []))
        self.review.update(plan_sha256=self.sha('plan.json'), mechanical_sha256=self.sha('mechanical.json'))
        self.write('review.json', self.review)
        self.authorize()
        with patch('agentic.canonical.now_text', return_value=NOW), \
                patch('agentic.jira_plan_commands._apply_ports', side_effect=AssertionError('disabled transport')), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = main(['--root', str(self.root), 'jira-plan', 'apply', '--plan', 'plan.json', '--approval', 'approval.json'])
        self.assertEqual(0, code)
        result = json.loads(output.getvalue())
        self.assertEqual('LOCAL_PROVISIONAL', result['status'])
        self.assertEqual(self.plan, result['provisional_records'])
        self.assertEqual([], self.http.calls)

    @unittest.skipIf(os.name == 'nt', 'POSIX permissions do not apply on Windows')
    def test_retained_intents_and_ledger_are_created_0600(self):
        for mask in (0, 0o022):
            updates, created = set(), []
            old = os.umask(mask)
            original_open, original_replace = os.open, os.replace
            def observe_open(path, flags, *args, **kwargs):
                fd = original_open(path, flags, *args, **kwargs)
                if flags & os.O_CREAT and (Path(path).name.startswith('plan-write-') or Path(path).name == 'jira-plans.sqlite3'):
                    mode = stat.S_IMODE(os.fstat(fd).st_mode)
                    self.assertEqual(0o600, mode, Path(path).name)
                    created.append(Path(path))
                return fd
            def observe_replace(source, destination, *args, **kwargs):
                result = original_replace(source, destination, *args, **kwargs)
                path = Path(destination)
                if path.name.startswith('plan-write-'):
                    self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode), path.name)
                    updates.add(json.loads(path.read_bytes())['status'])
                return result
            try:
                for stopped in (False, True):
                    fixture = JoinTests()
                    try:
                        fixture.setUp()
                        with patch('os.open', side_effect=observe_open), patch('os.replace', side_effect=observe_replace):
                            fixture.authorize()
                            fixture.http.timeout = stopped
                            self.assertEqual('STOPPED' if stopped else 'APPLIED', fixture.deliver()['status'])
                    finally:
                        fixture.doCleanups()
                self.assertTrue(any(p.name == 'jira-plans.sqlite3' for p in created))
                self.assertTrue(any(p.name.startswith('plan-write-') for p in created))
                self.assertTrue({'CREATED', 'OBSERVED', 'STOPPED'} <= updates)
                for path in created:
                    if path.suffix != '.tmp':
                        self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode), path.name)
            finally:
                os.umask(old)



if __name__ == '__main__':
    unittest.main()
