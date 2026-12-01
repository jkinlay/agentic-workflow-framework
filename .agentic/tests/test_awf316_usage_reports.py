"""AWF-316 pure snapshot reports; fixture enrollment is not live evidence."""
from copy import deepcopy
import json
import sqlite3
import unittest

import source_only  # noqa: F401
from agentic import ValidationError
from agentic.reporting.usage import usage_report, render_json, render_text


def ticket(key='T-1', epic='E-1', completed=True):
    return dict(ticket_id=key, epic_id=epic, completed=completed)


def run(identity='r1', key='T-1', actual=100, reserved=1000, status='settled', role='worker'):
    binding = dict(project_id='p1', ticket_id=key, run_id=identity,
                   session_id='fixture-session', dispatch_id='fixture-dispatch', role=role)
    return dict(run_id=identity, project_id='p1', ticket_id=key, role=role,
                agent_id='fixture-session', status=status, actual_tokens=actual,
                reserved_tokens=reserved, request=json.dumps(dict(
                    _budgeting=dict(accounting_enabled=True, attributable=True),
                    _budget_binding=binding)))


def forecast(key='T-1', tokens=80):
    return dict(ticket_id=key, tokens=tokens)


def report(rows=(), tickets=None, forecasts=(), **kwargs):
    return usage_report(rows, [ticket()] if tickets is None else tickets, forecasts,
                        project_id='p1', **kwargs)


def fraction(numerator, denominator=1):
    return dict(numerator=numerator, denominator=denominator)


class UsageReportsTests(unittest.TestCase):
    def test_unknown_epic_is_unattributed_and_never_an_entity(self):
        for actual in (200, None, 0):
            with self.subTest(actual=actual):
                value = report([run(actual=100), run('r2', 'T-2', actual)],
                               [ticket(), ticket('T-2', None)])
                average = value['entity_averages']['epics']
                self.assertIsNone(average['mean_tokens'])
                self.assertEqual((1, 1, 0), (average['entity_denominator'],
                    average['known_entity_count'], average['unknown_entity_count']))
                self.assertEqual(fraction(100), average['known_entity_mean_tokens'])
                self.assertIsNone(average['unknown_membership_entity_count'])
                unknown = next(g for g in value['epics'] if g['id'] is None)
                self.assertEqual(actual, unknown['usage']['actual_tokens'])
                self.assertIn('Unattributed (unknown Epic)', render_text(value))
                self.assertIn('identified entities only', render_text(value))
                self.assertEqual(value, json.loads(render_json(value)))

    def test_unknown_epic_without_runs_still_withholds_complete_average(self):
        value = report([run()], [ticket(), ticket('T-2', None)])
        self.assertIsNone(value['entity_averages']['epics']['mean_tokens'])
        self.assertEqual(1, value['entity_averages']['epics']['entity_denominator'])

    def test_actuals_only_open_reservations_are_separate(self):
        value = report([run(), run('r2', actual=None, reserved=9000, status='reserved')])
        usage = value['projects'][0]['usage']
        self.assertIsNone(usage['actual_tokens'])
        self.assertEqual(100, usage['known_subtotal'])
        self.assertEqual(dict(run_count=1, known_run_count=1, unknown_run_count=0,
                              known_subtotal=9000, tokens=9000), usage['open_reservations'])
        self.assertEqual(1, usage['unknown_run_count'])
        self.assertIsNone(usage['mean_tokens_per_run'])

    def test_closed_unknown_never_uses_its_reservation(self):
        value = report([run(actual=None, reserved=9000, status='reconciled')])
        usage = value['tickets'][0]['usage']
        self.assertIsNone(usage['actual_tokens'])
        self.assertIsNone(usage['known_subtotal'])
        self.assertEqual(0, usage['open_reservations']['run_count'])
        self.assertEqual(['r1'], usage['unknown_run_ids'])

    def test_unknown_reservation_marker_is_not_zero(self):
        row = run(actual=None, reserved=0, status='reserved')
        request = json.loads(row['request'])
        request['_reservation_unknown'] = True
        row['request'] = json.dumps(request)
        usage = report([row])['tickets'][0]['usage']
        self.assertEqual(1, usage['open_reservations']['unknown_run_count'])
        self.assertIsNone(usage['open_reservations']['tokens'])
        self.assertIsNone(usage['open_reservations']['known_subtotal'])

    def test_proven_zero_and_unobserved_ticket_differ(self):
        value = report([run(actual=0)], [ticket(), ticket('T-2')])
        zero, absent = value['tickets']
        self.assertEqual(0, zero['usage']['actual_tokens'])
        self.assertEqual(fraction(0), zero['usage']['mean_tokens_per_run'])
        self.assertIsNone(absent['usage']['actual_tokens'])
        self.assertIsNone(absent['usage']['known_subtotal'])
        self.assertEqual('NO_ENROLLED_RUNS', absent['usage']['reason'])
        self.assertIsNone(value['projects'][0]['usage']['actual_tokens'])

    def test_empty_scope_has_no_measured_zero_or_average(self):
        value = report(tickets=[])
        self.assertEqual([], value['tickets'])
        self.assertIsNone(value['projects'][0]['usage']['actual_tokens'])
        self.assertIsNone(value['entity_averages']['tickets']['mean_tokens'])
        self.assertEqual(0, value['entity_averages']['tickets']['entity_denominator'])

    def test_ticket_epic_project_totals_and_denominators(self):
        rows = [run(actual=10), run('r2', actual=20), run('r3', 'T-2', 90),
                run('r4', 'T-3', 180)]
        value = report(rows, [ticket(), ticket('T-2'), ticket('T-3', 'E-2')])
        self.assertEqual([30, 90, 180], [t['usage']['actual_tokens'] for t in value['tickets']])
        self.assertEqual([120, 180], [e['usage']['actual_tokens'] for e in value['epics']])
        project = value['projects'][0]['usage']
        self.assertEqual(300, project['actual_tokens'])
        self.assertEqual(4, project['run_denominator'])
        self.assertEqual(fraction(75), project['mean_tokens_per_run'])
        self.assertEqual(3, project['ticket_denominator'])
        self.assertEqual(fraction(100), project['mean_tokens_per_ticket'])
        self.assertEqual(fraction(100), value['entity_averages']['tickets']['mean_tokens'])
        self.assertEqual(fraction(150), value['entity_averages']['epics']['mean_tokens'])
        self.assertEqual(fraction(300), value['entity_averages']['projects']['mean_tokens'])

    def test_partial_entity_mean_is_explicit_and_not_complete_mean(self):
        value = report([run(actual=10)], [ticket(), ticket('T-2')])
        mean = value['entity_averages']['tickets']
        self.assertIsNone(mean['mean_tokens'])
        self.assertEqual(fraction(10), mean['known_entity_mean_tokens'])
        self.assertEqual((2, 1, 1), (mean['entity_denominator'], mean['known_entity_count'],
                                         mean['unknown_entity_count']))

    def test_real_retry_and_failure_count_duplicate_reads_do_not(self):
        first = run(actual=10)
        retry = run('retry', actual=25, status='quarantined')
        value = report([first, deepcopy(first), retry])
        self.assertEqual(35, value['tickets'][0]['usage']['actual_tokens'])
        self.assertEqual(2, value['tickets'][0]['usage']['run_denominator'])
        self.assertEqual(1, value['duplicate_run_count'])

    def test_conflicting_duplicate_run_is_refused_even_if_excluded(self):
        for role in ('worker', 'controller'):
            with self.subTest(role=role), self.assertRaisesRegex(ValidationError, 'USAGE_RUN_CONFLICT'):
                report([run(role=role), run(actual=101, role=role)])

    def test_only_enrolled_accounting_rows_enter_population(self):
        rows = [run(), run('controller', role='controller'), run('independent', role='independent')]
        legacy = run('legacy')
        legacy['request'] = '{}'
        off = run('off')
        request = json.loads(off['request'])
        request['_budgeting']['accounting_enabled'] = False
        off['request'] = json.dumps(request)
        rows.extend([legacy, off])
        value = report(rows)
        self.assertEqual(100, value['projects'][0]['usage']['actual_tokens'])
        self.assertEqual(4, value['excluded_run_count'])

    def test_malformed_enrollment_is_excluded_not_authenticated_by_shape(self):
        row = run()
        request = json.loads(row['request'])
        request['_budget_binding'].pop('dispatch_id')
        row['request'] = json.dumps(request)
        value = report([row])
        self.assertEqual(1, value['excluded_run_count'])
        self.assertIsNone(value['projects'][0]['usage']['actual_tokens'])

    def test_binding_mismatch_and_cross_project_rows_refuse(self):
        for field in ('project_id', 'ticket_id', 'run_id', 'role', 'session_id'):
            row = run()
            request = json.loads(row['request'])
            request['_budget_binding'][field] = 'other' if field != 'role' else 'critic'
            row['request'] = json.dumps(request)
            with self.subTest(field=field), self.assertRaises(ValidationError):
                report([row])
        row = run()
        row['project_id'] = 'other'
        with self.assertRaisesRegex(ValidationError, 'USAGE_PROJECT_MISMATCH'):
            report([row])

    def test_invalid_tokens_boolean_negative_float_refuse(self):
        for field in ('actual_tokens', 'reserved_tokens'):
            for bad in (True, -1, 1.5, '100'):
                row = run()
                row[field] = bad
                with self.subTest(field=field, bad=bad), self.assertRaises(ValidationError):
                    report([row])

    def test_unknown_epic_and_completion_are_explicit_cohorts(self):
        value = report([run(), run('r2', 'T-2', 20), run('r3', 'T-3', 30)],
                       [ticket(completed=True), ticket('T-2', None, False),
                        ticket('T-3', None, None)])
        self.assertEqual([None, 'E-1'], [e['id'] for e in value['epics']])
        self.assertEqual(50, value['epics'][0]['usage']['actual_tokens'])
        cohorts = value['projects'][0]['cohorts']
        self.assertEqual(100, cohorts['completed']['actual_tokens'])
        self.assertEqual(20, cohorts['in_progress']['actual_tokens'])
        self.assertEqual(30, cohorts['unknown']['actual_tokens'])

    def test_forecast_signed_error_absolute_error_and_weighted_percentage(self):
        value = report([run(actual=120), run('r2', 'T-2', 60)],
                       [ticket(), ticket('T-2')], [forecast(tokens=100), forecast('T-2', 100)])
        comparison = value['tickets'][0]['forecast']
        self.assertEqual((20, fraction(1, 5)), (comparison['error_tokens'], comparison['relative_error']))
        aggregate = value['projects'][0]['forecast_comparison']
        self.assertEqual((2, 2, 0), (aggregate['ticket_denominator'], aggregate['matched_count'],
                                         aggregate['excluded_count']))
        self.assertEqual(fraction(100), aggregate['mean_forecast_tokens'])
        self.assertEqual(fraction(90), aggregate['mean_actual_tokens'])
        self.assertEqual(fraction(-10), aggregate['mean_error_tokens'])
        self.assertEqual(fraction(30), aggregate['mean_absolute_error_tokens'])
        self.assertEqual(fraction(-1, 10), aggregate['relative_error'])

    def test_unfinished_spent_comparison_excluded_from_completed_accuracy(self):
        value = report([run(actual=50)], [ticket(completed=False)], [forecast(tokens=100)])
        self.assertEqual('SPENT_VERSUS_FORECAST', value['tickets'][0]['forecast']['kind'])
        self.assertEqual(-50, value['tickets'][0]['forecast']['error_tokens'])
        aggregate = value['projects'][0]['forecast_comparison']
        self.assertEqual(0, aggregate['matched_count'])
        self.assertEqual(1, aggregate['excluded_count'])
        self.assertIsNone(aggregate['mean_error_tokens'])

    def test_zero_forecast_keeps_signed_error_without_dividing_by_zero(self):
        value = report([run(actual=20)], forecasts=[forecast(tokens=0)])
        self.assertEqual(20, value['tickets'][0]['forecast']['error_tokens'])
        self.assertIsNone(value['tickets'][0]['forecast']['relative_error'])
        self.assertIsNone(value['projects'][0]['forecast_comparison']['relative_error'])

    def test_unknown_forecast_or_actual_excludes_pair_with_reason(self):
        value = report([run(actual=None), run('r2', 'T-2', 50), run('r3', 'T-3', 30)],
                       [ticket(), ticket('T-2'), ticket('T-3')],
                       [forecast(), forecast('T-2', None)])
        self.assertEqual(['ACTUAL_UNAVAILABLE', 'FORECAST_UNAVAILABLE', 'FORECAST_MISSING'],
                         [t['forecast']['reason'] for t in value['tickets']])
        comparison = value['projects'][0]['forecast_comparison']
        self.assertEqual(3, comparison['excluded_count'])
        self.assertEqual(0, comparison['matched_count'])
        self.assertIsNone(comparison['mean_actual_tokens'])

    def test_forecast_reads_deduplicate_conflicts_and_bad_values_refuse(self):
        self.assertEqual(80, report([run()], forecasts=[forecast(), forecast()])['tickets'][0]['forecast']['tokens'])
        with self.assertRaisesRegex(ValidationError, 'USAGE_FORECAST_CONFLICT'):
            report(forecasts=[forecast(), forecast(tokens=81)])
        for bad in (True, -1, 1.5, '80'):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                report(forecasts=[forecast(tokens=bad)])

    def test_scope_conflicts_and_undeclared_tickets_refuse(self):
        with self.assertRaisesRegex(ValidationError, 'USAGE_TICKET_CONFLICT'):
            report(tickets=[ticket(), ticket(epic='E-2')])
        for rows, forecasts in (([run(key='T-2')], []), ([], [forecast('T-2')])):
            with self.assertRaisesRegex(ValidationError, 'USAGE_TICKET_SCOPE'):
                report(rows, forecasts=forecasts)

    def test_numeric_type_aliases_cannot_hide_conflicting_duplicate_reads(self):
        for rows in ([run(actual=1), run(actual=True)], [run(actual=1), run(actual=1.0)]):
            with self.subTest(rows=rows), self.assertRaises(ValidationError):
                report(rows)
        with self.assertRaises(ValidationError):
            report(forecasts=[forecast(tokens=True), forecast(tokens=1)])
        with self.assertRaises(ValidationError):
            report(tickets=[ticket(completed=1), ticket(completed=True)])

    def test_open_actual_and_unknown_status_cannot_claim_complete_usage(self):
        for row in (run(status='reserved'), run(status='unexpected')):
            with self.subTest(row=row), self.assertRaises(ValidationError):
                report([row])

    def test_project_accuracy_pools_ticket_pairs_instead_of_epic_means(self):
        value = report([run(actual=100), run('r2', 'T-2', 100), run('r3', 'T-3', 10)],
                       [ticket(), ticket('T-2'), ticket('T-3', 'E-2')],
                       [forecast(tokens=50), forecast('T-2', 50), forecast('T-3', 100)])
        stats = value['projects'][0]['forecast_comparison']
        self.assertEqual(fraction(70), stats['mean_actual_tokens'])
        self.assertEqual(fraction(10, 3), stats['mean_error_tokens'])
        self.assertEqual(fraction(190, 3), stats['mean_absolute_error_tokens'])
        self.assertEqual(fraction(1, 20), stats['relative_error'])

    def test_fractional_averages_preserve_exact_arithmetic(self):
        value = report([run(actual=1), run('r2', actual=2), run('r3', actual=2)])
        self.assertEqual(fraction(5, 3), value['tickets'][0]['usage']['mean_tokens_per_run'])
        self.assertIn('5/3', render_text(value))

    def test_closed_supplied_records_disallow_person_and_sprint_fields(self):
        for extra in ('assignee', 'sprint', 'person_id'):
            item = dict(ticket(), **{extra: 'private'})
            with self.subTest(extra=extra), self.assertRaises(ValidationError):
                report(tickets=[item])

    def test_coverage_does_not_claim_lifetime_complete_and_gaps_invalidate_total(self):
        value = report([run()], coverage_start='2026-01-01T00:00:00Z',
                       coverage_gaps=['collection stopped'])
        self.assertEqual('2026-01-01T00:00:00Z', value['coverage']['start'])
        self.assertEqual(['collection stopped'], value['coverage']['gaps'])
        self.assertEqual('SUPPLIED_SNAPSHOT', value['coverage']['basis'])
        self.assertIsNone(value['projects'][0]['usage']['actual_tokens'])
        self.assertEqual(100, value['projects'][0]['usage']['known_subtotal'])
        self.assertIsNone(value['tickets'][0]['forecast']['error_tokens'])

    def test_sqlite_rows_supported_without_reader_or_schema_mutation(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        row = run()
        db.execute('CREATE TABLE model_runs (' + ','.join(row) + ')')
        db.execute('INSERT INTO model_runs VALUES (' + ','.join('?' for _ in row) + ')', tuple(row.values()))
        self.assertEqual(100, report(db.execute('SELECT * FROM model_runs'))['projects'][0]['usage']['actual_tokens'])

    def test_renderers_are_deterministic_complete_and_do_not_leak_ledger_requests(self):
        rows, tickets, forecasts = [run(), run('r2', 'T-2', None)], [ticket(), ticket('T-2')], [forecast()]
        original = deepcopy((rows, tickets, forecasts))
        value = report(rows, tickets, forecasts)
        encoded = render_json(value)
        self.assertEqual(value, json.loads(encoded))
        self.assertEqual(encoded, render_json(report(reversed(rows), reversed(tickets), reversed(forecasts))))
        text = render_text(value)
        for label in ('Unknown', 'known subtotal', 'denominator', 'reservations', 'forecast', 'E-1', 'T-1', 'p1'):
            self.assertIn(label, text)
        self.assertIn('USAGE_REPORT', text)
        for secret in ('fixture-session', 'fixture-dispatch', '_budget_binding', 'agent_id'):
            self.assertNotIn(secret, encoded + text)
        self.assertEqual(original, (rows, tickets, forecasts))

    def test_input_order_and_duplicate_scope_reads_do_not_change_outputs(self):
        rows = [run(), run('r2', 'T-2', 20)]
        expected = report(rows, [ticket(), ticket('T-2')])
        actual = report(reversed(rows), [ticket('T-2'), ticket(), ticket()])
        self.assertEqual(expected, actual)


if __name__ == '__main__':
    unittest.main()
