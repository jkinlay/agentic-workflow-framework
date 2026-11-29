"""Dormant AWF-316 metadata: synthetic observations, never live trust evidence."""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

import source_only  # noqa: F401
from agentic import ValidationError
from agentic.reporting.usage_contracts import (
    context, membership, ticket_estimate, run_attribution, validate_estimate,
    validate_attribution, validate_forecast, record_digest, validate_chain)
from agentic.reporting.usage_forecast import forecast_settings, token_forecast, history_sample
from agentic.reporting.usage_sections import attributed_report, render_text, render_json
from test_awf316_usage_reports import run, ticket, fraction


START = '2026-11-01T10:00:00Z'
LATER = '2026-11-02T10:00:00Z'
EARLIER = '2026-10-01T10:00:00Z'
SCOPE = context(project_id='p1', repository_id='repo', tenant_id='tenant',
                issue_id='issue-1', ticket_id='T-1', creation_id='create-1')


def person(name='Jira Display', identity='person-1'):
    return dict(status='KNOWN', person_id=identity, display_name=name)


def member(**changes):
    values = dict(assignee=person(), epic_id='E-1', sprint_status='KNOWN',
                  sprint_id='S-1', sprint_plan_digest='a' * 64)
    values.update(changes)
    return membership(**values)


def estimate(identity='estimate-1', scope=None, **changes):
    values = dict(record_id=identity, scope=scope or SCOPE, made_at=START,
                  time_value=2, time_unit='hours', difficulty='medium',
                  setter='fixture-author', rationale='Synthetic estimate',
                  comparison_key='worker-model-cohort', evidence_id='estimate-evidence')
    values.update(changes)
    return ticket_estimate(**values)


def prediction(identity='forecast-1', item=None, **changes):
    values = dict(record_id=identity, estimate=item or estimate(), made_at=START,
                  membership=member(), settings=forecast_settings(), samples=())
    values.update(changes)
    return token_forecast(**values)


def attribution(identity='attr-1', run_id='r1', scope=None, **changes):
    values = dict(record_id=identity, scope=scope or SCOPE, run_id=run_id,
                  started_at=START, observed_at=START, evidence_id='start-evidence',
                  membership=member())
    values.update(changes)
    return run_attribution(**values)


def ledger(identity='r1', **changes):
    row = run(identity, **changes)
    row['started_at'] = START
    return row


def sample(n=0, **changes):
    scope = dict(SCOPE, ticket_id='H-' + str(n), issue_id='hi-' + str(n), creation_id='hc-' + str(n))
    item = estimate('he-' + str(n), scope, made_at=EARLIER, time_value=1)
    values = dict(sample_id='sample-' + str(n), estimate=item, completed_at=EARLIER,
                  actual_tokens=100 + n, evidence_id='history-evidence')
    values.update(changes)
    return history_sample(**values)


def report(rows=None, attrs=None, forecasts=None, **changes):
    values = dict(rows=[ledger()] if rows is None else rows, tickets=[ticket()],
                  attributions=[attribution()] if attrs is None else attrs,
                  forecasts=[prediction()] if forecasts is None else forecasts,
                  project_id='p1', repository_id='repo', tenant_id='tenant')
    values.update(changes)
    return attributed_report(**values)


class ContractTests(unittest.TestCase):
    def test_nested_scope_is_closed_and_refuses_nonobjects(self):
        for item, validator in ((estimate(), validate_estimate), (prediction(), validate_forecast),
                                (attribution(), validate_attribution)):
            for scope in (None, [], dict(SCOPE, extra='untrusted'), {'project_id': 'p1'}):
                with self.subTest(kind=item['kind'], scope=scope), self.assertRaises(ValidationError):
                    validator(dict(item, scope=scope))

    def test_estimate_keeps_original_unit_difficulty_setter_and_reason(self):
        value = estimate(time_value=90, time_unit='minutes')
        self.assertEqual((90, 'minutes', 'medium', 'fixture-author', 'Synthetic estimate'),
                         tuple(value[k] for k in ('time_value', 'time_unit', 'difficulty', 'setter', 'rationale')))
        self.assertEqual('ticket_estimate', value['kind'])
        self.assertEqual(1, value['version'])

    def test_five_difficulties_and_unknown(self):
        for level in ('very easy', 'easy', 'medium', 'hard', 'very hard', None):
            self.assertEqual(level, estimate(difficulty=level)['difficulty'])
        with self.assertRaises(ValidationError):
            estimate(difficulty='tier3')

    def test_closed_versioned_records_reject_extra_and_numeric_alias(self):
        for value, validator in ((estimate(), validate_estimate), (prediction(), validate_forecast),
                                 (attribution(), validate_attribution)):
            for changes in (dict(extra='untrusted'), dict(version=True), dict(version=2)):
                with self.subTest(kind=value['kind'], changes=changes), self.assertRaises(ValidationError):
                    validator(dict(value, **changes))

    def test_bad_time_values_and_units_refuse(self):
        for change in (dict(time_value=True), dict(time_value=1.5), dict(time_value=-1),
                       dict(time_unit='days'), dict(setter=''), dict(rationale='\nforged')):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                estimate(**change)

    def test_revision_appends_and_keeps_first(self):
        first = estimate()
        before = deepcopy(first)
        second = estimate('estimate-2', made_at=LATER, time_value=3, previous=[first])
        self.assertEqual(before, first)
        self.assertEqual((2, first['record_id'], record_digest(first)),
                         (second['revision'], second['first_id'], second['previous_digest']))
        self.assertEqual([first, second], validate_chain([first, second], validate_estimate))

    def test_revision_forks_reordering_and_reused_identity_refuse(self):
        first = estimate()
        second = estimate('estimate-2', made_at=LATER, previous=[first])
        for chain in ([second], [second, first], [first, dict(second, previous_digest='b' * 64)]):
            with self.assertRaises(ValidationError):
                validate_chain(chain, validate_estimate)
        with self.assertRaises(ValidationError):
            estimate(previous=[first], made_at=LATER)
        with self.assertRaises(ValidationError):
            estimate('e2', dict(SCOPE, issue_id='other'), previous=[first], made_at=LATER)

    def test_person_extra_pii_is_refused_not_retained(self):
        for extra in ('email', 'avatar', 'account_url'):
            with self.assertRaises(ValidationError):
                member(assignee=dict(person(), **{extra: 'synthetic-private'}))

    def test_unknown_unassigned_and_no_sprint_are_distinct(self):
        for status in ('UNKNOWN', 'UNASSIGNED'):
            value = member(assignee=dict(status=status, person_id=None, display_name=None),
                           sprint_status='NONE', sprint_id=None, sprint_plan_digest=None)
            self.assertEqual(status, value['assignee']['status'])
        with self.assertRaises(ValidationError):
            member(assignee=dict(status='UNKNOWN', person_id='p', display_name=None))

    def test_run_observation_is_bound_to_start_or_unknown(self):
        with self.assertRaises(ValidationError):
            attribution(observed_at=LATER)
        with self.assertRaises(ValidationError):
            attribution(observed_at=EARLIER)
        value = attribution(observed_at=None, evidence_id=None,
                            membership=member(assignee=dict(status='UNKNOWN', person_id=None, display_name=None),
                                              epic_id=None, sprint_status='UNKNOWN', sprint_id=None,
                                              sprint_plan_digest=None))
        self.assertEqual('UNKNOWN', value['membership']['assignee']['status'])
        with self.assertRaises(ValidationError):
            attribution(observed_at=None, evidence_id=None)


class ForecastTests(unittest.TestCase):
    def test_history_ticket_key_alias_cannot_inflate_sample_count(self):
        a = sample(0)
        b = sample(1, estimate=estimate('he-alias', dict(a['scope'], issue_id='another-issue'), made_at=EARLIER))
        with self.assertRaises(ValidationError):
            prediction(samples=[a, b], settings=forecast_settings(measured_threshold=2))

    def test_generic_rough_numbers_are_labelled_and_configurable(self):
        settings = forecast_settings()
        self.assertEqual(10, settings['measured_threshold'])
        value = prediction()
        self.assertEqual(('ROUGH', 100000, []), (value['method'], value['tokens'], value['sample_ids']))
        self.assertIn('generic', value['basis'])
        self.assertEqual(200, prediction(settings=forecast_settings(rough_rates={
            k: 100 for k in settings['rough_rates']}))['tokens'])

    def test_threshold_and_settings_are_closed_positive_integers(self):
        for threshold in (True, 0, -1, 1.5):
            with self.assertRaises(ValidationError):
                forecast_settings(measured_threshold=threshold)
        settings = forecast_settings()
        for change in (dict(extra=0), dict(rough_rates=dict(settings['rough_rates'], medium=None))):
            with self.assertRaises(ValidationError):
                prediction(settings=dict(settings, **change))

    def test_unknown_time_or_level_unavailable_and_proven_zero_preserved(self):
        for item in (estimate(time_value=None), estimate(difficulty=None)):
            value = prediction(item=item)
            self.assertEqual('UNAVAILABLE', value['method'])
            self.assertIsNone(value['tokens'])
        self.assertEqual(0, prediction(item=estimate(time_value=0))['tokens'])

    def test_ten_distinct_finished_comparable_tickets_switch_to_measured(self):
        history = [sample(n) for n in range(10)]
        self.assertEqual('ROUGH', prediction(samples=history[:9])['method'])
        value = prediction(samples=history)
        self.assertEqual(('MEASURED', 209), (value['method'], value['tokens']))
        self.assertEqual(10, len(value['sample_ids']))
        self.assertEqual(fraction(209, 2), value['rate_tokens_per_hour'])
        self.assertEqual('MEASURED', prediction(samples=history[:2],
            settings=forecast_settings(measured_threshold=2))['method'])

    def test_history_uses_weighted_rate_and_ceiling_not_mean_of_rates(self):
        a = sample(0, actual_tokens=100)
        b = sample(1, estimate=estimate('he-long', dict(SCOPE, ticket_id='H-1', issue_id='hi-1'),
                                      made_at=EARLIER, time_value=3), actual_tokens=200)
        value = prediction(samples=[a, b], settings=forecast_settings(measured_threshold=2))
        self.assertEqual(150, value['tokens'])
        self.assertEqual(fraction(75), value['rate_tokens_per_hour'])
        self.assertEqual(1, prediction(item=estimate(time_value=1, time_unit='seconds'),
            settings=forecast_settings(rough_rates={k: 1 for k in forecast_settings()['rough_rates']}))['tokens'])

    def test_no_future_self_cross_scope_or_incomparable_training(self):
        samples = [sample(0, completed_at=START), sample(1, completed_at=LATER),
                   sample(2, estimate=estimate('self', made_at=EARLIER)),
                   sample(3, estimate=estimate('other', dict(SCOPE, tenant_id='other'), made_at=EARLIER)),
                   sample(4, estimate=estimate('hard', difficulty='hard', made_at=EARLIER)),
                   sample(5, estimate=estimate('cohort', comparison_key='other', made_at=EARLIER))]
        value = prediction(samples=samples, settings=forecast_settings(measured_threshold=1))
        self.assertEqual(('ROUGH', []), (value['method'], value['sample_ids']))

    def test_missing_actuals_zero_effort_and_unfinished_samples_do_not_train(self):
        for change in (dict(actual_tokens=None), dict(completed_at=None),
                       dict(estimate=estimate(made_at=EARLIER, time_value=0))):
            value = prediction(samples=[sample(**change)], settings=forecast_settings(measured_threshold=1))
            self.assertEqual('ROUGH', value['method'])

    def test_duplicate_samples_cannot_reach_threshold_conflicts_refuse(self):
        a = sample()
        self.assertEqual('ROUGH', prediction(samples=[a] * 10)['method'])
        with self.assertRaises(ValidationError):
            prediction(samples=[a, dict(a, actual_tokens=101)])
        with self.assertRaises(ValidationError):
            prediction(samples=[a, sample(sample_id='different')])

    def test_forecast_revisions_keep_first_and_bind_estimate(self):
        first = prediction()
        later = prediction('f2', made_at=LATER, samples=[sample(n) for n in range(10)], previous=[first])
        value = report(forecasts=[first, later])
        self.assertEqual((100000, 209), (value['tickets'][0]['forecast_history']['first_tokens'],
                                      value['tickets'][0]['forecast_history']['current_tokens']))
        self.assertEqual(100000, value['tickets'][0]['forecast']['tokens'])
        self.assertEqual(record_digest(estimate()), first['estimate_digest'])
        with self.assertRaises(ValidationError):
            validate_forecast(dict(first, tokens=True))


class AttributionReportsTests(unittest.TestCase):
    def test_epic_actuals_follow_each_frozen_run_start_membership(self):
        changed = member(epic_id='E-2')
        value = report(rows=[ledger(actual=10), ledger('r2', actual=90)],
            attrs=[attribution(), attribution('a2', 'r2', membership=changed)],
            tickets=[ticket(epic='E-current')])
        epics = {group['id']: group for group in value['epics']}
        self.assertEqual(10, epics['E-1']['usage']['actual_tokens'])
        self.assertEqual(90, epics['E-2']['usage']['actual_tokens'])
        self.assertTrue('E-current' not in epics or epics['E-current']['usage']['actual_tokens'] is None)
        self.assertEqual(100, value['projects'][0]['usage']['actual_tokens'])
        self.assertEqual(100000, epics['E-1']['baseline_forecast']['first']['tokens'])
        self.assertIsNone(epics['E-2']['baseline_forecast']['first']['tokens'])

    def test_unknown_original_membership_with_known_runs_withholds_all_entity_means(self):
        unknown = member(assignee=dict(status='UNKNOWN', person_id=None, display_name=None),
                         epic_id=None, sprint_status='UNKNOWN', sprint_id=None, sprint_plan_digest=None)
        for forecasts in ([], [prediction(membership=unknown)]):
            with self.subTest(forecasts=bool(forecasts)):
                value = report(forecasts=forecasts)
                for level in ('epics', 'persons', 'sprints'):
                    average = value['entity_averages'][level]
                    self.assertIsNone(average['mean_tokens'])
                    self.assertEqual(1, average['entity_denominator'])
                    self.assertEqual(fraction(100), average['known_entity_mean_tokens'])
                    self.assertEqual('MEMBERSHIP_UNKNOWN', average['reason'])
                self.assertEqual(100, value['projects'][0]['usage']['actual_tokens'])

    def test_known_and_unknown_run_membership_keep_separate_usage_and_denominators(self):
        value = report([ledger(actual=100), ledger('r2', actual=200)], [attribution()])
        for level in ('persons', 'sprints'):
            average = value['entity_averages'][level]
            self.assertIsNone(average['mean_tokens'])
            self.assertEqual((1, 1, 0), (average['entity_denominator'],
                average['known_entity_count'], average['unknown_entity_count']))
            self.assertEqual(fraction(100), average['known_entity_mean_tokens'])
            unknown = next(g for g in value[level] if g['status'] == 'UNKNOWN')
            self.assertEqual(200, unknown['usage']['actual_tokens'])
        self.assertIn('Unattributed (Unknown assignee)', render_text(value))
        self.assertIn('Unattributed (unknown Sprint)', render_text(value))

    def test_known_nonentity_membership_retains_rows_but_not_person_or_sprint_mean(self):
        nonentity = member(assignee=dict(status='UNASSIGNED', person_id=None, display_name=None),
                           sprint_status='NONE', sprint_id=None, sprint_plan_digest=None)
        value = report([ledger(actual=100), ledger('r2', actual=200)],
                       [attribution(), attribution('a2', 'r2', membership=nonentity)])
        for level, label in (('persons', 'Unassigned'), ('sprints', 'No Sprint')):
            average = value['entity_averages'][level]
            self.assertEqual(fraction(100), average['mean_tokens'])
            self.assertEqual(1, average['entity_denominator'])
            self.assertEqual(1, average['nonentity_bucket_count'])
            row = next(g for g in value[level] if g['display_name'] == label)
            self.assertEqual(200, row['usage']['actual_tokens'])
        self.assertIn('Unassigned is shown separately and excluded from the per-person average', render_text(value))
        self.assertIn('No Sprint is shown separately and excluded from the per-Sprint average', render_text(value))
        self.assertEqual(300, value['projects'][0]['usage']['actual_tokens'])

    def test_unknown_membership_is_not_one_known_person_or_sprint(self):
        value = report(attrs=[], forecasts=[])
        for level in ('persons', 'sprints'):
            average = value['entity_averages'][level]
            self.assertIsNone(average['mean_tokens'])
            self.assertEqual(0, average['entity_denominator'])
            self.assertEqual(1, average['unknown_membership_bucket_count'])
            self.assertEqual(100, value[level][0]['usage']['known_subtotal'])

    def test_explicit_unassigned_and_no_sprint_are_nonentity_buckets(self):
        value = report(attrs=[attribution(membership=member(
            assignee=dict(status='UNASSIGNED', person_id=None, display_name=None),
            sprint_status='NONE', sprint_id=None, sprint_plan_digest=None))], forecasts=[])
        for level in ('persons', 'sprints'):
            average = value['entity_averages'][level]
            self.assertIsNone(average['mean_tokens'])
            self.assertEqual(0, average['entity_denominator'])
            self.assertEqual(1, average['nonentity_bucket_count'])

    def test_unknown_membership_invalidates_whole_mean_but_retains_known_person_mean(self):
        value = report([ledger(actual=10), ledger('r2', actual=30)], [attribution()], [])
        for level in ('persons', 'sprints'):
            average = value['entity_averages'][level]
            self.assertEqual(fraction(10), average['known_entity_mean_tokens'])
            self.assertIsNone(average['mean_tokens'])
            self.assertEqual(1, average['entity_denominator'])

    def test_canonical_ledger_needs_no_invented_start_column(self):
        row = run()
        row['created_at'] = EARLIER  # reservation time is not run start
        self.assertEqual(100, report([row])['persons'][0]['usage']['actual_tokens'])

    def test_original_epic_forecast_membership_is_not_rewritten(self):
        value = report(tickets=[ticket(epic='E-2')])
        epics = {e['id']: e for e in value['epics']}
        self.assertEqual(100000, epics['E-1']['baseline_forecast']['first']['tokens'])
        self.assertIsNone(epics['E-2']['baseline_forecast']['first']['tokens'])
        self.assertEqual(100, epics['E-1']['usage']['actual_tokens'])

    def test_estimate_sections_and_exact_forecast_binding(self):
        value = report(estimates=[estimate()])
        self.assertEqual('medium', value['tickets'][0]['estimate_history'][0]['difficulty'])
        self.assertIn('Synthetic estimate', render_text(value))
        with self.assertRaises(ValidationError):
            report(estimates=[estimate(time_value=3)])

    def test_unforecast_ticket_is_in_unknown_baseline_denominator(self):
        value = report(forecasts=[])
        for level in ('persons', 'sprints'):
            unknown = next(g for g in value[level] if g['status'] == 'UNKNOWN')
            self.assertEqual(1, unknown['baseline_forecast']['first']['unknown_ticket_count'])

    def test_ticket_and_entity_means_pool_runs_with_unequal_ticket_counts(self):
        other_scope = dict(SCOPE, ticket_id='T-2', issue_id='issue-2', creation_id='create-2')
        rows = [ledger(actual=10), ledger('r2', actual=30), ledger('r3', key='T-2', actual=110)]
        attrs = [attribution(), attribution('a2', 'r2'), attribution('a3', 'r3', other_scope)]
        value = report(rows, attrs, [], tickets=[ticket(), ticket('T-2')])
        group = next(g for g in value['persons'] if g['status'] == 'KNOWN')
        self.assertEqual(fraction(75), group['usage']['mean_tokens_per_ticket'])
        self.assertEqual(fraction(50), group['usage']['mean_tokens_per_run'])

    def test_person_and_sprint_totals_join_existing_core(self):
        value = report([ledger(actual=10), ledger('r2', actual=30)],
                       [attribution(), attribution('a2', 'r2')])
        self.assertEqual(40, value['projects'][0]['usage']['actual_tokens'])
        for level in ('persons', 'sprints'):
            usage = value[level][0]['usage']
            self.assertEqual((40, 2, 1), (usage['actual_tokens'], usage['run_denominator'], usage['ticket_denominator']))
            self.assertEqual(fraction(40), value['entity_averages'][level]['mean_tokens'])

    def test_reassignment_and_sprint_change_do_not_move_earlier_runs(self):
        changed = member(assignee=person('Second Person', 'person-2'), sprint_id='S-2')
        rows = [ledger(actual=10), dict(ledger('r2', actual=90), started_at=LATER)]
        attrs = [attribution(), attribution('a2', 'r2', started_at=LATER, observed_at=LATER, membership=changed)]
        value = report(rows, attrs)
        self.assertEqual([10, 90], [g['usage']['actual_tokens'] for g in value['persons']])
        self.assertEqual([10, 90], [g['usage']['actual_tokens'] for g in value['sprints']])
        self.assertEqual([100000, None], [g['baseline_forecast']['first']['tokens'] for g in value['persons']])
        self.assertEqual(100, value['persons'][0]['baseline_comparison']['actual_tokens'])
        self.assertIn('ORIGINAL_FORECAST_MEMBERSHIP', value['forecast_attribution_basis'])

    def test_distinct_people_same_display_name_do_not_merge(self):
        value = report([ledger(actual=10), ledger('r2', actual=30)],
            [attribution(), attribution('a2', 'r2', membership=member(assignee=person(identity='person-2')))])
        self.assertEqual(2, len(value['persons']))
        self.assertEqual(fraction(20), value['entity_averages']['persons']['mean_tokens'])

    def test_unassigned_unknown_none_sprint_and_unknown_usage_remain_explicit(self):
        attrs = [attribution(membership=member(assignee=dict(status='UNASSIGNED', person_id=None, display_name=None),
                    sprint_status='NONE', sprint_id=None, sprint_plan_digest=None))]
        value = report([ledger(actual=None)], attrs, [])
        self.assertEqual('Unassigned', value['persons'][0]['display_name'])
        self.assertEqual('No Sprint', value['sprints'][0]['display_name'])
        self.assertIsNone(value['persons'][0]['usage']['actual_tokens'])
        missing = report(attrs=[], forecasts=[])
        self.assertEqual('Unknown', missing['persons'][0]['display_name'])
        self.assertEqual(100, missing['persons'][0]['usage']['known_subtotal'])
        self.assertEqual(1, missing['unattributed_run_count'])

    def test_duplicate_reads_and_real_retry_count_once_each(self):
        row, attr = ledger(), attribution()
        value = report([row, deepcopy(row), ledger('retry', actual=25)],
                       [attr, deepcopy(attr), attribution('retry-attr', 'retry')])
        self.assertEqual(125, value['persons'][0]['usage']['actual_tokens'])
        self.assertEqual(1, value['duplicate_run_count'])
        with self.assertRaises(ValidationError):
            report(attrs=[attr, dict(attr, evidence_id='conflict')])

    def test_foreign_scope_start_or_orphan_attribution_refuses(self):
        for attr in (attribution(scope=dict(SCOPE, tenant_id='other')),
                     attribution(scope=dict(SCOPE, issue_id='other')),
                     attribution(started_at=LATER, observed_at=LATER), attribution(run_id='missing')):
            with self.subTest(attr=attr), self.assertRaises(ValidationError):
                report(attrs=[attr])

    def test_excluded_controller_never_enters_person_or_sprint_population(self):
        value = report([ledger(), ledger('controller', actual=9000, role='controller')],
                       [attribution(), attribution('controller-attr', 'controller')])
        self.assertEqual(100, value['persons'][0]['usage']['actual_tokens'])
        self.assertEqual(1, value['excluded_run_count'])

    def test_coverage_gaps_invalidate_entity_totals_and_averages(self):
        value = report(coverage_gaps=['gap'])
        for level in ('persons', 'sprints'):
            self.assertIsNone(value[level][0]['usage']['actual_tokens'])
            self.assertEqual(100, value[level][0]['usage']['known_subtotal'])
            self.assertIsNone(value['entity_averages'][level]['mean_tokens'])

    def test_empty_scope_has_unknown_totals_no_invented_zero(self):
        value = report([], [], [], tickets=[])
        self.assertEqual([], value['persons'])
        self.assertEqual([], value['sprints'])
        self.assertIsNone(value['entity_averages']['persons']['mean_tokens'])

    def test_forecast_only_members_are_unknown_actual_not_zero(self):
        value = report(rows=[], attrs=[])
        self.assertIsNone(value['persons'][0]['usage']['actual_tokens'])
        self.assertEqual(100000, value['persons'][0]['baseline_forecast']['first']['tokens'])

    def test_forecast_bindings_must_match_run_ticket_identity(self):
        with self.assertRaises(ValidationError):
            report(forecasts=[prediction(item=estimate(scope=dict(SCOPE, issue_id='other')))])

    def test_renderers_show_team_names_unknowns_and_forecasts_without_raw_identity(self):
        value = report()
        text, raw = render_text(value), render_json(value)
        self.assertEqual(value, json.loads(raw))
        for content in (text, raw):
            self.assertIn('Jira Display', content)
            self.assertNotIn('person-1', content)
            self.assertNotIn('fixture-session', content)
            self.assertNotIn('start-evidence', content)
        self.assertIn('ROUGH', text)
        self.assertIn('first', text)
        self.assertIn('denominator', text)

    def test_pure_builders_do_not_open_files_or_call_jira_or_mutate_inputs(self):
        rows, attrs, forecasts = [ledger()], [attribution()], [prediction()]
        before = deepcopy((rows, attrs, forecasts))
        with patch('builtins.open', side_effect=AssertionError('file access')), \
                patch('sqlite3.connect', side_effect=AssertionError('database access')), \
                patch('socket.socket', side_effect=AssertionError('network access')):
            report(rows, attrs, forecasts)
        self.assertEqual(before, (rows, attrs, forecasts))

    def test_input_order_deterministic_and_offset_start_instants_match(self):
        a = attribution(started_at='2026-11-01T11:00:00+01:00', observed_at=START)
        self.assertEqual(100, report(attrs=[a])['persons'][0]['usage']['actual_tokens'])
        rows = [ledger(), ledger('r2', actual=30)]
        attrs = [attribution(), attribution('a2', 'r2')]
        self.assertEqual(report(rows, attrs), report(rows[::-1], attrs[::-1]))


if __name__ == '__main__':
    unittest.main()
