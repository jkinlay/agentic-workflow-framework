"""Standalone reporting adversaries: read-only I/O, enrollment and privacy."""
from contextlib import closing, redirect_stdout, redirect_stderr
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import source_only  # noqa: F401
from agentic.reporting.usage_entry import main
from awf316_fixtures import bundle, databases, prediction, attribution, estimate, run, ticket


class ReportEntryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='awf316-entry-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'project'
        self.project.mkdir()
        self.ledger, self.enrollments = databases(self.root)
        self.paths = {}
        for key, value in (('records', bundle()), ('forecasts', [prediction()]),
                           ('attributions', [attribution()]), ('estimates', [estimate()])):
            self.write(key, value)

    def write(self, key, value):
        self.paths[key] = self.root / (key + '.json')
        self.paths[key].write_text(json.dumps(value), encoding='utf-8')

    def invoke(self, *extra):
        args = ['--project-root', str(self.project), '--ledger', str(self.ledger),
                '--enrollments', str(self.enrollments)]
        for key, path in self.paths.items():
            args.extend(['--' + key, str(path)])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(args + list(extra))
        return code, out.getvalue(), err.getvalue()

    def snapshot(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes()
                for p in self.root.rglob('*') if p.is_file()}

    def test_all_levels_actuals_forecasts_and_denominators(self):
        code, out, err = self.invoke('--accounting', 'on', '--format', 'json')
        self.assertEqual((0, ''), (code, err))
        report = json.loads(out)
        for level in ('tickets', 'epics', 'sprints', 'persons', 'projects'):
            with self.subTest(level=level):
                self.assertEqual(100, report[level][0]['usage']['actual_tokens'])
                self.assertEqual(1, report['entity_averages'][level]['entity_denominator'])
                self.assertEqual(1, report[level][0]['baseline_forecast']['first']['ticket_denominator'])
                self.assertEqual(1, report[level][0]['baseline_forecast']['completed_comparison']['matched_count'])
        self.assertIn('SUPPLIED', report['trust_basis'])
        self.assertEqual('USAGE_REPORT', report['status'])

    def test_unfinished_ticket_text_shows_spent_comparison(self):
        value = bundle()
        value['tickets'] = [ticket(completed=False)]
        self.write('records', value)
        code, out, err = self.invoke('--accounting', 'on', '--group-by', 'ticket')
        self.assertEqual((0, ''), (code, err))
        self.assertIn('SPENT_VERSUS_FORECAST; forecast: 100000; spent: 100; signed error: -99900', out)

    def test_text_explains_excluded_population_and_all_entity_denominator(self):
        for selector in ('individual', 'sprint'):
            code, out, err = self.invoke('--accounting', 'on', '--group-by', selector)
            self.assertEqual((0, ''), (code, err))
            self.assertIn('excludes Unassigned/No Sprint/Unknown buckets', out)
            self.assertIn('all-entity denominator: 1', out)

    def test_sqlite_scratch_stays_in_memory_during_every_read(self):
        case = self
        class MemoryOnlyConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql.upper().startswith(('SELECT', 'PRAGMA QUICK_CHECK')):
                    case.assertEqual(2, super().execute('PRAGMA temp_store').fetchone()[0])
                return super().execute(sql, parameters)
        connect = sqlite3.connect
        def checked(*args, **kwargs):
            return connect(*args, factory=MemoryOnlyConnection, **kwargs)
        with patch('sqlite3.connect', side_effect=checked):
            self.assertEqual(0, self.invoke('--accounting', 'on')[0])

    def test_malformed_database_text_fields_refuse_without_a_traceback(self):
        binding = json.dumps(json.loads(run()['request'])['_budget_binding'])
        for path, table, column, original in (
                (self.ledger, 'model_runs', 'request', run()['request']),
                (self.enrollments, 'budget_enrollments', 'binding', binding)):
            for bad in (None, b'not a text record'):
                with self.subTest(table=table, bad=bad):
                    try:
                        with closing(sqlite3.connect(path)) as db, db:
                            db.execute('UPDATE ' + table + ' SET ' + column + '=?', (bad,))
                        code, out, err = self.invoke('--accounting', 'on')
                        self.assertEqual((2, ''), (code, out))
                        self.assertNotIn('Traceback', err)
                        self.assertNotIn(str(self.root), err)
                    finally:
                        with closing(sqlite3.connect(path)) as db, db:
                            db.execute('UPDATE ' + table + ' SET ' + column + '=?', (original,))

    def test_each_selector_and_text_forecast_vs_actual(self):
        levels = dict(ticket='tickets', epic='epics', sprint='sprints', individual='persons', project='projects')
        for selector, level in levels.items():
            with self.subTest(selector=selector):
                code, out, err = self.invoke('--accounting', 'on', '--group-by', selector, '--format', 'json')
                report = json.loads(out)
                self.assertEqual((0, ''), (code, err))
                self.assertEqual({level}, set(report['entity_averages']))
                self.assertTrue(report[level])
                self.assertFalse(any(other in report for other in set(levels.values()) - {level}))
                code, text, err = self.invoke('--accounting', 'on', '--group-by', selector)
                self.assertEqual(0, code)
                self.assertIn('first forecast:', text)
                self.assertIn('actual tokens: 100', text)
                self.assertIn('mean_absolute_error_tokens:', text)

    def test_default_off_opens_no_inputs_or_database(self):
        with patch('pathlib.Path.open', side_effect=AssertionError('OFF read')), \
                patch('sqlite3.connect', side_effect=AssertionError('OFF database')):
            code, out, err = self.invoke('--format', 'json')
        self.assertEqual((0, ''), (code, err))
        self.assertEqual('ACCOUNTING_OFF', json.loads(out)['status'])

    def test_restored_ledger_with_retained_enrollment_refuses(self):
        row = run('missing', actual=900)
        with closing(sqlite3.connect(self.enrollments)) as db, db:
            db.execute('INSERT INTO budget_enrollments VALUES (?,?)',
                ('missing', json.dumps(json.loads(row['request'])['_budget_binding'])))
        for form in ('text', 'json'):
            code, out, err = self.invoke('--accounting', 'on', '--format', form)
            self.assertEqual((2, ''), (code, out))

    def test_credentials_and_local_paths_are_filtered_in_both_formats(self):
        from agentic.child_process import contains_credentials
        marker = 'ghp_' + 'syntheticCredential123456789'
        self.assertTrue(contains_credentials(marker))
        paths = ['Z' + ':/synthetic/private', chr(92) * 2 + 'synthetic' + chr(92) + 'share',
                 '/synthetic/private', '~/synthetic/private', '//synthetic/share']
        value = bundle()
        value['coverage_gaps'] = [marker, *paths]
        self.write('records', value)
        for form in ('text', 'json'):
            code, out, err = self.invoke('--accounting', 'on', '--format', form)
            self.assertEqual((0, ''), (code, err))
            for secret in (marker, *paths):
                self.assertNotIn(secret, out)
                self.assertNotIn(json.dumps(secret)[1:-1], out)
            if form == 'json':
                json.loads(out)

    def test_no_files_or_database_bytes_change_on_success_or_refusal(self):
        for changes in (False, True):
            if changes:
                self.write('attributions', [dict(attribution(), run_id='unknown')])
            before = self.snapshot()
            self.invoke('--accounting', 'on')
            self.assertEqual(before, self.snapshot())

    def test_no_write_apis_are_used(self):
        with patch('pathlib.Path.mkdir', side_effect=AssertionError('mkdir')), \
                patch('pathlib.Path.write_bytes', side_effect=AssertionError('write')), \
                patch('pathlib.Path.write_text', side_effect=AssertionError('write')):
            self.assertEqual(0, self.invoke('--accounting', 'on')[0])

    def test_missing_database_is_not_created_and_errors_are_sanitized(self):
        self.ledger = self.root / 'nonexistent' / 'ledger.sqlite3'
        code, out, err = self.invoke('--accounting', 'on')
        self.assertEqual((2, ''), (code, out))
        self.assertFalse(self.ledger.parent.exists())
        self.assertNotIn(str(self.root), err)
        self.assertNotIn('Traceback', err)

    def test_wal_journal_and_shm_snapshots_refuse_without_open(self):
        for suffix in ('-wal', '-journal', '-shm'):
            sidecar = Path(str(self.ledger) + suffix)
            sidecar.write_bytes(b'synthetic live snapshot marker')
            with patch('sqlite3.connect', side_effect=AssertionError('unsafe snapshot')):
                code, _, _ = self.invoke('--accounting', 'on')
            self.assertEqual(2, code)
            # Each subcase gets a different fixture DB; no removal by report code.
            self.ledger = self.root / (suffix[1:] + '.sqlite3')
            with closing(sqlite3.connect(self.ledger)) as db, db:
                db.execute('CREATE TABLE unused (x)')

    def test_checkout_ledger_and_hardlink_refused(self):
        linked = self.root / 'linked.sqlite3'
        os.link(self.ledger, linked)
        self.assertEqual(2, self.invoke('--accounting', 'on')[0])
        self.ledger = self.project / 'worker.sqlite3'
        self.ledger.write_bytes(b'worker-created ledger')
        self.assertEqual(2, self.invoke('--accounting', 'on')[0])

    def test_forged_enrollment_and_mismatched_binding_refuse(self):
        with closing(sqlite3.connect(self.enrollments)) as db, db:
            db.execute('DELETE FROM budget_enrollments')
        self.assertEqual(2, self.invoke('--accounting', 'on')[0])
        binding = json.loads(run()['request'])['_budget_binding']
        binding['session_id'] = 'forged-session'
        with closing(sqlite3.connect(self.enrollments)) as db, db:
            db.execute('INSERT INTO budget_enrollments VALUES (?,?)', ('r1', json.dumps(binding)))
        self.assertEqual(2, self.invoke('--accounting', 'on')[0])

    def test_records_cannot_supply_usage_or_authenticate_themselves(self):
        for extra in (dict(rows=[run()]), dict(verified=True), dict(enrollments=[run()])):
            self.write('records', dict(bundle(), **extra))
            self.assertEqual(2, self.invoke('--accounting', 'on')[0])

    def test_duplicate_reads_idempotent_conflicting_sources_refuse(self):
        self.write('forecasts', [prediction(), prediction()])
        self.assertEqual(0, self.invoke('--accounting', 'on')[0])
        self.write('attributions', [attribution(), dict(attribution(), evidence_id='conflict')])
        self.assertEqual(2, self.invoke('--accounting', 'on')[0])

    def test_forecast_scope_mismatch_refuses(self):
        value = prediction()
        value['scope']['tenant_id'] = 'wrong-tenant'
        self.write('forecasts', [value])
        self.assertEqual(2, self.invoke('--accounting', 'on')[0])

    def test_rough_label_and_supplied_snapshot_time_survive_every_selector(self):
        for selector in ('ticket', 'epic', 'sprint', 'individual', 'project', 'all'):
            code, out, _ = self.invoke('--accounting', 'on', '--group-by', selector,
                                       '--as-of', '2026-11-02T10:00:00Z')
            self.assertEqual(0, code)
            self.assertIn('Forecast methods: ROUGH', out)
            self.assertIn('As of: 2026-11-02T10:00:00Z', out)

    def test_database_connections_are_query_only_immutable_readers(self):
        connect = sqlite3.connect
        with patch('sqlite3.connect', wraps=connect) as observed:
            self.assertEqual(0, self.invoke('--accounting', 'on')[0])
        self.assertEqual(2, observed.call_count)
        for call in observed.call_args_list:
            self.assertIn('?mode=ro&immutable=1', call.args[0])
            self.assertTrue(call.kwargs['uri'])

    def test_private_person_ids_account_ids_and_raw_sources_never_print(self):
        private = 'private-account-secret'
        attr, forecast = attribution(), prediction()
        for value in (attr, forecast):
            value['membership']['assignee']['person_id'] = private
        self.write('attributions', [attr])
        self.write('forecasts', [forecast])
        private_estimate = estimate(setter=private, rationale='private retained rationale')
        private_forecast = prediction(item=private_estimate)
        private_forecast['membership']['assignee']['person_id'] = private
        self.write('estimates', [private_estimate])
        self.write('forecasts', [private_forecast])
        for form in ('text', 'json'):
            code, out, err = self.invoke('--accounting', 'on', '--format', form)
            self.assertEqual((0, ''), (code, err))
            self.assertIn('Jira Display', out)
            for forbidden in (private, 'accountId', 'emailAddress', 'fixture-session', '_budget_binding',
                              'private retained rationale'):
                self.assertNotIn(forbidden, out)

    def test_duplicate_json_keys_refuse_without_echoing_values(self):
        self.paths['records'].write_text('{"version":1,"version":2}', encoding='utf-8')
        code, _, err = self.invoke('--accounting', 'on')
        self.assertEqual(2, code)
        self.assertNotIn(str(self.paths['records']), err)

    def test_missing_metadata_is_unknown_and_never_refreshes_jira(self):
        self.paths.pop('attributions')
        self.paths.pop('forecasts')
        code, out, _ = self.invoke('--accounting', 'on', '--format', 'json')
        self.assertEqual(0, code)
        value = json.loads(out)
        self.assertEqual('UNKNOWN', value['persons'][0]['status'])
        self.assertIsNone(value['persons'][0]['baseline_forecast']['first']['tokens'])

    def test_unknown_and_zero_have_different_totals(self):
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute('UPDATE model_runs SET actual_tokens=NULL')
        code, out, _ = self.invoke('--accounting', 'on', '--format', 'json')
        self.assertEqual(0, code)
        self.assertIsNone(json.loads(out)['projects'][0]['usage']['actual_tokens'])
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute('UPDATE model_runs SET actual_tokens=0')
        self.assertEqual(0, json.loads(self.invoke('--accounting', 'on', '--format', 'json')[1])
                         ['projects'][0]['usage']['actual_tokens'])
