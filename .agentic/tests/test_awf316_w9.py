"""Formal-round regressions for complete cohorts and separate populations."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import source_only  # noqa: F401
from agentic.reporting.usage_factory import build_usage_services
from agentic.reporting.usage_forecast import forecast_settings, token_forecast
from agentic.reporting.compose import compose_report
from test_awf316_usage_metadata import (SCOPE, START, EARLIER, estimate, member,
    sample, report)
from test_awf316_usage_reports import run, ticket, fraction
from test_awf316_existing_reports import OPERATING, BINDING
from test_reporting_records import request


class ReviewRegressions(unittest.TestCase):
    def test_factory_excludes_coverage_incomplete_history(self):
        operating = deepcopy(OPERATING)
        operating['reporting']['mode'] = 'slack'
        scope = {k: SCOPE[k] for k in ('project_id', 'repository_id', 'tenant_id')}
        root = Path(tempfile.gettempdir()) / 'awf316-w9-unused-stores'
        usage = {k: str(root / k) for k in ('ledger', 'enrollments', 'forecasts', 'runs')}
        usage.update(records='records', contexts='contexts', cohort='cohort')
        estimates = [estimate('he-' + str(i), dict(SCOPE, ticket_id='H-' + str(i),
            issue_id='hi-' + str(i), creation_id='hc-' + str(i)), made_at=EARLIER,
            time_value=1) for i in range(10)]
        samples = [sample(i) for i in range(10)]
        rows = [run('r' + str(i), 'H-' + str(i), 100 + i) for i in range(10)]
        bindings = [dict(run_id=r['run_id'], binding=json.dumps(
            json.loads(r['request'])['_budget_binding'])) for r in rows]
        coverage = dict(scope=scope, tickets=[ticket('H-' + str(i)) for i in range(10)],
            coverage_start=EARLIER, coverage_gaps=['MISSING_USAGE_INTERVAL'])
        sources = dict(records=coverage, cohort=dict(samples=samples, estimates=estimates))
        service = build_usage_services(usage, operating, clock=lambda: START,
            worktree_roots=(), identity=scope, source=lambda key, roots: deepcopy(sources[key]))
        with patch('agentic.reporting.usage_entry._read_database', side_effect=[rows, bindings]):
            selected = service.measured_samples()
        self.assertEqual([], selected)
        forecast = service.creation.preview(estimate=estimate(), membership=member(),
            made_at=START, samples=selected)['forecast']
        self.assertEqual(('ROUGH', 0), (forecast['method'], forecast['sample_count']))
        self.assertIn('generic', forecast['basis'])
        # Complete supplied history still calibrates; this is not a blanket ban.
        coverage['coverage_gaps'] = []
        with patch('agentic.reporting.usage_entry._read_database', side_effect=[rows, bindings]):
            self.assertEqual(10, len(service.measured_samples()))

    def test_missing_forecasts_do_not_poison_actual_entity_averages(self):
        value = report(forecasts=[])
        for level in ('epics', 'persons', 'sprints'):
            with self.subTest(level=level):
                average = value['entity_averages'][level]
                self.assertEqual(fraction(100), average['mean_tokens'])
                self.assertEqual(1, average['entity_denominator'])
                self.assertEqual(0, average['unknown_membership_bucket_count'])
        comparison = value['projects'][0]['baseline_forecast']['completed_comparison']
        self.assertEqual((0, 1), (comparison['matched_count'], comparison['excluded_count']))
        self.assertIsNone(comparison['mean_error_tokens'])
        self.assertEqual([dict(ticket_id='T-1', reason='FORECAST_MISSING')], comparison['exclusions'])

    def test_older_builder_uses_first_comparable_sample(self):
        value = token_forecast(record_id='forecast-first', estimate=estimate(),
            membership=member(), made_at=START, settings=forecast_settings(), samples=[sample()])
        self.assertEqual(('ROUGH', 200, 1), (value['method'], value['tokens'], value['sample_count']))
        self.assertEqual(['sample-0'], value['sample_ids'])
        self.assertIn('measured', value['basis'])
        self.assertNotIn('generic', value['basis'])

    def test_eod_explains_one_measured_sample(self):
        from agentic.reporting.usage_creation import CreationCoordinator
        from test_awf316_forecast_store import verified
        forecast = CreationCoordinator(None, verify_cohort=verified).preview(
            estimate=estimate(), membership=member(), made_at=START, samples=[sample()])['forecast']
        value = report(forecasts=[forecast])
        value['scope'].update({k: SCOPE[k] for k in ('repository_id', 'tenant_id')})
        value.update(trust_basis='Supplied fixture', as_of=START, forecast_methods=['ROUGH'])
        snapshot = dict(status='AVAILABLE', scope={k: SCOPE[k] for k in
            ('project_id', 'repository_id', 'tenant_id')}, report=value)
        supplied = request()
        supplied.update(binding=BINDING, timezone='Europe/London', prs=[])
        body = compose_report('eod', supplied, BINDING, usage_snapshot=snapshot,
            verify_sources=lambda value, binding: value)
        text = body['data']['sections']['Usage (tokens)']
        self.assertIn('1 finished comparable measured tickets', text)
        self.assertIn('ROUGH means measured rough rates', text)
        self.assertNotIn('ROUGH means assumed rate', text)
