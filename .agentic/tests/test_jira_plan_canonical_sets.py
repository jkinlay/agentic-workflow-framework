"""M1: unordered proposal inventories cannot change sealed work identity."""
import copy
import hashlib
import json
import unittest

from test_jira_plan import fixture, ROOT
from agentic.jira_plan import build_plan, check_plan, PlanError
from agentic.specification_checks import fences


class CanonicalSetTests(unittest.TestCase):
    def setUp(self):
        self.p, self.s, self.c = fixture()
        # The reviewer's dependency chain makes the mechanical check PASS.
        self.p['tickets'][2]['dependencies'] = ['PLAN-2']

    def assert_permutation(self, values):
        before = copy.deepcopy((self.p, self.c))
        first = build_plan(self.p, self.s, self.c)
        self.assertEqual(before, (self.p, self.c))
        report = check_plan(self.p, self.s, self.c, first, [])
        self.assertEqual('PASS', report['status'])
        values.reverse()
        second = build_plan(self.p, self.s, self.c)
        self.assertEqual(first['proposal_sha256'], second['proposal_sha256'])
        self.assertEqual(first['plan_sha256'], second['plan_sha256'])
        self.assertEqual(first, second)
        self.assertEqual(report, check_plan(self.p, self.s, self.c, second, []))
        # A seal computed from either permutation also checks against the other.
        self.assertEqual(report, check_plan(self.p, self.s, self.c, first, []))

    def test_reviewer_file_inventory_reproduction(self):
        self.p['tickets'][0]['files'] = ['src/alpha.py', 'src/beta.py']
        self.assert_permutation(self.p['tickets'][0]['files'])

    def test_ticket_requirement_citations(self):
        text = self.s.decode('utf-8')
        doc = fences(text)[0]['specification'][2]
        doc['requirements'].append({**doc['requirements'][0],
                                    'id': 'REQ-002', 'anchor': 'REQ-002'})
        begin = text.index('```awf-spec-json\n') + len('```awf-spec-json\n')
        end = text.index('\n```', begin)
        self.s = (text[:begin] + json.dumps(doc) + text[end:]).encode('utf-8')
        self.p['source_specification_sha256'] = hashlib.sha256(self.s).hexdigest()
        values = self.p['tickets'][0]['acceptance_criteria'][0]['requirements']
        values.append('REQ-002')
        self.assert_permutation(values)

    def test_ticket_components(self):
        text = self.s.decode('utf-8')
        doc = fences(text)[0]['specification'][2]
        doc['components'].append({**doc['components'][0],
                                  'id': 'COMP-002', 'anchor': 'COMP-002'})
        begin = text.index('```awf-spec-json\n') + len('```awf-spec-json\n')
        end = text.index('\n```', begin)
        self.s = (text[:begin] + json.dumps(doc) + text[end:]).encode('utf-8')
        self.p['source_specification_sha256'] = hashlib.sha256(self.s).hexdigest()
        values = self.p['tickets'][0]['components']
        values.append('COMP-002')
        self.assert_permutation(values)

    def test_ticket_labels(self):
        values = self.p['tickets'][0]['labels']
        values.append('another-label')
        self.assert_permutation(values)

    def test_epic_labels(self):
        values = self.p['epics'][0]['labels']
        values.append('another-label')
        self.assert_permutation(values)

    def test_planning_default_labels(self):
        self.c['jira']['planning']['labels'] = ['z-label', 'planned']
        values = self.p['planning_defaults']['labels']
        values.insert(0, 'z-label')
        self.assert_permutation(values)

    def test_estimate_assumptions(self):
        values = self.p['tickets'][0]['estimate']['assumptions']
        values.append('existing test harness available')
        self.assert_permutation(values)

    def test_milestone_pass_checks(self):
        values = self.p['milestones'][0]['pass_checks']
        values.append('process exits successfully')
        self.assert_permutation(values)

    def test_milestone_required_tickets(self):
        self.p['milestones'][0]['sprint_index'] = 2
        values = self.p['milestones'][0]['required_ticket_ids']
        values.append('PLAN-2')
        self.assert_permutation(values)

    def test_ticket_dependencies(self):
        values = self.p['tickets'][2]['dependencies']
        values.append('PLAN-1')
        self.assert_permutation(values)

    def test_ticket_inventory_and_epic_membership(self):
        self.p['epics'].append({**self.p['epics'][0], 'id': 'EPIC-2',
                                'summary': 'Deliver second component'})
        self.p['tickets'][2]['epic'] = 'EPIC-2'
        self.assert_permutation(self.p['tickets'])

    def test_epic_inventory(self):
        self.p['epics'].append({**self.p['epics'][0], 'id': 'EPIC-2',
                                'summary': 'Deliver second component'})
        self.p['tickets'][2]['epic'] = 'EPIC-2'
        self.assert_permutation(self.p['epics'])

    def test_milestone_inventory(self):
        self.p['milestones'].append({**self.p['milestones'][0],
            'id': 'MILESTONE-2', 'sprint_index': 2,
            'what_to_show': 'Run the second demonstration'})
        self.assert_permutation(self.p['milestones'])

    def test_calendar_weekdays(self):
        self.assert_permutation(self.c['operating_calendar']['working_weekdays'])

    def test_calendar_holidays(self):
        self.c['operating_calendar']['holidays'] = ['2026-12-24', '2026-12-25']
        self.assert_permutation(self.c['operating_calendar']['holidays'])

    def test_every_proposal_set_rejects_duplicates(self):
        # Audit every uniqueItems array in the closed proposal schema, rather
        # than letting a new set field silently escape the duplicate probe.
        schema = json.loads((ROOT / '.agentic/schemas/jira-plan-proposal.schema.json').read_bytes())
        found = set()

        def visit(rule, value, path):
            if rule.get('type') == 'object':
                for key, child in rule['properties'].items():
                    if key in value:
                        visit(child, value[key], path + (key,))
            elif rule.get('type') == 'array':
                if rule.get('uniqueItems'):
                    found.add('.'.join(str(x) for x in path if not isinstance(x, int)))
                    probe = copy.deepcopy(self.p)
                    target = probe
                    for key in path:
                        target = target[key]
                    if not target:
                        target.append('PLAN-1')
                    target.append(copy.deepcopy(target[0]))
                    with self.subTest(path=path), self.assertRaises(PlanError):
                        build_plan(probe, self.s, self.c)
                for i, item in enumerate(value):
                    visit(rule['items'], item, path + (i,))

        visit(schema, self.p, ())
        self.assertEqual({'planning_defaults.labels', 'epics.labels',
            'tickets.acceptance_criteria.requirements', 'tickets.estimate.assumptions',
            'tickets.dependencies', 'tickets.files', 'tickets.components',
            'tickets.labels', 'milestones.pass_checks', 'milestones.required_ticket_ids'}, found)

    def test_identifier_inventory_duplicates_are_refused(self):
        for name in ('epics', 'tickets', 'milestones'):
            with self.subTest(name=name):
                probe = copy.deepcopy(self.p)
                duplicate = copy.deepcopy(probe[name][0])
                # Refuse duplicate identity even if its other fields differ.
                duplicate['summary' if name != 'milestones' else 'what_to_show'] += ' changed'
                probe[name].append(duplicate)
                with self.assertRaisesRegex(PlanError, 'duplicate identifiers'):
                    build_plan(probe, self.s, self.c)

    def test_calendar_duplicates_are_refused(self):
        for name, value in (('working_weekdays', 1), ('holidays', '2026-12-25')):
            with self.subTest(name=name):
                config = copy.deepcopy(self.c)
                config['operating_calendar'][name] = [value, value]
                with self.assertRaises(PlanError):
                    build_plan(self.p, self.s, config)

    def test_configured_labels_reject_duplicates_without_repair(self):
        self.c['jira']['planning']['labels'] = ['planned', 'planned']
        with self.assertRaisesRegex(PlanError, 'unique planning labels'):
            build_plan(self.p, self.s, self.c)

    def test_configuration_identity_is_retained(self):
        self.c['jira']['planning']['labels'] = ['z-label', 'planned']
        self.p['planning_defaults']['labels'] = ['planned', 'z-label']
        plan = build_plan(self.p, self.s, self.c)
        from agentic.jira_plan import digest
        self.assertEqual(digest(self.c), plan['configuration_sha256'])
        self.assertEqual(['planned', 'z-label'], plan['planning_defaults']['labels'])
        self.assertEqual(['planned', 'z-label'], plan['milestones'][0]['demo_story']['labels'])

    def test_acceptance_criteria_keep_display_order(self):
        criteria = self.p['tickets'][0]['acceptance_criteria']
        criteria.append({'text': 'then verify the exit status', 'requirements': ['REQ-001']})
        first = build_plan(self.p, self.s, self.c)
        self.assertEqual(criteria, first['tickets'][0]['acceptance_criteria'])
        criteria.reverse()
        second = build_plan(self.p, self.s, self.c)
        self.assertEqual(criteria, second['tickets'][0]['acceptance_criteria'])
        self.assertNotEqual(first['proposal_sha256'], second['proposal_sha256'])
        self.assertNotEqual(first['plan_sha256'], second['plan_sha256'])


if __name__ == '__main__':
    unittest.main()
