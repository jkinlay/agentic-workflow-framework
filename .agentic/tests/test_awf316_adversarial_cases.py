"""Cross-slice accounting, forecast history and start-attribution adversaries."""
from copy import deepcopy
import json
import unittest

import source_only  # noqa: F401
from agentic import ValidationError
from agentic.reporting.usage_sections import attributed_report, render_json, render_text
from agentic.reporting.usage_contracts import validate_chain, validate_forecast, unknown_membership
from awf316_fixtures import SCOPE, START, member, prediction, attribution, estimate, run, ticket
from test_awf316_usage_metadata import sample
from test_awf316_usage_reports import fraction


def report(rows, tickets, attrs=(), forecasts=()):
    return attributed_report(rows, tickets, attrs, forecasts,
        project_id='p1', repository_id='repo', tenant_id='tenant')


class AdversarialCases(unittest.TestCase):
    def test_uneven_groups_use_entity_totals_and_unique_ticket_baselines(self):
        rows, tickets, attrs, forecasts = [], [], [], []
        for n, amount in enumerate((100, 200, 600), 1):
            key, epic = 'T-' + str(n), 'E-' + str(1 if n < 3 else 2)
            scope = dict(SCOPE, ticket_id=key, issue_id='issue-' + str(n), creation_id='create-' + str(n))
            member_at_start = member(epic_id=epic, sprint_id='S-' + str(n % 2),
                assignee=dict(status='KNOWN', person_id='opaque-' + str(n % 2),
                              display_name='Person ' + str(n % 2)))
            rows.append(run('r' + str(n), key, amount))
            tickets.append(ticket(key, epic))
            attrs.append(attribution('a' + str(n), 'r' + str(n), scope,
                                     membership=member_at_start))
            forecasts.append(prediction('f' + str(n), estimate('e' + str(n), scope),
                                       membership=member_at_start))
        result = report(rows, tickets, attrs, forecasts)
        for level, count in (('tickets', 3), ('epics', 2), ('persons', 2), ('sprints', 2), ('projects', 1)):
            with self.subTest(level=level):
                average = result['entity_averages'][level]
                self.assertEqual(count, average['entity_denominator'])
                self.assertEqual(fraction(900 // count), average['mean_tokens'])
                self.assertEqual(900, sum(group['usage']['actual_tokens'] for group in result[level]))
                self.assertEqual(3, sum(group['baseline_forecast']['first']['ticket_denominator']
                                        for group in result[level]))
                self.assertEqual(3, sum(group['baseline_forecast']['completed_comparison']['matched_count']
                                        for group in result[level]))
        self.assertEqual(fraction(450), result['entity_averages']['epics']['mean_tokens'])
        # Ticket means within E1/E2 are 150 and 600; averaging those is wrong.
        self.assertNotEqual(fraction(375), result['entity_averages']['epics']['mean_tokens'])

    def test_retries_do_not_multiply_baselines_or_replace_first_forecast(self):
        first = prediction()
        revised_estimate = estimate('estimate-later', time_value=4,
                                    made_at='2026-11-02T10:00:00Z', previous=[estimate()])
        latest = prediction('forecast-later', revised_estimate, made_at='2026-11-02T10:00:00Z',
                            previous=[first])
        before = deepcopy(first)
        result = report([run(), run('retry', actual=200)], [ticket()],
                        [attribution(), attribution('retry-attr', 'retry')], [first, latest, first])
        baseline = result['projects'][0]['baseline_forecast']
        self.assertEqual((100000, 200000, 1, 300),
            (baseline['first']['tokens'], baseline['current']['tokens'],
             baseline['first']['ticket_denominator'], result['projects'][0]['usage']['actual_tokens']))
        self.assertEqual(before, first)
        self.assertEqual(-99700, baseline['completed_comparison']['error_tokens'])
        forged = deepcopy(first)
        forged['basis'] = 'rewritten history'
        with self.assertRaises(ValidationError):
            validate_chain([forged, latest], validate_forecast)

    def test_training_cutoff_excludes_same_future_unknown_and_target_tickets(self):
        sources = [sample(n) for n in range(10)]
        future = sample(20, completed_at=START, actual_tokens=999999999)
        unknown = sample(21, actual_tokens=None)
        unfinished = sample(22, completed_at=None)
        target = sample(23)
        target['scope'] = dict(SCOPE)
        target['actual_tokens'] = 999999999
        baseline = prediction(samples=sources)
        result = prediction(samples=[*sources, future, unknown, unfinished, target])
        self.assertEqual(baseline, result)
        self.assertEqual(('MEASURED', 10, 209), (result['method'], result['sample_count'], result['tokens']))
        # Each history ticket appears once, even if its record is retried.
        self.assertEqual(result, prediction(samples=[*sources, sources[0]]))
        alias = dict(sources[0], sample_id='different-sample-same-ticket')
        with self.assertRaises(ValidationError):
            prediction(samples=[*sources, alias])

    def test_sprint_rollover_both_dst_changes_and_spanning_runs_count_once(self):
        starts = ('2026-03-29T00:30:00Z', '2026-03-29T02:30:00+01:00',
                  '2026-10-25T01:30:00+01:00', '2026-10-25T01:30:00Z')
        rows, attrs = [], []
        for n, start in enumerate(starts):
            row = run('dst-' + str(n), actual=100 * (n + 1))
            row.update(created_at=start, started_at=start, settled_at='2026-11-30T00:00:00Z')
            rows.append(row)
            attrs.append(attribution('dst-attr-' + str(n), row['run_id'],
                started_at=start, observed_at=start,
                membership=member(sprint_id='Sprint-before' if n % 2 == 0 else 'Sprint-after')))
        result = report(rows, [ticket()], attrs)
        by_sprint = {g['id']: g for g in result['sprints']}
        self.assertEqual((400, 600), (by_sprint['Sprint-before']['usage']['actual_tokens'],
                                     by_sprint['Sprint-after']['usage']['actual_tokens']))
        self.assertEqual(4, sum(g['usage']['run_denominator'] for g in result['sprints']))
        self.assertEqual(1000, result['projects'][0]['usage']['actual_tokens'])
        self.assertEqual('RUN_START_OBSERVATION', by_sprint['Sprint-after']['attribution_basis'])

    def test_unknown_membership_with_known_consumption_withholds_complete_means(self):
        result = report([run()], [ticket(epic=None)],
            [attribution(membership=unknown_membership())])
        for level in ('epics', 'persons', 'sprints'):
            with self.subTest(level=level):
                self.assertEqual(100, result[level][0]['usage']['actual_tokens'])
                self.assertIsNone(result['entity_averages'][level]['mean_tokens'])
                self.assertEqual(0, result['entity_averages'][level]['entity_denominator'])
                self.assertEqual(1, result['entity_averages'][level]['unknown_membership_bucket_count'])

    def test_unassigned_and_no_sprint_are_not_people_or_sprints(self):
        result = report([run()], [ticket()], [attribution(membership=member(
            assignee=dict(status='UNASSIGNED', person_id=None, display_name=None),
            sprint_status='NONE', sprint_id=None, sprint_plan_digest=None))])
        self.assertEqual('UNASSIGNED', result['persons'][0]['status'])
        self.assertEqual('NONE', result['sprints'][0]['status'])
        for level in ('persons', 'sprints'):
            self.assertEqual(0, result['entity_averages'][level]['entity_denominator'])
            self.assertIsNone(result['entity_averages'][level]['mean_tokens'])

    def test_duplicate_conflicting_rows_and_source_aliases_refuse(self):
        self.assertEqual(1, report([run(), run()], [ticket()])['duplicate_run_count'])
        for row in (run(actual=101), run(key='other'), run(role='specialist')):
            with self.subTest(row=row), self.assertRaises(ValidationError):
                report([run(), row], [ticket()])
        wrong = attribution()
        wrong['scope']['issue_id'] = 'different-issue'
        with self.assertRaises(ValidationError):
            report([run()], [ticket()], [wrong], [prediction()])

    def test_unfinished_cohorts_and_unknown_actuals_never_become_accuracy_pairs(self):
        for completed, actual in ((False, 100), (None, 100), (True, None)):
            result = report([run(actual=actual)], [ticket(completed=completed)],
                            [attribution()], [prediction()])
            for level in ('tickets', 'epics', 'sprints', 'persons', 'projects'):
                comparison = result[level][0]['baseline_forecast']['completed_comparison']
                self.assertEqual((0, 1), (comparison['matched_count'], comparison['excluded_count']))
                self.assertIsNone(comparison['relative_error'])
            if completed is False:
                self.assertIn('SPENT_VERSUS_FORECAST', render_text(result))

    def test_renderers_never_expose_private_account_ids_and_preserve_names(self):
        result = report([run()], [ticket()], [attribution()], [prediction()])
        for output in (render_text(result), render_json(result)):
            self.assertIn('Jira Display', output)
            for private in ('person-1', 'accountId', 'emailAddress', 'fixture-session', 'request'):
                self.assertNotIn(private, output)
        self.assertEqual(result, json.loads(render_json(result)))
