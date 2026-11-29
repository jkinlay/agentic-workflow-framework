"""Read-only reporting observations over existing controller and routing state."""
from contextlib import contextmanager, ExitStack
from copy import deepcopy
from pathlib import Path
import os
import sqlite3

from .. import ValidationError
from ..budgeting import resolve_settings
from ..budget_enrollment import validate_binding
from ..canonical import loads, timestamp
from ..controller_state import protected_state_path
from .delivery import require


def _usage_image(path, roots):
    """Copy bounded rollback-mode bytes without taking a SQLite read lock."""
    from .usage_entry import _file, _sqlite_header
    path = _file(path, roots)

    def signature(stat):
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)

    def check():
        _sqlite_header(path, 'USAGE_CONSISTENT_SNAPSHOT_REQUIRED')
        for suffix in ('-journal', '-wal', '-shm'):
            sidecar = Path(str(path) + suffix)
            if sidecar.exists():
                _file(sidecar, roots)
                raise ValidationError('USAGE_STORE_RECOVERY_REQUIRED' if suffix == '-journal'
                                      else 'USAGE_CONSISTENT_SNAPSHOT_REQUIRED')

    check()
    before = signature(path.stat())
    with path.open('rb') as stream:
        image = stream.read(64 * 1024 * 1024 + 1)
        held = signature(os.fstat(stream.fileno()))
    require(len(image) <= 64 * 1024 * 1024, 'USAGE_DATABASE_WINDOW_TOO_LARGE')
    check()
    # Windows fstat exposes change-time where stat may expose creation-time;
    # compare their common identity/write fields, and path ctime separately.
    require(before[:4] == held[:4] and before == signature(_file(path, roots).stat()),
            'USAGE_SNAPSHOT_CHANGED')
    return before, image


def _usage_images(paths, roots):
    # Two identical, ordered full collections have a common unchanged interval
    # between them. File identity/timestamps also catch replacement and ABA
    # updates. Writers need no reader locks and may commit with timeout zero.
    # Trusted hosts must preserve file continuity; hostile timestamp restoration
    # is not authenticated by this consistency check.
    for attempt in range(3):
        try:
            first = [_usage_image(path, roots) for path in paths]
            second = [_usage_image(path, roots) for path in paths]
            require(first == second, 'USAGE_SNAPSHOT_CHANGED')
            return [image for _, image in first]
        except ValidationError as exc:
            if str(exc) not in ('USAGE_SNAPSHOT_CHANGED', 'USAGE_STORE_RECOVERY_REQUIRED') or attempt == 2:
                raise


@contextmanager
def _usage_database(image):
    """Validate only private in-memory bytes; SQLite never opens a source."""
    db = sqlite3.connect(':memory:', isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.deserialize(image)
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute('PRAGMA query_only=ON')
        require(db.execute('PRAGMA journal_mode').fetchone()[0] == 'memory',
                'USAGE_CONSISTENT_SNAPSHOT_REQUIRED')
        require(db.execute('PRAGMA quick_check').fetchone()[0] == 'ok', 'USAGE_DATABASE_INTEGRITY')
        yield db
    finally:
        db.close()


def _usage_rows(db, query, parameters=()):
    rows = db.execute(query, parameters).fetchmany(100001)
    require(len(rows) <= 100000, 'USAGE_DATABASE_WINDOW_TOO_LARGE')
    return [dict(row) for row in rows]


def _usage_metadata(db):
    """Validate slice-4 chains and calibration inside the already held read."""
    from .usage_store import _schema, VALIDATORS
    from .usage_contracts import record_digest, validate_chain
    _schema(db)
    rows = _usage_rows(db, 'SELECT scope_digest,kind,payload FROM usage_records '
                           'ORDER BY scope_digest,kind,revision LIMIT 100001')
    chains = {}
    for row in rows:
        require(row['kind'] in VALIDATORS, 'USAGE_STORE_RECORD_KIND')
        chains.setdefault((row['scope_digest'], row['kind']), []).append(loads(row['payload']))
    result = dict(estimates=[], forecasts=[])
    for (scope_digest, kind), records in chains.items():
        chain = validate_chain(records, VALIDATORS[kind])
        require(all(record_digest(r['scope']) == scope_digest for r in chain), 'USAGE_STORE_SCOPE')
        result['estimates' if kind == 'ticket_estimate' else 'forecasts'].extend(chain)
    estimates = {e['record_id']: e for e in result['estimates']}
    for value in result['forecasts']:
        estimate = estimates.get(value['estimate_id'])
        require(estimate is not None and record_digest(estimate) == value['estimate_digest']
                and estimate['scope'] == value['scope'], 'USAGE_STORE_ESTIMATE_BINDING')
        calibration = db.execute('SELECT payload FROM usage_calibrations WHERE record_id=?',
                                 (value['record_id'],)).fetchone()
        require(calibration is not None and record_digest(loads(calibration[0])) == value['settings_digest'],
                'USAGE_STORE_CALIBRATION_REQUIRED')
    return result


def usage_snapshot(*, ledger, enrollments, metadata, operating, records,
                   attributions=(), worktree_roots=(), attribution_store=None):
    """Dormant trusted-host port: one admitted, team-visible usage projection.

    The host supplies protected paths, accepted scope/ticket/coverage records
    and frozen run-start attributions. This validates consistency, not source
    authenticity. OFF or an absent source returns None without opening files;
    present but unusable sources retain a sanitized refusal, never partial joins.
    No ledger/store constructors, recovery, migration or automatic discovery.
    """
    from ..budgeting import protected_state_roots
    from .settings import effective_reporting
    if effective_reporting(operating)['mode'] == 'off':
        return None
    settings = resolve_settings(operating)
    if settings['accounting_enabled'] is not True or any(p is None for p in (ledger, enrollments, metadata)):
        return None
    from .usage_contracts import closed, text
    from .usage_entry import _enrollments
    from .usage_sections import attributed_report
    scope = None
    try:
        records, attributions = deepcopy(records), deepcopy(list(attributions))
        closed(records, {'version', 'scope', 'tickets', 'coverage_start', 'coverage_gaps'})
        require(type(records['version']) is int and records['version'] == 1, 'USAGE_INPUT_VERSION')
        closed(records['scope'], {'project_id', 'repository_id', 'tenant_id'})
        for value in records['scope'].values():
            text(value)
        scope = records['scope']
        require(isinstance(records['tickets'], list) and len(records['tickets']) <= 100000
                and len(attributions) <= 100000, 'USAGE_INPUT_TICKETS')
        roots = protected_state_roots(*worktree_roots)
        images = _usage_images((ledger, enrollments, metadata) + ((attribution_store,) if attribution_store is not None else ()), roots)
        with ExitStack() as stack:
            databases = [stack.enter_context(_usage_database(image)) for image in images]
            ledger_db, enrollment_db, metadata_db = databases[:3]
            if attribution_store is not None:
                from .usage_live import run_attributions
                attributions = [a for a in run_attributions(databases[3])
                                if all(a['scope'][key] == scope[key] for key in scope)]
            rows = _usage_rows(ledger_db, 'SELECT * FROM model_runs WHERE project_id=? ORDER BY run_id LIMIT 100001',
                               (scope['project_id'],))
            bindings = _usage_rows(enrollment_db, 'SELECT run_id,binding FROM budget_enrollments LIMIT 100001')
            _enrollments(rows, bindings, project_id=scope['project_id'])
            retained = _usage_metadata(metadata_db)
        # A store may contain other projects. Only exact admitted scope enters
        # the projection; same-scope unknown ticket identities still refuse.
        retained = {k: [r for r in values if all(r['scope'][f] == scope[f] for f in scope)]
                    for k, values in retained.items()}
        report = attributed_report(rows, records['tickets'], attributions=attributions, **retained,
            coverage_start=records['coverage_start'], coverage_gaps=records['coverage_gaps'], **scope)
        report['scope'].update(scope)
        report.update(trust_basis='Protected canonical ledger, enrollment and metadata; consistency checked; '
                      'source authentication remains the host responsibility', as_of=None,
                      forecast_methods=sorted({r['method'] for t in report['tickets']
                                               for r in t['forecast_history']['revisions']}))
        for ticket in report['tickets']:
            ticket['estimate_history'] = [{k: e[k] for k in
                ('revision', 'made_at', 'time_value', 'time_unit', 'difficulty')}
                for e in ticket['estimate_history']]
        return dict(status='AVAILABLE', scope=deepcopy(scope), report=report)
    except (OSError, sqlite3.Error, ValidationError, ValueError, TypeError, KeyError, OverflowError) as exc:
        # Validation messages from these readers are fixed codes. OS/SQLite
        # text can contain protected paths, so never include it in a report.
        reason = str(exc) if isinstance(exc, ValidationError) and str(exc).startswith('USAGE_') else 'USAGE_SNAPSHOT_UNAVAILABLE'
        return dict(status='UNAVAILABLE', scope=deepcopy(scope), reason=reason)


@contextmanager
def read_database(path, worktree_roots=()):
    require(Path(path).is_file(), 'REPORT_STATE_UNAVAILABLE')
    path = protected_state_path(path, worktree_roots)
    require(path.is_file(), 'REPORT_STATE_UNAVAILABLE')
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute('PRAGMA query_only=ON')
        require(db.execute('PRAGMA quick_check').fetchone()[0] == 'ok', 'REPORT_STATE_INTEGRITY')
        db.execute('BEGIN')
        yield db
        db.execute('ROLLBACK')
    finally:
        db.close()


def attributed_accounting(path, operating, project_id, *, worktree_roots=()):
    """No ledger constructor/migration, enrollment, reservation or settlement.

    Canonical model_runs' authenticated enrollment binding is required. Legacy,
    controller and independently spawned runs cannot enter these report totals.
    Aggregate actual tokens are retained without inventing input/output splits.
    """
    unavailable = dict(status='UNAVAILABLE', consumed=None, known_tokens=None,
                       reason='ACCOUNTING_OFF_OR_UNKNOWN', coverage=None)
    settings = resolve_settings(operating)
    if settings['accounting_enabled'] is not True or 'legacy_behavior' in settings or path is None:
        return unavailable
    try:
        with read_database(path, worktree_roots) as db:
            rows = db.execute('SELECT * FROM model_runs WHERE project_id=? LIMIT 100001', (project_id,)).fetchall()
        require(len(rows) <= 100000, 'REPORT_ACCOUNTING_WINDOW_TOO_LARGE')
        admitted = []
        for row in rows:
            request = loads(row['request'])
            mode, binding = request.get('_budgeting'), request.get('_budget_binding')
            if not isinstance(mode, dict) or mode.get('accounting_enabled') is not True or mode.get('attributable') is not True:
                continue
            try:
                validate_binding(binding)
            except ValidationError:
                continue
            require(binding['project_id'] == project_id and binding['run_id'] == row['run_id'] and
                    binding['ticket_id'] == row['ticket_id'] and binding['role'] == row['role'] and
                    binding['session_id'] == row['agent_id'], 'REPORT_ACCOUNTING_ATTRIBUTION_MISMATCH')
            admitted.append(row)
        known = [r for r in admitted if r['actual_tokens'] is not None]
        require(all(type(r['actual_tokens']) is int and r['actual_tokens'] >= 0 for r in known), 'REPORT_ACCOUNTING_USAGE_INVALID')
        total = sum(r['actual_tokens'] for r in known)
        complete = bool(admitted) and len(known) == len(admitted)
        observations = []
        for row in admitted:
            outcome = loads(row['outcome']) if row['outcome'] else {}
            observations.append(dict(id=row['run_id'], agent=row['agent_id'], ticket=row['ticket_id'],
                role=row['role'], total=row['actual_tokens'],
                model=outcome.get('actual_model') or 'Unknown: actual model unavailable', outcome=row['status']))
        unknown_tickets = {r['ticket_id'] for r in admitted if r['actual_tokens'] is None}
        return dict(status='AVAILABLE' if complete else 'PARTIAL' if admitted else 'UNAVAILABLE',
                    consumed=total if complete else None, known_tokens=total if known else None,
                    coverage=dict(observed=len(known), enrolled=len(admitted)),
                    unknown_runs=[r['run_id'] for r in admitted if r['actual_tokens'] is None],
                    observations=observations, enrolled=sorted({r['agent_id'] for r in admitted}),
                    complete_tickets=sorted({r['ticket_id'] for r in known} - unknown_tickets),
                    reason=None if complete else 'ATTRIBUTED_USAGE_INCOMPLETE',
                    components='UNAVAILABLE', source='canonical routing ledger; read only')
    except (OSError, sqlite3.Error, ValidationError, ValueError, KeyError):
        return unavailable


def collect_sources(binding, now, observe, verify):
    """Closed independent source evidence; missing input stays unavailable."""
    if observe is None and verify is None:
        return {}
    require(callable(observe) and callable(verify), 'REPORT_SOURCE_PORTS_REQUIRED')
    from .bounded import source_timeout
    source_timeout()
    request = dict(binding=deepcopy(binding), observed_at=now)
    value = observe(deepcopy(request))
    require(isinstance(value, dict) and set(value) == {
        'binding', 'observed_at', 'records', 'owner_actions', 'authentication'}, 'REPORT_SOURCE_ENVELOPE_INVALID')
    require(value['binding'] == binding and value['observed_at'] == now, 'REPORT_SOURCE_BINDING_MISMATCH')
    auth = value['authentication']
    require(isinstance(auth, dict) and set(auth) == {'evidence_id'} and isinstance(auth['evidence_id'], str)
            and bool(auth['evidence_id']), 'REPORT_SOURCE_AUTHENTICATION_REQUIRED')
    snapshot = {k: deepcopy(v) for k, v in value.items() if k != 'authentication'}
    require(verify(deepcopy(auth), deepcopy(request)) == dict(status='VERIFIED', evidence_id=auth['evidence_id'],
                                                            snapshot=snapshot), 'REPORT_SOURCE_VERIFIER_MISMATCH')
    result = dict(records=deepcopy(value['records']), owner_actions=deepcopy(value['owner_actions']))
    # Only the independently verified envelope can supply baseline events.
    # The event must bind this exact scope and approved revision, with the
    # same approval evidence in both the source record and event projection.
    records = value['records']
    if isinstance(records, dict) and records.get('binding') == binding and records.get('created_at') == now:
        from .events import approval_event, withdrawal_event
        revision, approval = records.get('baseline_revision'), records.get('owner_approval')
        sources = records.get('sources', [])
        if (isinstance(revision, str) and revision and isinstance(approval, dict)
                and approval.get('revision') == revision
                and approval.get('evidence_id') and any(s.get('field') == 'tickets' for s in sources)
                and all(s.get('stale') is False and s.get('observed_at') is not None
                        and timestamp(s['observed_at']) <= timestamp(now) for s in sources)):
            if approval.get('verified') is True and approval.get('status') != 'REVOKED':
                notice = approval_event(binding['scope_revision'], revision, approval)
                if records.get('review') == notice:
                    result['baseline_approval'] = notice
            elif approval.get('verified') is False and approval.get('status') == 'REVOKED':
                notice = withdrawal_event(binding['scope_revision'], revision, approval)
                if records.get('review') == dict(kind=notice['kind'], revision=revision,
                                               evidence_id=approval['evidence_id']):
                    result['baseline_withdrawal'] = notice
    if isinstance(value['records'], dict) and 'source_coverage' in value['records']:
        result['source_coverage'] = deepcopy(value['records']['source_coverage'])
    if isinstance(value['records'], dict) and 'readiness_candidates' in value['records']:
        result['readiness_candidates'] = deepcopy(value['records']['readiness_candidates'])
    return result


def collect_review_corrections(store, binding, now, observe):
    """Re-observe notices that actually landed, independently per destination.

    Durable review records and channel evidence seed this set, including partial
    batch delivery. Unavailable observations never mean readiness withdrawal.
    Each delivered correction can seed one restoration occurrence. Subsequent
    withdrawals follow that restoration's delivery, leaving all attempts intact.
    Reply delivery IDs are receipts; the immutable intent retains the original
    channel root for every later correction and restoration in that thread.
    """
    from ..canonical import loads, fingerprint, timestamp
    from ..review_batching import _candidate, _OBSERVATION_KEYS, _observation_valid
    from .bounded import source_timeout
    from .delivery import DeliveryOutbox
    notices = []
    checked = {}
    cursor_key = 'report-review-correction-cursor:' + fingerprint('reporting-scope', binding)
    selected = None
    with store.connection() as db:
        cursor = db.execute('SELECT value FROM controller_meta WHERE key=?', (cursor_key,)).fetchone()
        cursor = int(cursor[0]) if cursor else 0
        rows = db.execute("SELECT rowid,payload_json FROM controller_reports WHERE kind='final-human-review' ORDER BY rowid").fetchall()
        rows = [r for r in rows if r[0] > cursor] + [r for r in rows if r[0] <= cursor]
        for row in rows:
            report = loads(row[1])
            if any(report['binding'][k] != binding[k] for k in ('project', 'repository')) or 'review_batch' not in report:
                continue
            scope_changed = report['binding'] != binding
            for delivery_id in report['delivery_ids']:
                intent, state = DeliveryOutbox._load(db, delivery_id)
                correction_id = fingerprint('report-review-correction-1', delivery_id)
                if state['status'] != 'DELIVERED':
                    continue
                correction = db.execute('SELECT payload_json FROM controller_reports WHERE report_id=?',
                                        (correction_id,)).fetchone()
                restoring = correction is not None
                restoration_id = fingerprint('report-review-restoration-1', correction_id)
                if restoring:
                    if scope_changed:
                        continue  # Old-scope readiness cannot be restored.
                    correction = loads(correction[0])
                    if db.execute('SELECT 1 FROM controller_reports WHERE report_id=?', (restoration_id,)).fetchone():
                        continue
                    if not all(DeliveryOutbox._load(db, d)[1]['status'] == 'DELIVERED'
                               for d in correction['delivery_ids']):
                        continue
                require(scope_changed or callable(observe), 'REPORT_REVIEW_OBSERVER_UNAVAILABLE')
                # Rotate one delivered batch per cycle; a growing archive must
                # not exhaust source collection or starve new presentations.
                if selected is not None and selected != row[0]:
                    continue
                selected = row[0]
                invalid = ([dict(reason='SCOPE_CHANGED', withdrawn=report['binding'], current=deepcopy(binding))]
                           if scope_changed else [])
                for member in ([] if scope_changed else report['review_batch']['members']):
                    source_timeout()
                    prior = _candidate(member['candidate'])
                    candidate_id = fingerprint('report-review-observation', prior)
                    if candidate_id not in checked:
                        checked[candidate_id] = observe(deepcopy(prior), now)
                    current = checked[candidate_id]
                    source_timeout()
                    require(isinstance(current, dict) and set(current) == _OBSERVATION_KEYS,
                            'REPORT_REVIEW_OBSERVATION_UNAVAILABLE')
                    candidate = _candidate(current['candidate'])
                    require((candidate['repository_id'], candidate['pull_request']) ==
                            (prior['repository_id'], prior['pull_request']) and
                            timestamp(current['observed_at']) == timestamp(now) < timestamp(current['expires_at']),
                            'REPORT_REVIEW_OBSERVATION_UNAVAILABLE')
                    if not _observation_valid(current, prior, timestamp(now)):
                        invalid.append(dict(withdrawn=prior, current=current))
                if restoring and not invalid:
                    readback = next(h for h in reversed(state['history']) if h.get('status') == 'DELIVERED')
                    notices.append(dict(id=restoration_id, prior_report=correction_id,
                        correction_id=correction_id, delivery_id=delivery_id, binding=intent['binding'],
                        thread_id=intent.get('thread_id') or readback['message_id'], restored=True,
                        review_batch=deepcopy(report['review_batch'])))
                elif invalid and not restoring:
                    readback = next(h for h in reversed(state['history']) if h.get('status') == 'DELIVERED')
                    notices.append(dict(id=correction_id, prior_report=report['report_id'],
                        delivery_id=delivery_id, binding=intent['binding'],
                        thread_id=intent.get('thread_id') or readback['message_id'], invalidated=invalid))
    if selected is not None:
        with store.transaction() as db:
            db.execute('INSERT INTO controller_meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (cursor_key, str(selected)))
    return notices


def inspect_reporting(path, operating, binding, *, worktree_roots=()):
    """Read-only CLI view: opening a report never initializes controller state."""
    from ..continuous_controller import STATE_APPLICATION_ID
    from ..controller_state import STATE_SCHEMA_VERSION
    from .runtime import reporting_status
    class Reader:
        @contextmanager
        def connection(self):
            with read_database(path, worktree_roots) as db:
                require(db.execute('PRAGMA application_id').fetchone()[0] == STATE_APPLICATION_ID and
                        db.execute('PRAGMA user_version').fetchone()[0] == STATE_SCHEMA_VERSION,
                        'REPORT_CONTROLLER_IDENTITY_MISMATCH')
                yield db
    return reporting_status(Reader(), operating, binding)
