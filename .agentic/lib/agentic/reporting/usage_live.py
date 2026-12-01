"""Opt-in controller usage ports. Trusted executable services never come from JSON.

The start boundary is assembled after authenticated source reads and before
launch. Source times remain separate; no Jira timestamp is replaced by start.
Attributions precede canonical ledger settlement; actual usage remains solely
in that enrolled ledger. Readers never initialize or recover either store.
"""
from copy import deepcopy
from ..canonical import canonical, loads, timestamp
from ..budget_enrollment import ProtectedDatabase
from .delivery import require
from .usage_contracts import (closed, record_digest, run_attribution, validate_attribution,
                              validate_context, validate_membership, unknown_membership)
from .usage_creation import _verify
from .usage_store import _connection

RUN_DDL = (
    'CREATE TABLE usage_run_starts (run_id TEXT PRIMARY KEY, payload TEXT NOT NULL)',
    "CREATE TRIGGER usage_run_starts_no_update BEFORE UPDATE ON usage_run_starts BEGIN SELECT RAISE(ABORT,'immutable run start'); END",
    "CREATE TRIGGER usage_run_starts_no_delete BEFORE DELETE ON usage_run_starts BEGIN SELECT RAISE(ABORT,'immutable run start'); END",
    "CREATE TRIGGER usage_run_starts_no_replace BEFORE INSERT ON usage_run_starts WHEN EXISTS(SELECT 1 FROM usage_run_starts WHERE run_id=NEW.run_id) BEGIN SELECT RAISE(ABORT,'immutable run start'); END",
)
RUN_APPLICATION_ID = 0x41574652


def run_schema(db):
    require(db.execute('PRAGMA user_version').fetchone()[0] == 1
            and db.execute('PRAGMA application_id').fetchone()[0] == RUN_APPLICATION_ID
            and {r[0] for r in db.execute('SELECT sql FROM sqlite_master WHERE sql IS NOT NULL')} == set(RUN_DDL),
            'USAGE_RUN_STORE_SCHEMA')


class RunUsageStore(ProtectedDatabase):
    def get(self, run_id):
        if not self.path.exists():
            return None
        # The trusted writer may recover its own existing hot journal.
        with _connection(self, write=True) as db:
            run_schema(db)
            row = db.execute('SELECT payload FROM usage_run_starts WHERE run_id=?', (run_id,)).fetchone()
            return loads(row[0]) if row else None

    def retain(self, value):
        attr = validate_attribution(value['attribution'])
        with _connection(self, create=True) as db:
            if db.execute('PRAGMA user_version').fetchone()[0] == 0:
                require(not db.execute('SELECT 1 FROM sqlite_master').fetchone(), 'USAGE_RUN_STORE_NONEMPTY')
                for statement in RUN_DDL:
                    db.execute(statement)
                db.execute('PRAGMA application_id=' + str(RUN_APPLICATION_ID))
                db.execute('PRAGMA user_version=1')
            run_schema(db)
            old = db.execute('SELECT payload FROM usage_run_starts WHERE run_id=?', (attr['run_id'],)).fetchone()
            require(old is None or canonical(loads(old[0])) == canonical(value), 'USAGE_RUN_START_CONFLICT')
            if old is None:
                db.execute('INSERT INTO usage_run_starts VALUES (?,?)', (attr['run_id'], canonical(value).decode()))
        return deepcopy(attr)

    def snapshot(self):
        from .observations import _usage_image, _usage_database
        _, image = _usage_image(self.path, self.worktree_roots)
        with _usage_database(image) as db:
            return run_attributions(db)


def run_attributions(db):
    run_schema(db)
    rows = db.execute('SELECT payload FROM usage_run_starts ORDER BY run_id').fetchmany(100001)
    require(len(rows) <= 100000, 'USAGE_DATABASE_WINDOW_TOO_LARGE')
    return [validate_attribution(loads(row[0])['attribution']) for row in rows]


def configure_usage_services(operating, factory):
    # Test the switches before touching a service/factory/store. The reviewed
    # adapter owns paths and callbacks; no automatic discovery is performed.
    if operating.get('reporting', {}).get('mode', 'off') == 'off' or factory is None:
        return None
    from ..budgeting import resolve_settings
    if not resolve_settings(operating)['accounting_enabled']:
        return None
    service = factory()
    require(service is None or isinstance(service, UsageServices), 'USAGE_SERVICES_REQUIRED')
    if service is not None and (service.ledger is None or service.enrollments is None
                                or service.observe_report_records is None):
        return None
    return service


class UsageServices:
    def __init__(self, runs, creation, *, observe_run_context, verify_run_context, clock,
                 jira_enabled, observe_assignee=None, verify_assignee=None,
                 observe_preparations=None, observe_creations=None, ledger=None, enrollments=None,
                 observe_report_records=None):
        require(isinstance(runs, RunUsageStore), 'USAGE_RUN_STORE_REQUIRED')
        require(type(jira_enabled) is bool, 'USAGE_JIRA_ENABLED')
        require(creation.generic_fallback is True, 'USAGE_LIVE_GENERIC_FALLBACK_REQUIRED')
        self.runs, self.creation = runs, creation
        self.observe_run_context, self.verify_run_context = observe_run_context, verify_run_context
        self.clock, self.jira_enabled = clock, jira_enabled
        self.observe_assignee, self.verify_assignee = observe_assignee, verify_assignee
        self.observe_preparations, self.observe_creations = observe_preparations, observe_creations
        self.ledger, self.enrollments, self.observe_report_records = ledger, enrollments, observe_report_records

    def start(self, request):
        request = deepcopy(request)
        require(isinstance(request, dict) and isinstance(request.get('run_id'), str)
                and isinstance(request.get('ticket'), str), 'USAGE_RUN_REQUEST')
        old = self.runs.get(request['run_id'])
        if old is not None:
            require(canonical(old['request']) == canonical(request), 'USAGE_RUN_START_CONFLICT')
            return validate_attribution(old['attribution'])
        context = deepcopy(self.observe_run_context(deepcopy(request)))
        closed(context, {'scope', 'membership', 'observed_at'})
        scope, member = validate_context(context['scope']), validate_membership(context['membership'])
        require(scope['ticket_id'] == request['ticket'], 'USAGE_RUN_SCOPE')
        context_evidence = _verify(self.verify_run_context, dict(request=request, context=context), 'USAGE_RUN_CONTEXT')
        # Person membership is exclusively the authenticated assignee port;
        # accepted context supplies Epic and accepted Sprint plan membership.
        member['assignee'] = unknown_membership()['assignee']
        source, assignee_evidence = None, None
        if self.jira_enabled and callable(self.observe_assignee):
            source = self.observe_assignee(dict(scope=scope, run_id=request['run_id']), jira_enabled=True)
            if source.get('status') == 'OBSERVED':
                require(canonical(source.get('request')) == canonical(dict(scope=scope, run_id=request['run_id'])),
                        'USAGE_RUN_ASSIGNEE_BINDING')
                assignee_evidence = _verify(self.verify_assignee, source, 'USAGE_RUN_ASSIGNEE')
                member['assignee'] = validate_membership(dict(member, assignee=source['assignee']))['assignee']
        started_at = self.clock()
        age = (timestamp(started_at) - timestamp(context['observed_at'])).total_seconds()
        require(age >= 0, 'USAGE_RUN_SOURCE_STALE')
        if age > 30:
            # A bounded assignee read can outlast the context freshness window.
            # Missing start evidence yields unattributed buckets, never a stale
            # Sprint or a reporting refusal of an otherwise admitted run.
            member.update(epic_id=None, sprint_status='UNKNOWN', sprint_id=None, sprint_plan_digest=None)
        if source is not None and source.get('status') == 'OBSERVED':
            age = (timestamp(started_at) - timestamp(source['observed_at'])).total_seconds()
            if not 0 <= age <= 30:
                member['assignee'] = unknown_membership()['assignee']
        evidence = dict(context=context, context_evidence=context_evidence,
                        assignee=source, assignee_evidence=assignee_evidence, started_at=started_at)
        evidence_id = record_digest(evidence)
        attr = run_attribution(record_id='run-' + request['run_id'], scope=scope, run_id=request['run_id'],
            started_at=started_at, observed_at=started_at, evidence_id=evidence_id, membership=member)
        return self.runs.retain(dict(request=request, attribution=attr, sources=evidence))

    def creations(self):
        # These are creation observations, never inventory/intake tier assignments.
        for callback, action in ((self.observe_preparations, lambda value: self.creation.prepare(**value)),
                                  (self.observe_creations, self.creation.bind)):
            if callback is not None:
                values = callback()
                require(isinstance(values, list) and len(values) <= 100, 'USAGE_CREATION_WINDOW')
                for value in values:
                    action(deepcopy(value))

    def snapshot(self, operating):
        from ..budgeting import resolve_settings
        if operating.get('reporting', {}).get('mode', 'off') == 'off' or not resolve_settings(operating)['accounting_enabled']:
            return None
        if self.ledger is None or self.enrollments is None or self.observe_report_records is None:
            return None
        from .observations import usage_snapshot
        return usage_snapshot(ledger=self.ledger, enrollments=self.enrollments, metadata=self.creation.store.path,
            attribution_store=self.runs.path, operating=operating, records=self.observe_report_records(),
            worktree_roots=self.runs.worktree_roots)
