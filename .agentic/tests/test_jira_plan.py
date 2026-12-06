"""Offline AWF-319 proposal, scheduling and boundary regressions."""
import copy
import hashlib
import json
import importlib.util
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic.jira_plan import build_plan, check_plan, canonical_bytes, PlanError


def fixture():
    raw = (ROOT / '.agentic/examples/specification.md').read_bytes()
    config = {
        'jira': {'project_key': 'DEMO', 'scope': {'allow_entire_project': False,
            'selector_mode': 'all', 'included_epics': ['EPIC-1'],
            'labels_any': ['planned'], 'components_any': [],
            'additional_jql': '', 'ownership_required': True},
            'planning': {'team': 'Example team', 'sprint_length_working_days': 5,
                'capacity_working_days': 3, 'lane_capacity': 1,
                'start_date': '2026-11-27', 'sprint_goal': 'Demonstrate formatter',
                'labels': ['planned'], 'field_mapping': {
                    'team': 'customfield_10001', 'start_date': 'customfield_10002',
                    'story_points': 'customfield_10003'}}},
        'operating_calendar': {'timezone': 'Europe/London', 'work_mode': 'business_hours',
            'working_weekdays': [1, 2, 3, 4, 5], 'holidays': []},
        'execution': {'max_parallel_tickets': 2, 'max_lanes': 2,
            'risk_tiers': {'tier1_eligible_paths': ['tests/**'],
                'tier1_excluded_paths': [],
                'tier1_review': {'roles': ['critic'], 'findings': 'advisory'},
                'tier2_review': {'roles': ['critic', 'specialist'], 'findings': 'blocking'},
                'tier3_review': {'roles': ['critic', 'specialist'], 'findings': 'blocking',
                    'max_rounds': 3}}}}
    defaults = copy.deepcopy(config['jira']['planning'])
    tickets = []
    for i, days, deps in [(1, 2, []), (2, 2, ['PLAN-1']), (3, 1, [])]:
        tickets.append({'id': f'PLAN-{i}', 'epic': 'EPIC-1', 'project': 'DEMO',
            'summary': f'Implement formatter part {i}', 'acceptance_criteria': [
                {'text': 'returns the specified literal', 'requirements': ['REQ-001']}],
            'named_test': 'TEST-001', 'estimate': {'working_days': days,
                'assumptions': ['one engineer, no interruptions']},
            'story_points': 3, 'milestone': 'MILESTONE-1',
            'priority': 'Medium', 'risk_tier': 2, 'closure_standard': 'FULL',
            'dependencies': deps, 'files': [f'src/part{i}.py'],
            'components': ['COMP-001'], 'labels': ['planned']})
    proposal = {'format': 'awf-jira-plan-proposal-1',
        'source_specification_sha256': hashlib.sha256(raw).hexdigest(),
        'planning_defaults': defaults,
        'epics': [{'id': 'EPIC-1', 'project': 'DEMO', 'summary': 'Deliver formatter',
            'component': 'COMP-001', 'relative_size': 5, 'labels': ['planned']}],
        'tickets': tickets, 'milestones': [{'id': 'MILESTONE-1', 'sprint_index': 1,
            'demo_story_points': 1, 'demo_priority': 'High',
            'component': 'COMP-001', 'what_to_show': 'Run formatter end to end',
            'pass_checks': ['literal equals expected'], 'required_ticket_ids': ['PLAN-1']}]}
    return proposal, raw, config


class JiraPlanTests(unittest.TestCase):
    def setUp(self):
        self.proposal, self.spec, self.config = fixture()

    def build(self):
        return build_plan(self.proposal, self.spec, self.config)

    def test_coverage_gap(self):
        for ticket in self.proposal['tickets']:
            ticket['acceptance_criteria'][0]['requirements'] = ['REQ-999']
        with self.assertRaisesRegex(PlanError, 'J-01'):
            self.build()

    def test_points_and_relative_sizes_require_actual_integers(self):
        for inventory, field in (('epics', 'relative_size'), ('tickets', 'story_points'),
                                  ('milestones', 'demo_story_points')):
            with self.subTest(inventory=inventory, field=field):
                proposal = copy.deepcopy(self.proposal)
                proposal[inventory][0][field] = 1.0
                with self.assertRaisesRegex(PlanError, 'J-12'):
                    build_plan(proposal, self.spec, self.config)

    def test_declared_requirement_without_any_ticket(self):
        from agentic.specification_checks import fences
        text = self.spec.decode('utf-8')
        doc = fences(text)[0]['specification'][2]
        requirement = copy.deepcopy(doc['requirements'][0])
        requirement.update(id='REQ-002', anchor='second-requirement')
        doc['requirements'].append(requirement)
        trace = copy.deepcopy(doc['traceability'][0])
        trace['requirement'] = 'REQ-002'
        doc['traceability'].append(trace)
        begin = text.index('```awf-spec-json\n') + len('```awf-spec-json\n')
        end = text.index('\n```', begin)
        self.spec = (text[:begin] + json.dumps(doc, indent=2) + text[end:]
                     + '\n<a id="second-requirement"></a>\n').encode('utf-8')
        self.proposal['source_specification_sha256'] = hashlib.sha256(self.spec).hexdigest()
        with self.assertRaisesRegex(PlanError, 'uncovered specification requirement'):
            self.build()

    def test_ticket_without_requirement(self):
        self.proposal['tickets'][0]['acceptance_criteria'][0]['requirements'] = []
        with self.assertRaises(PlanError):
            self.build()

    def test_cycle(self):
        self.proposal['tickets'][0]['dependencies'] = ['PLAN-2']
        with self.assertRaisesRegex(PlanError, 'J-05'):
            self.build()

    def test_generator_order_follows_dependencies(self):
        self.proposal['tickets'][0]['files'] = ['.agentic/schemas/one.schema.json']
        self.proposal['tickets'][1]['files'] = ['.agentic/schemas/two.schema.json']
        for ticket in self.proposal['tickets'][:2]:
            ticket['risk_tier'] = 3
        self.proposal['tickets'][0]['dependencies'] = ['PLAN-2']
        self.proposal['tickets'][1]['dependencies'] = []
        self.proposal['milestones'][0]['required_ticket_ids'] = ['PLAN-2']
        plan = self.build()
        self.assertEqual(['PLAN-2', 'PLAN-1'], plan['critical_path'])

    def test_exact_files_can_supply_scope_without_components(self):
        self.proposal['tickets'][0]['components'] = []
        self.assertEqual(['src/part1.py'], self.build()['tickets'][0]['files'])
        self.proposal['tickets'][0]['files'] = []
        with self.assertRaises(PlanError):
            self.build()

    def test_missing_dependency_is_refused(self):
        self.proposal['tickets'][0]['dependencies'] = ['PLAN-99']
        with self.assertRaisesRegex(PlanError, 'J-05'):
            self.build()

    def test_selected_tickets_finish_inside_next_sprint(self):
        self.proposal['tickets'][1]['estimate']['working_days'] = 5
        self.proposal['milestones'][0]['sprint_index'] = 2
        # A dependent on the critical path uses the sole lane first. A later
        # ready ticket must not be assigned with a due date outside this Sprint.
        plan = self.build()
        by_id = {t['id']: t for t in plan['tickets']}
        self.assertTrue(all(by_id[k]['due_date'] <= plan['next_sprint']['end_date']
                            for k in plan['next_sprint']['ticket_ids']))

    def test_later_milestone_sprint_end_and_premature_demo(self):
        self.proposal['milestones'][0]['sprint_index'] = 2
        self.assertEqual('2026-12-10', self.build()['milestones'][0]['release_date'])
        self.proposal['tickets'][1]['estimate']['working_days'] = 5
        self.proposal['milestones'][0]['sprint_index'] = 1
        self.proposal['milestones'][0]['required_ticket_ids'] = ['PLAN-2']
        with self.assertRaisesRegex(PlanError, 'J-06'):
            self.build()

    def test_capacity_weekend_path_epic_and_milestone_dates(self):
        plan = self.build()
        self.assertEqual(['PLAN-1', 'PLAN-2'], plan['critical_path'])
        tickets = {t['id']: t for t in plan['tickets']}
        self.assertEqual(('2026-11-27', '2026-11-30'),
                         (tickets['PLAN-1']['start_date'], tickets['PLAN-1']['due_date']))
        self.assertEqual(('2026-12-01', '2026-12-02'),
                         (tickets['PLAN-2']['start_date'], tickets['PLAN-2']['due_date']))
        self.assertEqual('2026-12-03', tickets['PLAN-3']['start_date'])
        self.assertEqual(('2026-11-27', '2026-12-03'),
                         (plan['epics'][0]['start_date'], plan['epics'][0]['due_date']))
        self.assertEqual(['PLAN-1', 'PLAN-3'], plan['next_sprint']['ticket_ids'])
        self.assertEqual('2026-12-03', plan['milestones'][0]['release_date'])
        self.assertEqual('High', tickets['PLAN-1']['priority'])
        self.assertEqual('Medium', tickets['PLAN-3']['priority'])

    def test_capacity_skips_unfitting_ticket_and_blocked_tickets(self):
        self.proposal['milestones'][0]['required_ticket_ids'] = ['PLAN-3']
        self.config['jira']['planning']['capacity_working_days'] = 1
        self.proposal['planning_defaults']['capacity_working_days'] = 1
        self.assertEqual(['PLAN-3'], self.build()['next_sprint']['ticket_ids'])

    def test_determinism_and_inputs_unchanged(self):
        before = copy.deepcopy((self.proposal, self.config))
        a, b = self.build(), self.build()
        self.assertEqual(canonical_bytes(a), canonical_bytes(b))
        digest = a.pop('plan_sha256')
        self.assertEqual(hashlib.sha256(canonical_bytes(a)).hexdigest(), digest)
        self.assertEqual(before, (self.proposal, self.config))

    def test_missing_team(self):
        self.config['jira']['planning']['team'] = None
        with self.assertRaisesRegex(PlanError, 'team'):
            self.build()

    def test_placeholder_team_is_unconfigured(self):
        self.config['jira']['planning']['team'] = 'UNFILLED'
        self.proposal['planning_defaults']['team'] = 'UNFILLED'
        with self.assertRaisesRegex(PlanError, 'team'):
            self.build()

    def test_shared_contract_catalogue_loads_proposal(self):
        from agentic.contracts import Contracts
        contracts = Contracts(ROOT / '.agentic/schemas')
        self.assertEqual(self.proposal, contracts.validate('jira-plan-proposal', self.proposal))

    def test_duplicate_summary_and_supplied_snapshot(self):
        plan = self.build()
        report = check_plan(self.proposal, self.spec, self.config, plan,
                            [{'summary': '  IMPLEMENT   formatter part 1  '}])
        self.assertEqual('FAIL', report['checks']['BOUNDARY']['status'])
        self.assertFalse(report['execution_authority'])

    def test_out_of_project_epic_and_label(self):
        for field, value in [('project', 'OTHER'), ('epic', 'EPIC-9'), ('labels', ['other'])]:
            with self.subTest(field=field):
                p = copy.deepcopy(self.proposal)
                p['tickets'][0][field] = value
                with self.assertRaisesRegex(PlanError, 'BOUNDARY'):
                    build_plan(p, self.spec, self.config)

    def test_checker_recomputes_and_detects_tamper(self):
        self.proposal['tickets'][2]['dependencies'] = ['PLAN-2']
        plan = self.build()
        self.assertTrue(all(v['status'] == 'PASS' for v in check_plan(
            self.proposal, self.spec, self.config, plan, [])['checks'].values()))
        plan['tickets'][0]['due_date'] = '2027-01-01'
        report = check_plan(self.proposal, self.spec, self.config, plan, [])
        self.assertEqual('FAIL', report['checks']['J-06']['status'])

    def test_holiday_and_two_lanes(self):
        self.config['operating_calendar']['holidays'] = ['2026-11-30']
        self.config['jira']['planning']['lane_capacity'] = 2
        self.proposal['planning_defaults']['lane_capacity'] = 2
        plan = self.build()
        self.assertEqual('2026-12-01', plan['tickets'][0]['due_date'])
        self.assertEqual('2026-11-27', plan['tickets'][2]['start_date'])

    def test_overlap_flag_and_risk_policy(self):
        self.proposal['tickets'][2]['files'] = ['src/part1.py']
        self.assertIn(['PLAN-1', 'PLAN-3'], self.build()['overlap_warnings'])
        self.proposal['tickets'][0]['risk_tier'] = 1
        with self.assertRaisesRegex(PlanError, 'J-09'):
            self.build()

    def test_foreign_source_and_unknown_fields(self):
        self.proposal['source_specification_sha256'] = '0' * 64
        with self.assertRaisesRegex(PlanError, 'J-01'):
            self.build()
        self.proposal['source_specification_sha256'] = hashlib.sha256(self.spec).hexdigest()
        self.proposal['execution_authority'] = True
        with self.assertRaises(PlanError):
            self.build()

    def test_configured_broker_capacity_and_fractional_estimate(self):
        self.config['execution']['host_broker'] = {'enabled': True, 'max_workers': 1}
        self.config['jira']['planning']['lane_capacity'] = 2
        self.proposal['planning_defaults']['lane_capacity'] = 2
        self.proposal['tickets'][0]['estimate']['working_days'] = 1.5
        plan = self.build()
        self.assertEqual(1, plan['effective_lane_capacity'])
        self.assertEqual('2026-11-30', plan['tickets'][0]['due_date'])
        self.assertEqual('2026-11-30', plan['tickets'][1]['start_date'])

    def test_decimal_estimates_do_not_use_binary_multiple_rounding(self):
        self.proposal['tickets'][0]['estimate']['working_days'] = 0.29
        self.assertEqual('2026-11-27', self.build()['tickets'][0]['due_date'])
        self.proposal['tickets'][0]['estimate']['working_days'] = 0.001
        with self.assertRaisesRegex(PlanError, 'centiday precision'):
            self.build()

    def test_named_test_and_milestone_references(self):
        self.proposal['tickets'][0]['named_test'] = 'TEST-999'
        with self.assertRaisesRegex(PlanError, 'J-01'):
            self.build()
        self.proposal['tickets'][0]['named_test'] = 'TEST-001'
        self.proposal['milestones'][0]['required_ticket_ids'] = ['PLAN-99']
        with self.assertRaises(PlanError):
            self.build()

    def test_mandatory_tier_floor_and_protected_paths(self):
        self.proposal['tickets'][0]['files'] = ['.github/workflows/check.yml']
        with self.assertRaisesRegex(PlanError, 'J-09'):
            self.build()

    def test_demo_story_duplicates_are_in_boundary(self):
        plan = self.build()
        report = check_plan(self.proposal, self.spec, self.config, plan,
            [{'summary': plan['milestones'][0]['demo_story']['summary']}])
        self.assertEqual('FAIL', report['checks']['BOUNDARY']['status'])

    def test_standalone_checker_reads_only_explicit_inputs(self):
        self.proposal['tickets'][2]['dependencies'] = ['PLAN-2']
        plan = self.build()
        root = Path(tempfile.gettempdir()) / ('awf319-check-' + uuid.uuid4().hex)
        root.mkdir()
        values = {'proposal.json': canonical_bytes(self.proposal), 'spec.md': self.spec,
                  'config.json': canonical_bytes(self.config), 'plan.json': canonical_bytes(plan),
                  'existing.json': b'[]'}
        for name, raw in values.items():
            (root / name).write_bytes(raw)
        module_spec = importlib.util.spec_from_file_location('check_jira_plan',
            ROOT / '.agentic/scripts/check_jira_plan.py')
        checker = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(checker)
        args = ['--root', str(root)]
        for flag, name in [('proposal', 'proposal.json'), ('spec', 'spec.md'),
                           ('config', 'config.json'), ('plan', 'plan.json'),
                           ('existing', 'existing.json')]:
            args.extend(['--' + flag, name])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = checker.main(args)
        self.assertEqual(0, code)
        self.assertFalse(json.loads(out.getvalue())['execution_authority'])
        self.assertEqual(values, {n: (root / n).read_bytes() for n in values})
        args[-1] = '../escape.json'
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(2, checker.main(args))


class AdvisoryBuilderTests(unittest.TestCase):
    def setUp(self):
        self.p, self.s, self.c = fixture()

    def test_order_independent_complete_output(self):
        self.p['epics'].append({**self.p['epics'][0], 'id': 'EPIC-2', 'summary': 'Second Epic'})
        self.p['tickets'][2]['epic'] = 'EPIC-2'
        self.p['tickets'][2]['dependencies'] = ['PLAN-1', 'PLAN-2']
        self.p['milestones'].append({**self.p['milestones'][0], 'id': 'MILESTONE-2',
                                    'sprint_index': 2})
        self.c['operating_calendar']['holidays'] = ['2026-12-25', '2026-12-24']
        a = build_plan(self.p, self.s, self.c)
        for key in ('epics', 'tickets', 'milestones'):
            self.p[key].reverse()
        for ticket in self.p['tickets']:
            ticket['dependencies'].reverse()
        for key in ('holidays', 'working_weekdays'):
            self.c['operating_calendar'][key].reverse()
        self.assertEqual(canonical_bytes(a), canonical_bytes(build_plan(self.p, self.s, self.c)))

    def test_milestone_requires_actual_sprint_selection(self):
        self.p['milestones'][0]['required_ticket_ids'] = ['PLAN-2']
        with self.assertRaisesRegex(PlanError, 'Sprint selection'):
            build_plan(self.p, self.s, self.c)
        self.p['milestones'][0]['sprint_index'] = 2
        plan = build_plan(self.p, self.s, self.c)
        self.assertEqual(2, plan['milestones'][0]['demo_story']['sprint_index'])

    def test_new_epic_uses_project_team_label_scope(self):
        self.c['jira']['scope']['included_epics'] = ['DEMO-12']
        self.assertEqual('EPIC-1', build_plan(self.p, self.s, self.c)['epics'][0]['id'])
        self.p['epics'][0]['labels'] = ['foreign']
        with self.assertRaisesRegex(PlanError, 'BOUNDARY'):
            build_plan(self.p, self.s, self.c)

    def test_existing_epic_reference_is_scoped(self):
        self.c['jira']['scope']['included_epics'] = ['DEMO-12']
        self.p['epics'][0]['existing_epic_key'] = 'DEMO-13'
        with self.assertRaisesRegex(PlanError, 'existing Epic'):
            build_plan(self.p, self.s, self.c)
        self.p['epics'][0]['existing_epic_key'] = 'DEMO-12'
        self.assertEqual('DEMO-12', build_plan(self.p, self.s, self.c)['epics'][0]['existing_epic_key'])

    def test_checker_invalid_shapes_and_unreadable_input(self):
        root = Path(tempfile.gettempdir()) / ('awf319-invalid-' + uuid.uuid4().hex)
        root.mkdir()
        values = {'proposal.json': canonical_bytes(self.p), 'spec.md': self.s,
                  'config.json': canonical_bytes(self.c), 'plan.json': b'[]', 'existing.json': b'[]'}
        for name, raw in values.items():
            (root / name).write_bytes(raw)
        spec = importlib.util.spec_from_file_location('advisory_checker',
            ROOT / '.agentic/scripts/check_jira_plan.py')
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        args = ['--root', str(root)]
        for flag in ('proposal', 'spec', 'config', 'plan', 'existing'):
            args.extend(['--' + flag, 'spec.md' if flag == 'spec' else flag + '.json'])
        for plan, existing in [(b'[]', b'[]'), (b'null', b'[]'),
                               (canonical_bytes(build_plan(self.p, self.s, self.c)), b'{}'),
                               (canonical_bytes(build_plan(self.p, self.s, self.c)), b'[{"key":"DEMO-1"}]')]:
            (root / 'plan.json').write_bytes(plan)
            (root / 'existing.json').write_bytes(existing)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(2, checker.main(args))
            self.assertIn('invalid or unavailable', out.getvalue())
            if plan in (b'[]', b'null'):
                self.assertIn('plan must be an object', out.getvalue())
        args[-1] = 'absent.json'
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(2, checker.main(args))
        self.assertIn('input file is unreadable or unavailable', out.getvalue())


    def test_reviewer_self_dependency_probe(self):
        self.p['tickets'][0]['dependencies'] = ['PLAN-1']
        with self.assertRaisesRegex(PlanError, 'cycle'):
            build_plan(self.p, self.s, self.c)


if __name__ == '__main__':
    unittest.main()
