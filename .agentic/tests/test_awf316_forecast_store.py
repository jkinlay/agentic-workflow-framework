"""Dormant creation/store regressions; all observations are synthetic doubles."""
from contextlib import closing
from copy import deepcopy
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import source_only  # noqa: F401
from agentic import ValidationError
from agentic.reporting.usage_contracts import record_digest
from agentic.reporting.usage_creation import CreationCoordinator
from agentic.reporting.usage_store import ForecastStore, migrate
from agentic.reporting.usage_sections import attributed_report
from test_awf316_usage_metadata import SCOPE, START, LATER, estimate, member, sample
from test_awf316_usage_reports import run, ticket


def verified(request):
    return dict(status='VERIFIED', request=deepcopy(request), evidence_id='synthetic-host-evidence')


class ForecastStoreTests(unittest.TestCase):
    def test_readers_refuse_wal_before_open_without_creating_sidecars(self):
        self.prepare()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual('wal', db.execute('PRAGMA journal_mode=WAL').fetchone()[0])
        before = {p: p.read_bytes() for p in self.path.parent.iterdir()}
        for reader in (self.store.snapshot, lambda: self.store.preparation('create-1'),
                       lambda: self.store.calibration('forecast-1')):
            with self.subTest(reader=reader), patch('sqlite3.connect', side_effect=AssertionError('reader opened WAL')):
                with self.assertRaisesRegex(ValidationError, 'USAGE_STORE_JOURNAL_MODE'):
                    reader()
            self.assertEqual(before, {p: p.read_bytes() for p in self.path.parent.iterdir()})

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'metadata.sqlite3'
        self.store = ForecastStore(self.path)
        self.coordinator = CreationCoordinator(self.store, verify_cohort=verified, verify_creation=verified)

    def prepare(self, samples=None, **changes):
        values = dict(estimate=estimate(), membership=member(), made_at=START,
                      samples=[sample()] if samples is None else samples)
        values.update(changes)
        return self.coordinator.prepare(**values)

    def receipt(self, prepared, **changes):
        value = dict(kind='ticket_created', version=1, creation_id=SCOPE['creation_id'],
                     preparation_digest=record_digest(prepared), scope=SCOPE,
                     created_at=START, observed_at=LATER, evidence_id='creation-observation')
        value.update(changes)
        return value

    def bind(self, prepared=None):
        prepared = self.prepare() if prepared is None else prepared
        return self.coordinator.bind(self.receipt(prepared))

    def test_lazy_and_empty_migration_is_explicit_idempotent(self):
        self.assertFalse(self.path.exists())
        with self.assertRaises(ValidationError):
            self.store.snapshot()
        self.assertFalse(self.path.exists())
        self.assertEqual(migrate(self.path), 1)
        self.assertEqual(migrate(self.path), 1)
        self.assertEqual(self.store.snapshot(), dict(estimates=[], forecasts=[]))

    def test_future_migration_refuses_without_change(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('PRAGMA user_version=99')
        before = self.path.read_bytes()
        with self.assertRaises(ValidationError):
            migrate(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_nonempty_unversioned_database_refuses(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE foreign_data(value TEXT)')
        before = self.path.read_bytes()
        with self.assertRaises(ValidationError):
            migrate(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_protected_path_excludes_checkout_and_other_worker_roots(self):
        with self.assertRaises(ValidationError):
            migrate(Path(__file__).resolve().parents[1] / 'must-not-create.sqlite3')
        with self.assertRaises(ValidationError):
            migrate(self.path, worktree_roots=[self.path.parent])

    def test_prepare_retry_preserves_first_and_no_ticket_records(self):
        first = self.prepare()
        self.assertEqual(self.prepare(), first)
        self.assertEqual(self.store.snapshot(), dict(estimates=[], forecasts=[]))
        self.assertEqual(first['forecast']['method'], 'ROUGH')
        self.assertEqual(first['forecast']['tokens'], 200)
        self.assertIn('measured', first['forecast']['basis'])
        changed = estimate(time_value=3)
        with self.assertRaises(ValidationError):
            self.prepare(estimate=changed)
        self.assertEqual(self.store.preparation(SCOPE['creation_id']), first)

    def test_receipt_binding_retry_restart_is_idempotent(self):
        first = self.prepare()
        result = self.bind(first)
        restarted = CreationCoordinator(ForecastStore(self.path), verify_creation=verified)
        self.assertEqual(restarted.bind(self.receipt(first)), result)
        self.assertEqual(len(self.store.snapshot()['forecasts']), 1)

    def test_provisional_identifiers_bind_without_recalculating(self):
        provisional = dict(SCOPE, issue_id='pending-issue', ticket_id='pending-ticket')
        prepared = self.prepare(estimate=estimate(scope=provisional))
        result = self.bind(prepared)
        self.assertEqual(result['forecasts'][0]['scope'], SCOPE)
        self.assertEqual(result['forecasts'][0]['tokens'], prepared['forecast']['tokens'])
        self.assertEqual(self.store.preparation(SCOPE['creation_id']), prepared)

    def test_receipt_mismatches_and_intake_are_not_creation(self):
        first = self.prepare()
        for changes in (dict(kind='intake_assignment'), dict(preparation_digest='f' * 64),
                        dict(scope=dict(SCOPE, tenant_id='other')),
                        dict(created_at='2026-10-01T10:00:00Z')):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                self.coordinator.bind(self.receipt(first, **changes))
        self.assertEqual(self.store.snapshot()['forecasts'], [])
        self.bind(first)
        with self.assertRaises(ValidationError):
            self.coordinator.bind(self.receipt(first, scope=dict(SCOPE, ticket_id='T-2')))

    def test_same_ticket_or_issue_cannot_bind_second_creation(self):
        self.bind()
        for scope in (dict(SCOPE, creation_id='create-2'),
                      dict(SCOPE, ticket_id='T-2', creation_id='create-3')):
            prepared = self.prepare(estimate=estimate('estimate-other', scope=scope))
            receipt = self.receipt(prepared, creation_id=scope['creation_id'], scope=scope)
            with self.assertRaises(ValidationError):
                self.coordinator.bind(receipt)

    def test_binding_cannot_turn_calibration_sample_into_created_ticket(self):
        prepared = self.prepare()
        with self.assertRaises(ValidationError):
            self.coordinator.bind(self.receipt(prepared,
                scope=dict(SCOPE, issue_id='hi-0', ticket_id='H-0')))
        self.assertEqual(self.store.snapshot()['forecasts'], [])

    def test_missing_or_mismatched_host_verification_refuses(self):
        with self.assertRaises(ValidationError):
            CreationCoordinator(self.store).prepare(estimate=estimate(), membership=member(),
                made_at=START, samples=[sample()])
        prepared = self.prepare()
        with self.assertRaises(ValidationError):
            CreationCoordinator(self.store).bind(self.receipt(prepared))
        bad = lambda request: dict(verified(request), request={})
        with self.assertRaises(ValidationError):
            CreationCoordinator(self.store, verify_creation=bad).bind(self.receipt(prepared))

    def test_unavailable_without_measured_cohort_and_no_default_rate(self):
        for samples in ([], [sample(actual_tokens=None)],
                        [sample(completed_at=LATER)],
                        [dict(sample(), comparison_key='other-cohort')]):
            with self.subTest(samples=samples):
                item = self.coordinator.preview(estimate=estimate(), membership=member(),
                                               made_at=START, samples=samples)
                self.assertEqual(item['forecast']['method'], 'UNAVAILABLE')
                self.assertIsNone(item['forecast']['tokens'])
        self.assertFalse(self.path.exists())

    def test_unavailable_is_retained_and_reported_as_unknown(self):
        prepared = self.prepare(samples=[])
        snapshot = self.bind(prepared)
        result = attributed_report([run()], [ticket()], **snapshot,
            project_id='p1', repository_id='repo', tenant_id='tenant')
        self.assertIsNone(result['tickets'][0]['forecast_history']['first_tokens'])
        self.assertEqual(snapshot['forecasts'][0]['method'], 'UNAVAILABLE')

    def test_rough_revision_retains_verified_cohort_evidence(self):
        self.bind()
        e = estimate('estimate-2', made_at=LATER, previous=[estimate()])
        forecast = self.coordinator.revise(estimate=e, membership=member(), made_at=LATER,
                                            samples=[sample(n) for n in range(2)])
        inputs = ForecastStore(self.path).calibration(forecast['record_id'])
        self.assertEqual(len(inputs['samples']), 2)
        self.assertEqual(inputs['evidence_id'], 'synthetic-host-evidence')
        self.assertEqual(record_digest(inputs), forecast['settings_digest'])

    def test_threshold_switch_is_appended_and_first_forecast_survives(self):
        first = self.prepare(samples=[sample(n) for n in range(9)])
        baseline = self.bind(first)['forecasts'][0]
        self.assertEqual(baseline['method'], 'ROUGH')
        updated_estimate = estimate('estimate-2', made_at=LATER, previous=[estimate()])
        revision = self.coordinator.revise(estimate=updated_estimate, membership=member(),
            made_at=LATER, samples=[sample(n) for n in range(10)])
        self.assertEqual(revision['method'], 'MEASURED')
        self.assertEqual(revision['sample_count'], 10)
        snapshot = self.store.snapshot()
        self.assertEqual(snapshot['forecasts'][0], baseline)
        self.assertEqual(len(snapshot['forecasts']), 2)
        self.assertEqual(len(self.store.calibration(revision['record_id'])['samples']), 10)
        self.assertEqual(self.coordinator.revise(estimate=updated_estimate, membership=member(),
            made_at=LATER, samples=[sample(n) for n in range(10)]), revision)

    def test_revision_rejects_edit_fork_gap_and_backward_time(self):
        first = self.bind()['forecasts'][0]
        e = self.store.snapshot()['estimates'][0]
        for change in (dict(tokens=999), dict(revision=3),
                       dict(record_id='fork'), dict(made_at='2026-10-01T10:00:00Z',
                                                   calibration_cutoff='2026-10-01T10:00:00Z')):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                self.store.append(e, dict(first, **change))
        self.assertEqual(self.store.snapshot()['forecasts'], [first])

    def test_sql_update_delete_and_replace_refuse(self):
        self.bind()
        with closing(sqlite3.connect(self.path)) as db:
            for table in ('usage_preparations', 'usage_bindings', 'usage_records', 'usage_calibrations'):
                for statement in (f'DELETE FROM {table}', f'UPDATE {table} SET payload=payload'):
                    with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                        db.execute(statement)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('INSERT OR REPLACE INTO usage_records SELECT * FROM usage_records')
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('INSERT OR REPLACE INTO usage_records '
                           'SELECT scope_digest,kind,revision+1,record_id,payload FROM usage_records')

    def test_transaction_failure_rolls_back_binding_and_both_records(self):
        prepared = self.prepare()
        from agentic.reporting import usage_store
        original = usage_store._insert_record

        def fail_second(db, record):
            original(db, record)
            if record['kind'] == 'token_forecast':
                raise OSError('synthetic interrupted write')

        with patch.object(usage_store, '_insert_record', side_effect=fail_second):
            with self.assertRaises(OSError):
                self.bind(prepared)
        self.assertEqual(self.store.snapshot()['estimates'], [])
        self.assertEqual(len(self.bind(prepared)['forecasts']), 1)

    def test_process_crash_mid_write_restart_has_no_partial_ticket(self):
        prepared = self.prepare()
        script = '''import json, os, sys
sys.path.insert(0, sys.argv[1])
from agentic.reporting import usage_store
from agentic.reporting.usage_creation import CreationCoordinator
original = usage_store._insert_record
def crash(db, record):
    original(db, record)
    os._exit(73)
usage_store._insert_record = crash
def verify(request):
    return dict(status='VERIFIED', request=request, evidence_id='synthetic-host-evidence')
CreationCoordinator(usage_store.ForecastStore(sys.argv[2]), verify_creation=verify).bind(json.loads(sys.argv[3]))
'''
        result = subprocess.run([sys.executable, '-B', '-c', script,
            str(Path(__file__).resolve().parents[1] / 'lib'), str(self.path),
            json.dumps(self.receipt(prepared))], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 73, result.stderr.decode())
        self.assertEqual(ForecastStore(self.path).snapshot()['forecasts'], [])
        self.assertEqual(len(self.bind(prepared)['forecasts']), 1)

    def test_existing_report_reads_store_records_without_writes(self):
        snapshot = self.bind()
        before = self.path.read_bytes()
        report = attributed_report([run()], [ticket()], **self.store.snapshot(),
            project_id='p1', repository_id='repo', tenant_id='tenant')
        self.assertEqual(report['tickets'][0]['forecast_history']['first_tokens'], 200)
        self.assertEqual(snapshot, self.store.snapshot())
        self.assertEqual(before, self.path.read_bytes())

    def crash_with_spilled_calibration(self, *, revise=False):
        """Crash a real SQLite writer after dirty pages reach the database."""
        prepared = self.prepare(samples=[sample(n) for n in range(6000)])
        receipt = self.receipt(prepared)
        if revise:
            self.coordinator.bind(receipt)
        before = self.path.read_bytes()
        script = '''import json, os, sys
sys.path.insert(0, sys.argv[1])
from agentic.reporting import usage_store
from agentic.reporting.usage_creation import CreationCoordinator
original = usage_store._calibration
def crash(db, forecast, value):
    db.execute('PRAGMA cache_size=8')
    db.execute('PRAGMA cache_spill=ON')
    original(db, forecast, value)
    os._exit(73)
usage_store._calibration = crash
def verify(request):
    return dict(status='VERIFIED', request=request, evidence_id='synthetic-host-evidence')
coordinator = CreationCoordinator(usage_store.ForecastStore(sys.argv[2]), verify_creation=verify,
                                  verify_cohort=verify)
arguments = json.load(sys.stdin)
getattr(coordinator, sys.argv[3])(**arguments)
'''
        arguments = dict(receipt=receipt)
        if revise:
            arguments = dict(estimate=estimate('estimate-2', made_at=LATER, previous=[estimate()]),
                membership=member(), made_at=LATER, samples=[sample(n) for n in range(6000)])
        # Large cohorts exceed Windows' command-line limit; pass their bytes via stdin.
        result = subprocess.run([sys.executable, '-B', '-c', script,
            str(Path(__file__).resolve().parents[1] / 'lib'), str(self.path),
            'revise' if revise else 'bind'], input=json.dumps(arguments).encode(),
            capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 73, result.stderr.decode())
        journal = Path(str(self.path) + '-journal')
        self.assertGreater(journal.stat().st_size, 512)
        self.assertEqual(journal.read_bytes()[:8], bytes.fromhex('d9d505f920a163d7'))
        self.assertNotEqual(self.path.read_bytes(), before, 'dirty cache must actually spill')
        return prepared, receipt, arguments

    def test_hot_journal_read_only_snapshot_reports_recovery_without_writes(self):
        self.crash_with_spilled_calibration()
        paths = (self.path, Path(str(self.path) + '-journal'))
        before = {p: p.read_bytes() for p in paths}
        for _ in range(2):
            with self.assertRaisesRegex(ValidationError, 'USAGE_STORE_RECOVERY_REQUIRED'):
                ForecastStore(self.path).snapshot()
            self.assertEqual({p: p.read_bytes() for p in paths}, before)

    def test_hot_journal_coordinator_bind_recovers_before_read_and_retries(self):
        prepared, receipt, _ = self.crash_with_spilled_calibration()
        restarted = CreationCoordinator(ForecastStore(self.path), verify_creation=verified)
        result = restarted.bind(receipt)
        self.assertEqual(restarted.store.snapshot(), result)
        self.assertEqual(restarted.store.preparation(SCOPE['creation_id']), prepared)
        self.assertEqual(restarted.bind(receipt), result)
        self.assertEqual(len(result['forecasts']), 1)
        self.assertEqual(len(restarted.store.calibration(result['forecasts'][0]['record_id'])['samples']), 6000)

    def test_hot_journal_coordinator_revise_recovers_before_snapshot(self):
        prepared, _, arguments = self.crash_with_spilled_calibration(revise=True)
        restarted = CreationCoordinator(ForecastStore(self.path), verify_cohort=verified)
        revision = restarted.revise(**arguments)
        snapshot = restarted.store.snapshot()
        self.assertEqual(snapshot['forecasts'][0], prepared['forecast'])
        self.assertEqual(snapshot['forecasts'][1], revision)
        self.assertEqual(restarted.revise(**arguments), revision)
        self.assertEqual(restarted.store.snapshot(), snapshot)

    def test_recovery_is_locked_idempotent_and_preserves_committed_bytes(self):
        snapshot = self.bind()
        before = self.path.read_bytes()
        from agentic.reporting import usage_store
        schema = usage_store._schema

        def check_locked(db):
            with closing(sqlite3.connect(self.path, timeout=0, isolation_level=None)) as other:
                with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                    other.execute('BEGIN IMMEDIATE')
            schema(db)

        with patch.object(usage_store, '_schema', side_effect=check_locked):
            self.store.recover()
            self.store.recover()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.store.snapshot(), snapshot)

    def test_recovery_never_creates_or_migrates_a_store(self):
        with self.assertRaisesRegex(ValidationError, 'USAGE_STORE_MIGRATION_REQUIRED'):
            self.store.recover()
        self.assertFalse(self.path.exists())
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('PRAGMA user_version=99')
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValidationError, 'USAGE_STORE_VERSION'):
            self.store.recover()
        self.assertEqual(self.path.read_bytes(), before)

    def test_existing_read_only_entry_consumes_exported_store_snapshot(self):
        from awf316_fixtures import bundle, databases
        from agentic.reporting.usage_entry import main
        snapshot = self.bind()
        root = self.path.parent
        ledger, registry = databases(root)
        records = root / 'records.json'
        records.write_text(json.dumps(bundle()), encoding='utf-8')
        args = ['--project-root', str(Path(__file__).resolve().parents[2]),
                '--ledger', str(ledger), '--enrollments', str(registry), '--records', str(records),
                '--accounting', 'on', '--format', 'json']
        for key, values in snapshot.items():
            path = root / (key + '.json')
            path.write_text(json.dumps(values), encoding='utf-8')
            args.extend(['--' + key, str(path)])
        before = {p: p.read_bytes() for p in (self.path, ledger, registry)}
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(args), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result['tickets'][0]['forecast_history']['first_tokens'], 200)
        self.assertEqual(before, {p: p.read_bytes() for p in before})


if __name__ == '__main__':
    unittest.main()
