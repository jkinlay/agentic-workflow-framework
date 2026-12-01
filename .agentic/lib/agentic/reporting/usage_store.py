"""Dormant protected forecast metadata, independent of the accounting ledger.

Only trusted controller infrastructure may own this file, outside every worker
checkout. Path checks and SQLite triggers are defense in depth, not an OS access
boundary or authentication. No runtime imports or automatic migrations enroll it.
Explicit migration supports empty databases only; unknown versions refuse.
SQLite FULL synchronous transactions retain preparations, receipt bindings and
ordered immutable record chains. Readers never initialize or migrate state.
"""
from contextlib import contextmanager
from copy import deepcopy
import sqlite3

from .. import ValidationError
from ..budget_enrollment import ProtectedDatabase
from ..canonical import canonical, loads, timestamp
from ..controller_state import restrict_state_permissions
from .delivery import require
from .usage_contracts import (record_digest, validate_chain, validate_estimate,
                              validate_forecast)


SCHEMA_VERSION = 1
APPLICATION_ID = 0x41574646
VALIDATORS = {'ticket_estimate': validate_estimate, 'token_forecast': validate_forecast}
TABLES = (
    'CREATE TABLE usage_preparations (creation_id TEXT PRIMARY KEY, payload TEXT NOT NULL)',
    'CREATE TABLE usage_bindings (creation_id TEXT PRIMARY KEY, ticket_identity TEXT UNIQUE NOT NULL, '
    'issue_identity TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)',
    'CREATE TABLE usage_calibrations (record_id TEXT PRIMARY KEY, payload TEXT NOT NULL)',
    'CREATE TABLE usage_records (scope_digest TEXT NOT NULL, kind TEXT NOT NULL, revision INTEGER NOT NULL, '
    'record_id TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(scope_digest,kind,revision), '
    'UNIQUE(kind,record_id))',
)
TRIGGERS = tuple(
    f'CREATE TRIGGER {table}_no_{action.lower()} BEFORE {action} ON {table} '
    "BEGIN SELECT RAISE(ABORT,'immutable forecast metadata'); END"
    for table in ('usage_preparations', 'usage_bindings', 'usage_records', 'usage_calibrations')
    for action in ('UPDATE', 'DELETE')) + (
    "CREATE TRIGGER usage_records_order BEFORE INSERT ON usage_records "
    "WHEN NEW.revision != (SELECT count(*)+1 FROM usage_records "
    "WHERE scope_digest=NEW.scope_digest AND kind=NEW.kind) "
    "BEGIN SELECT RAISE(ABORT,'forecast revision order'); END",
    "CREATE TRIGGER usage_records_no_replace BEFORE INSERT ON usage_records "
    "WHEN EXISTS (SELECT 1 FROM usage_records WHERE (kind=NEW.kind AND record_id=NEW.record_id) "
    "OR (scope_digest=NEW.scope_digest AND kind=NEW.kind AND revision=NEW.revision)) "
    "BEGIN SELECT RAISE(ABORT,'immutable forecast record'); END",
    "CREATE TRIGGER usage_calibrations_no_replace BEFORE INSERT ON usage_calibrations "
    "WHEN EXISTS (SELECT 1 FROM usage_calibrations WHERE record_id=NEW.record_id) "
    "BEGIN SELECT RAISE(ABORT,'immutable forecast calibration'); END",
    "CREATE TRIGGER usage_preparations_no_replace BEFORE INSERT ON usage_preparations "
    "WHEN EXISTS (SELECT 1 FROM usage_preparations WHERE creation_id=NEW.creation_id) "
    "BEGIN SELECT RAISE(ABORT,'immutable preparation'); END",
    "CREATE TRIGGER usage_bindings_no_replace BEFORE INSERT ON usage_bindings "
    "WHEN EXISTS (SELECT 1 FROM usage_bindings WHERE creation_id=NEW.creation_id "
    "OR ticket_identity=NEW.ticket_identity OR issue_identity=NEW.issue_identity) "
    "BEGIN SELECT RAISE(ABORT,'immutable creation binding'); END",
)


def _schema(db):
    require(db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
            and db.execute('PRAGMA application_id').fetchone()[0] == APPLICATION_ID,
            'USAGE_STORE_VERSION')
    expected = set(TABLES + TRIGGERS)
    actual = {r[0] for r in db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")}
    require(actual == expected, 'USAGE_STORE_SCHEMA')


@contextmanager
def _connection(database, *, create=False, write=False):
    database.validate_path()
    for suffix in ('-journal', '-wal', '-shm'):
        ProtectedDatabase(str(database.path) + suffix, database.worktree_roots).validate_path()
    if create:
        database.path.parent.mkdir(parents=True, exist_ok=True)
    else:
        require(database.path.is_file(), 'USAGE_STORE_MIGRATION_REQUIRED')
    if not (write or create):
        from .usage_entry import _sqlite_header
        _sqlite_header(database.path, 'USAGE_STORE_JOURNAL_MODE')
    db = sqlite3.connect(database.path.as_uri() + ('?mode=rwc' if create else
                         '?mode=rw' if write else '?mode=ro'), uri=True,
                         isolation_level=None, timeout=30)
    try:
        db.execute('PRAGMA temp_store=MEMORY')
        if write or create:
            restrict_state_permissions(database.path)
            db.execute('PRAGMA synchronous=FULL')
            require(db.execute('PRAGMA journal_mode').fetchone()[0] == 'delete',
                    'USAGE_STORE_JOURNAL_MODE')
        else:
            db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN IMMEDIATE' if write or create else 'BEGIN')
        try:
            yield db
            db.execute('COMMIT')
        except BaseException:
            db.execute('ROLLBACK')
            raise
    except sqlite3.OperationalError as exc:
        if not (write or create) and getattr(exc, 'sqlite_errorcode', None) in (
                sqlite3.SQLITE_READONLY_RECOVERY, sqlite3.SQLITE_READONLY_ROLLBACK):
            raise ValidationError('USAGE_STORE_RECOVERY_REQUIRED') from exc
        raise
    finally:
        db.close()


def migrate(path, *, worktree_roots=()):
    """Explicit host-only migration; future/foreign schemas are never repaired."""
    database = ProtectedDatabase(path, worktree_roots)
    with _connection(database, create=True) as db:
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version == 0:
            require(not db.execute('SELECT 1 FROM sqlite_master').fetchone()
                    and db.execute('PRAGMA application_id').fetchone()[0] in (0, APPLICATION_ID),
                    'USAGE_STORE_NONEMPTY_LEGACY')
            for statement in TABLES + TRIGGERS:
                db.execute(statement)
            db.execute(f'PRAGMA application_id={APPLICATION_ID}')
            db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
        _schema(db)
    return SCHEMA_VERSION


def _identity(scope, field):
    return canonical({k: scope[k] for k in ('project_id', 'repository_id', 'tenant_id', field)}).decode('utf-8')


def _history(db, scope, kind):
    records = db.execute('SELECT payload FROM usage_records WHERE scope_digest=? AND kind=? '
                         'ORDER BY revision', (record_digest(scope), kind))
    return validate_chain([loads(row[0]) for row in records], VALIDATORS[kind])


def _insert_record(db, record):
    kind = record['kind']
    value = VALIDATORS[kind](record)
    old = db.execute('SELECT payload FROM usage_records WHERE kind=? AND record_id=?',
                     (kind, value['record_id'])).fetchone()
    if old is not None:
        require(loads(old[0]) == value, 'USAGE_STORE_IMMUTABLE_RECORD')
        return
    chain = _history(db, value['scope'], kind)
    validate_chain([*chain, value], VALIDATORS[kind])
    db.execute('INSERT INTO usage_records VALUES (?,?,?,?,?)',
               (record_digest(value['scope']), kind, value['revision'], value['record_id'], canonical(value).decode('utf-8')))


def _append(db, estimate, forecast):
    estimate, forecast = validate_estimate(estimate), validate_forecast(forecast)
    require(estimate['scope'] == forecast['scope'] and forecast['estimate_id'] == estimate['record_id']
            and forecast['estimate_digest'] == record_digest(estimate)
            and timestamp(estimate['made_at']) <= timestamp(forecast['made_at']),
            'USAGE_STORE_ESTIMATE_BINDING')
    binding = db.execute('SELECT payload FROM usage_bindings WHERE creation_id=?',
                         (estimate['scope']['creation_id'],)).fetchone()
    require(binding is not None and loads(binding[0])['scope'] == estimate['scope'],
            'USAGE_STORE_CREATION_REQUIRED')
    _insert_record(db, estimate)
    _insert_record(db, forecast)


def _calibration(db, forecast, value):
    old = db.execute('SELECT payload FROM usage_calibrations WHERE record_id=?',
                     (forecast['record_id'],)).fetchone()
    if value is None and old is not None:
        value = loads(old[0])
    require(value is not None and record_digest(value) == forecast['settings_digest'],
            'USAGE_STORE_CALIBRATION_REQUIRED')
    require(old is None or loads(old[0]) == value, 'USAGE_STORE_CALIBRATION_CONFLICT')
    if old is None:
        db.execute('INSERT INTO usage_calibrations VALUES (?,?)',
                   (forecast['record_id'], canonical(value).decode('utf-8')))


class ForecastStore(ProtectedDatabase):
    """Lazy protected store; callers explicitly migrate before the first write."""
    def recover(self):
        """Trusted writer rolls back a hot journal under SQLite's own lock.

        BEGIN IMMEDIATE obtains the store's write lock before schema reads.
        Existing valid stores only: recovery never initializes or migrates them.
        Repeated recovery preserves every committed preparation and record.
        """
        with _connection(self, write=True) as db:
            _schema(db)

    def _read(self, query, parameters=()):
        with _connection(self) as db:
            _schema(db)
            row = db.execute(query, parameters).fetchone()
            return loads(row[0]) if row else None

    def preparation(self, creation_id):
        return self._read('SELECT payload FROM usage_preparations WHERE creation_id=?', (creation_id,))

    def calibration(self, record_id):
        return self._read('SELECT payload FROM usage_calibrations WHERE record_id=?', (record_id,))

    def retain_preparation(self, value):
        with _connection(self, write=True) as db:
            _schema(db)
            key = value['estimate']['scope']['creation_id']
            old = db.execute('SELECT payload FROM usage_preparations WHERE creation_id=?', (key,)).fetchone()
            require(old is None or loads(old[0]) == value, 'USAGE_STORE_PREPARATION_CONFLICT')
            if old is None:
                db.execute('INSERT INTO usage_preparations VALUES (?,?)', (key, canonical(value).decode('utf-8')))
        return deepcopy(value)

    def bind(self, receipt, estimate, forecast):
        with _connection(self, write=True) as db:
            _schema(db)
            prior = db.execute('SELECT payload FROM usage_preparations WHERE creation_id=?',
                               (receipt['creation_id'],)).fetchone()
            require(prior is not None and record_digest(loads(prior[0])) == receipt['preparation_digest'],
                    'USAGE_STORE_PREPARATION_BINDING')
            prepared = loads(prior[0])
            expected_estimate, expected_forecast = deepcopy(prepared['estimate']), deepcopy(prepared['forecast'])
            expected_estimate['scope'] = deepcopy(receipt['scope'])
            expected_forecast['scope'] = deepcopy(receipt['scope'])
            expected_forecast['estimate_digest'] = record_digest(expected_estimate)
            require(estimate == expected_estimate and forecast == expected_forecast,
                    'USAGE_STORE_PREPARED_BYTES_REQUIRED')
            old = db.execute('SELECT payload FROM usage_bindings WHERE creation_id=?',
                             (receipt['creation_id'],)).fetchone()
            require(old is None or loads(old[0]) == receipt, 'USAGE_STORE_RECEIPT_CONFLICT')
            if old is None:
                scope = receipt['scope']
                for column, field in (('ticket_identity', 'ticket_id'), ('issue_identity', 'issue_id')):
                    require(not db.execute(f'SELECT 1 FROM usage_bindings WHERE {column}=?',
                                           (_identity(scope, field),)).fetchone(), 'USAGE_STORE_TICKET_CONFLICT')
                db.execute('INSERT INTO usage_bindings VALUES (?,?,?,?)', (receipt['creation_id'],
                    _identity(scope, 'ticket_id'), _identity(scope, 'issue_id'), canonical(receipt).decode('utf-8')))
            _append(db, estimate, forecast)
            _calibration(db, forecast, prepared['rate_inputs'])
        return dict(estimates=[deepcopy(estimate)], forecasts=[deepcopy(forecast)])

    def append(self, estimate, forecast, *, calibration=None):
        with _connection(self, write=True) as db:
            _schema(db)
            _append(db, estimate, forecast)
            _calibration(db, forecast, calibration)
        return deepcopy(forecast)

    def snapshot(self):
        """One consistent read-only snapshot, directly consumable by usage reports."""
        with _connection(self) as db:
            _schema(db)
            require(db.execute('PRAGMA quick_check').fetchone()[0] == 'ok', 'USAGE_STORE_INTEGRITY')
            result = dict(estimates=[], forecasts=[])
            groups = db.execute('SELECT DISTINCT scope_digest,kind FROM usage_records ORDER BY scope_digest,kind')
            for scope_digest, kind in groups:
                require(kind in VALIDATORS, 'USAGE_STORE_RECORD_KIND')
                rows = db.execute('SELECT payload FROM usage_records WHERE scope_digest=? AND kind=? '
                                  'ORDER BY revision', (scope_digest, kind))
                chain = validate_chain([loads(row[0]) for row in rows], VALIDATORS[kind])
                require(all(record_digest(r['scope']) == scope_digest for r in chain), 'USAGE_STORE_SCOPE')
                result['estimates' if kind == 'ticket_estimate' else 'forecasts'].extend(chain)
            estimates = {r['record_id']: r for r in result['estimates']}
            for value in result['forecasts']:
                e = estimates.get(value['estimate_id'])
                require(e is not None and record_digest(e) == value['estimate_digest']
                        and e['scope'] == value['scope'], 'USAGE_STORE_ESTIMATE_BINDING')
                calibration = db.execute('SELECT payload FROM usage_calibrations WHERE record_id=?',
                                         (value['record_id'],)).fetchone()
                require(calibration is not None and record_digest(loads(calibration[0])) == value['settings_digest'],
                        'USAGE_STORE_CALIBRATION_REQUIRED')
            return result
