"""Durable, bounded review cycle. No merge, Jira mutation or remote reporting."""
from __future__ import annotations
from .coding_standards_host import require_current_admission
from contextlib import contextmanager
from copy import deepcopy
import json
import re
from pathlib import Path
import sqlite3
import uuid

from . import ValidationError
from .canonical import canonical, now_text, timestamp, sha256
from .interaction import loop_next_step, render_markdown
from .safeio import Tree, render_diagnostic, require_record_bytes

BOUNDARY_CODES = ('PROTECTED_PATH', 'SCOPE_ESCAPE', 'CREDENTIAL_EXPOSURE', 'UNSAFE_PATH', 'UNREGISTERED_PRODUCER', 'CI_BINDING', 'INDEPENDENCE')
CAP_REASON = 'REVIEW_CAP_REACHED'
PARKED_REASON = 'REVIEW_CAP_PARKED'
CAP_DECISIONS = ('MERGE_WITH_NOTES', 'PARK', 'RESCOPE', 'EXTEND_ONE_CYCLE')
HARD_MAX_CAP_EXTENSIONS = 3


def _pause_diagnostic(code, detail):
    """Normalize only diagnostic text; retained review evidence stays exact.

    Codes are caller-owned constants. Budget the complete persisted scalar,
    including framing, after redaction and presentation escaping.
    """
    safe = render_diagnostic(detail)
    # Status Markdown includes the reason as prose. Entities prevent untrusted
    # links, HTML, emphasis or control escapes from becoming active markup.
    safe = ''.join(f'&#{ord(c)};' if c in '\\`*_{}[]()#+.!|><&' else c
                   for c in safe)
    framed = f'{code}: {safe}'.encode('utf-8', errors='replace')
    return framed[:4096].decode('utf-8', errors='ignore')


def cap_limit(config, state):
    """Governance cap plus recorded extensions; extensions are finite by construction."""
    return config['max_amendment_cycles'] + state.get('cap_extensions', 0)


def valid_basis(value):
    if not isinstance(value, str):
        return False
    kind, _, key = value.partition(':')
    return bool(key.strip()) and (kind == 'criterion' or (kind == 'boundary' and key in BOUNDARY_CODES))


def is_boundary(finding):
    return isinstance(finding.get('basis'), str) and finding['basis'].startswith('boundary:')


def serious(finding):
    """BLOCKER/MAJOR, or any boundary-basis finding whatever its severity."""
    return finding['severity'] in {'BLOCKER', 'MAJOR'} or is_boundary(finding)


def evidence_only(paths, patterns):
    import fnmatch
    return bool(paths) and bool(patterns) and all(any(fnmatch.fnmatchcase(p, q) for q in patterns) for p in paths)


def require(condition, message):
    if not condition:
        raise ValidationError(message)


def first_draft_config_policy_hash(config):
    """Bind every reviewed host-policy field except the assigned PR number."""
    policy = {key: value for key, value in config.items()
              if key not in {'key', 'config_hash', 'pr'} and not key.startswith('_')}
    encoded = json.dumps(policy, ensure_ascii=False, sort_keys=True,
                         separators=(',', ':')).encode('utf-8')
    return sha256(encoded)


def legacy_run_quota(config, budgeting=None):
    """Only legacy hosts enforce the old total-run quota, including recovery."""
    budgeting = budgeting if budgeting is not None else config.get('_budgeting_context')
    if budgeting is None:
        return True
    from .budgeting import ControllerBudgeting
    require(isinstance(budgeting, ControllerBudgeting), 'Review budgeting requires a validated controller context')
    return 'legacy_behavior' in budgeting.settings


def operational_recovery(config, project_id):
    """Use the same canonical runtime/worker/critic exclusions on resume."""
    from .budget_enrollment import OperationalRegistry
    from .budgeting import protected_state_roots
    context = config.get('_budgeting_context')
    if context is not None:
        legacy_run_quota(config)  # Validate the trusted context before use.
        require(context.governance['project']['id'] == project_id, 'Operational recovery project differs')
        return context.operations
    roots = protected_state_roots(*(config[key] for key in (
        '_runtime_root', 'worker_checkout', 'critic_checkout') if key in config))
    return OperationalRegistry.for_project(project_id, roots)


def require_first_draft_config_binding(state, config, *, allow_bound_pr=False):
    """Accept only the reserved config or its sole pr=0 -> assigned transform."""
    binding = state.get('first_draft_config_binding')
    require(isinstance(binding, dict)
            and set(binding) == {'config_hash', 'policy_hash', 'pr'},
            'First-draft reservation has no durable configuration binding')
    require(binding['config_hash'] == state.get('config_hash'),
            'First-draft reservation configuration identity is inconsistent')
    require(binding['policy_hash'] == first_draft_config_policy_hash(config),
            'First-draft host policy changed after reservation')
    current_pr = config.get('pr')
    if current_pr == binding['pr']:
        require(config.get('config_hash') == binding['config_hash'],
                'First-draft host configuration bytes changed after reservation')
        return
    require(allow_bound_pr and binding['pr'] == 0
            and type(current_pr) is int and current_pr > 0,
            'First-draft configuration changed beyond provider PR assignment')
    public_config = {key: value for key, value in config.items()
                     if key not in {'key', 'config_hash'} and not key.startswith('_')}
    bound_bytes = (json.dumps(public_config, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
    require(config.get('config_hash') == sha256(bound_bytes),
            'Bound first-draft configuration is not the exact provider PR assignment')


PUBLICATION_ARTIFACTS = ('first_draft_worker_receipt', 'first_draft_publication',
                         'first_draft_publication_plan')


def _artifact_bytes(kind, value):
    return require_record_bytes(json.dumps({
        'format': 'awf-loop-publication-artifact-1', 'kind': kind, 'value': value,
    }, sort_keys=True).encode('utf-8'))


class LoopStore:
    """One canonical host database; transaction lock spans each bounded tick.

    Inflight intent is committed before external execution. An abandoned intent
    pauses on restart, even after the OS releases its lock. Never replay writes.
    """
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.directory / 'review-loop.sqlite3', timeout=0, isolation_level=None)
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS publication_artifacts (digest TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS prs (key TEXT PRIMARY KEY, owner TEXT UNIQUE NOT NULL, state TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, key TEXT NOT NULL, at TEXT NOT NULL, state TEXT NOT NULL);
        ''')

    def close(self):
        self.db.close()

    @contextmanager
    def lock(self):
        # A separate connection holds the process-wide coordination lock while
        # state transactions commit. No lease expiry can create a second writer.
        lock = sqlite3.connect(self.directory / 'writer-lock.sqlite3', timeout=0, isolation_level=None)
        try:
            lock.execute('BEGIN EXCLUSIVE')
            yield
        except sqlite3.OperationalError as exc:
            raise ValidationError('Host review loop is busy; retry a later tick') from exc
        finally:
            lock.close()

    def get(self, key):
        row = self.db.execute('SELECT state FROM prs WHERE key=?', (key,)).fetchone()
        require(row is not None, 'PR is not enrolled')
        state=json.loads(row[0])
        for kind in PUBLICATION_ARTIFACTS:
            value = state.get(kind)
            if value is None:
                continue
            if isinstance(value, dict) and '$publication_artifact' in value:
                require(set(value) == {'$publication_artifact', 'kind'} and value['kind'] == kind,
                        'Invalid publication artifact reference')
                digest = value['$publication_artifact']
                require(isinstance(digest, str) and len(digest) == 64
                        and all(c in '0123456789abcdef' for c in digest),
                        'Invalid publication artifact digest')
                row = self.db.execute(
                    'SELECT length(CAST(body AS BLOB)), '
                    'CASE WHEN length(CAST(body AS BLOB)) <= 1048576 THEN body END '
                    'FROM publication_artifacts WHERE digest=?', (digest,)).fetchone()
                require(row is not None, 'Missing publication artifact')
                require(row[0] <= 1_048_576, 'RECORD_SIZE: publication artifact exceeds byte bound')
                raw = require_record_bytes(row[1].encode('utf-8'))
                require(sha256(raw) == digest, 'Publication artifact digest mismatch')
                artifact = json.loads(raw)
                require(isinstance(artifact, dict) and set(artifact) == {'format', 'kind', 'value'}
                        and artifact['format'] == 'awf-loop-publication-artifact-1'
                        and artifact['kind'] == kind and isinstance(artifact['value'], dict),
                        'Invalid publication artifact envelope')
                state[kind] = artifact['value']
            else:
                # Legacy state/events remain untouched; only a later save emits references.
                require(isinstance(value, dict), 'Invalid legacy publication artifact')
                _artifact_bytes(kind, value)
        # Enrollments recorded by 1.8.9 lack the cap fields; defaults never reset consumed cycles.
        for name, value in (('cap_extensions', 0), ('evidence_only_amendments', 0), ('dispositions', [])):
            state.setdefault(name, value)
        state['next_step']=loop_next_step(state)
        return state

    def _prepare_artifacts(self, state):
        retained = deepcopy(state)
        artifacts = []
        for kind in PUBLICATION_ARTIFACTS:
            value = state.get(kind)
            if value is not None:
                require(isinstance(value, dict), 'Invalid publication artifact')
                raw = _artifact_bytes(kind, value)
                digest = sha256(raw)
                artifacts.append((digest, raw.decode('utf-8')))
                retained[kind] = {'$publication_artifact': digest, 'kind': kind}
        return json.dumps(retained, sort_keys=True), artifacts

    def _insert_artifacts(self, artifacts):
        for digest, body in artifacts:
            self.db.execute('INSERT OR IGNORE INTO publication_artifacts VALUES (?,?)', (digest, body))
            row = self.db.execute(
                'SELECT length(CAST(body AS BLOB)), '
                'CASE WHEN length(CAST(body AS BLOB)) <= 1048576 THEN body END '
                'FROM publication_artifacts WHERE digest=?', (digest,)).fetchone()
            require(row[0] <= 1_048_576 and row[1] == body,
                    'Retained publication artifact changed')

    def save(self, state, new=False):
        state['next_step'] = loop_next_step(state)
        relative='reports/' + sha256(state['key'].encode('utf-8')) + '.md'
        state['status_report_path']=str(self.directory / relative)
        state['reported_at']=now_text()
        body, artifacts = self._prepare_artifacts(state)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            self._insert_artifacts(artifacts)
            if new:
                self.db.execute('INSERT INTO prs VALUES (?,?,?)', (state['key'], state['owner'], body))
            else:
                self.db.execute('UPDATE prs SET state=? WHERE key=?', (body, state['key']))
            self.db.execute('INSERT INTO events(key,at,state) VALUES (?,?,?)', (state['key'], now_text(), body))
            self.db.execute('COMMIT')
        except Exception:
            self.db.execute('ROLLBACK')
            raise
        with Tree(self.directory) as tree:
            tree.write(relative, (f'Recorded at: {state["reported_at"]}\n\n'+render_markdown(state)).encode('utf-8'), authority='transaction')


def enroll(store, config, snapshot, *, first_draft_run=False):
    initial = deepcopy(config.get('initial_findings', []))
    require_current_admission(None, None, effect=lambda: validate_review({'candidate':snapshot,'verdict':'BLOCKED','reviewed_files':[],
        'findings':initial,'summary':'Operator-adopted initial finding ledger'}, snapshot, [], []))
    require(not legacy_run_quota(config) or not first_draft_run or config['max_agent_runs'] >= 1,
            'First-draft run cannot be charged against a zero agent-run budget')
    state = {'key': config['key'], 'owner': config['repository'] + ':' + snapshot['head_ref'],
        'config_hash': config['config_hash'], 'phase': 'REVIEW', 'candidate': snapshot,
        'findings': initial, 'cycles': 0, 'cap_extensions': 0, 'evidence_only_amendments': 0, 'dispositions': [],
        'agent_runs': 1 if first_draft_run else 0, 'wait_ticks': 0, 'generation': 1,
        'inflight': None, 'last_review': None,
        'reason': 'Enrolled after first draft' if first_draft_run else 'Enrolled', 'history': []}
    with store.lock():
        store.save(state, new=True)
    return state


def reserve_first_draft(store, config, *, git_controls=None):
    """Persist each worker charge and the original Git-control baseline.

    Recovery retains one reservation UUID, but every invocation that can call
    the worker records another attempt and, in legacy mode, a run-quota unit. A
    retained worker output or a prepared publication resumes without replaying
    or charging the worker.
    """
    require(not legacy_run_quota(config) or config['max_agent_runs'] >= 1,
            'First-draft run cannot be charged against a zero agent-run budget')
    repository_id = config.get('repository_id', str(config['key']).split(':', 1)[0])
    key = f"{repository_id}:0"
    state = {'key': key, 'owner': config['repository'] + ':' + config.get('head_branch', 'first-draft'),
        'config_hash': config['config_hash'], 'phase': 'FIRST_DRAFT', 'candidate': None,
        'findings': deepcopy(config.get('initial_findings', [])), 'cycles': 0,
        'cap_extensions': 0, 'evidence_only_amendments': 0, 'dispositions': [],
        'agent_runs': 1, 'wait_ticks': 0, 'generation': 1,
        'inflight': {'id': str(uuid.uuid4()), 'phase': 'FIRST_DRAFT',
                     'started_at': now_text(), 'attempt': 1},
        'last_review': None, 'first_draft_publication': None,
        'first_draft_worker_receipt': None,
        'first_draft_publication_plan': None,
        'first_draft_config_binding': {
            'config_hash': config['config_hash'],
            'policy_hash': first_draft_config_policy_hash(config),
            'pr': config.get('pr'),
        },
        'first_draft_git_controls': deepcopy(git_controls),
        'first_draft_publication_status': None, 'resume_ready': False,
        'reason': 'First-draft run reserved before worker execution', 'history': []}
    with store.lock():
        row = store.db.execute('SELECT 1 FROM prs WHERE key=?', (key,)).fetchone()
        if row is None:
            store.save(state, new=True)
            return state
        state = store.get(key)
        require(state['phase'] == 'FIRST_DRAFT' and state.get('resume_ready') is True,
                'First-draft reservation already exists; reconcile it with resume before retrying')
        require_first_draft_config_binding(state, config)
        require(1 <= state['agent_runs'] and (not legacy_run_quota(config) or state['agent_runs'] <= config['max_agent_runs'])
                and state['cycles'] == 0 and state.get('inflight'),
                'First-draft reservation accounting is invalid')
        require(state.get('first_draft_git_controls') == git_controls,
                'First-draft Git-control baseline is missing or changed during recovery')
        worker_replay = (state.get('first_draft_publication') is None
                         and state.get('first_draft_worker_receipt') is None)
        if worker_replay:
            require(not legacy_run_quota(config) or state['agent_runs'] < config['max_agent_runs'],
                    'First-draft worker retry exceeds max_agent_runs')
            state['agent_runs'] += 1
            state['inflight']['attempt'] = state['agent_runs']
        state.update(resume_ready=False,
                     reason=('Reusing the reservation UUID with a newly charged worker attempt'
                             if worker_replay else
                             'Resuming the prepared publication without replaying the worker'),
                     generation=state['generation'] + 1)
        store.save(state)
    return state


def record_first_draft_worker_receipt(store, config, receipt, *, standards_context=None,
                                     standards_binding=None, run_id=None):
    """Retain a validated worker result before any publisher Git mutation."""
    required = {'outcome', 'changes', 'tested_tree', 'ignored_untracked', 'summary'}
    enabled = _compact_standards_enabled(standards_context)
    if enabled:
        required.add('coding_standards')
    require(isinstance(receipt, dict) and set(receipt) == required,
            'First-draft worker receipt is incomplete')
    if enabled:
        require_current_admission(standards_context, None, effect=lambda: _validate_compact_standards(receipt, standards_context, role='worker',
            binding=standards_binding, run_id=run_id,
            paths=[change['path'] for change in receipt['changes']]))
    key = f"{config.get('repository_id', str(config['key']).split(':', 1)[0])}:0"
    with store.lock():
        state = store.get(key)
        require(state['phase'] == 'FIRST_DRAFT' and state.get('inflight'),
                'First-draft worker receipt has no active reservation')
        frozen = deepcopy(receipt)
        existing = state.get('first_draft_worker_receipt')
        require(existing is None or existing == frozen,
                'First-draft worker receipt changed during retry')
        state.update(first_draft_worker_receipt=frozen,
                     reason='Validated first-draft worker receipt retained before publication',
                     generation=state['generation'] + 1)
        store.save(state)
        return state


def record_first_draft_publication(store, config, publication):
    """Persist exact publication intent before the first remote push is attempted."""
    required = {'base', 'head', 'head_tree', 'branch', 'body', 'body_sha256', 'title',
                'ignored_untracked'}
    require(isinstance(publication, dict) and required <= set(publication),
            'First-draft publication identity is incomplete')
    string_fields = required - {'ignored_untracked'}
    require(all(isinstance(publication[name], str) and publication[name]
                for name in string_fields), 'First-draft publication identity is malformed')
    require(isinstance(publication['ignored_untracked'], list)
            and len(publication['ignored_untracked']) == len(set(publication['ignored_untracked']))
            and all(isinstance(path, str) and path for path in publication['ignored_untracked']),
            'First-draft ignored_untracked inventory is malformed')
    require(sha256(publication['body'].encode('utf-8')) == publication['body_sha256'],
            'First-draft publication body digest mismatch')
    key = f"{config.get('repository_id', str(config['key']).split(':', 1)[0])}:0"
    with store.lock():
        state = store.get(key)
        require(state['phase'] == 'FIRST_DRAFT' and state.get('inflight'),
                'First-draft publication has no active reservation')
        existing = state.get('first_draft_publication')
        frozen = {name: publication[name] for name in sorted(required)}
        require(existing is None or existing == frozen,
                'First-draft publication identity changed during retry')
        state.update(first_draft_publication=frozen,
                     first_draft_publication_status=(state.get('first_draft_publication_status')
                                                     or 'PREPARED'),
                     reason='First-draft publication prepared durably before remote push',
                     generation=state['generation'] + 1)
        store.save(state)
        return state


def record_first_draft_publication_plan(store, config, plan):
    """Freeze the publisher operation before staging or committing."""
    required = {'base', 'head_tree', 'branch', 'body_sha256', 'title',
                'commit_message', 'ignored_untracked'}
    require(isinstance(plan, dict) and set(plan) == required,
            'First-draft publication plan is incomplete')
    require(all(isinstance(plan[name], str) and plan[name]
                for name in required - {'ignored_untracked'}),
            'First-draft publication plan is malformed')
    require(isinstance(plan['ignored_untracked'], list)
            and len(plan['ignored_untracked']) == len(set(plan['ignored_untracked']))
            and all(isinstance(path, str) and path for path in plan['ignored_untracked']),
            'First-draft publication-plan ignored inventory is malformed')
    key = f"{config.get('repository_id', str(config['key']).split(':', 1)[0])}:0"
    with store.lock():
        state = store.get(key)
        require(state['phase'] == 'FIRST_DRAFT' and state.get('inflight'),
                'First-draft publication plan has no active reservation')
        frozen = deepcopy(plan)
        existing = state.get('first_draft_publication_plan')
        require(existing is None or existing == frozen,
                'First-draft publication plan changed during retry')
        state.update(first_draft_publication_plan=frozen,
                     reason='First-draft publisher operation frozen before Git mutation',
                     generation=state['generation'] + 1)
        store.save(state)
        return state


def confirm_first_draft_publication(store, config, publication, *, reconciled=False):
    """Record a successful push or an exact provider-ref reconciliation."""
    key = f"{config.get('repository_id', str(config['key']).split(':', 1)[0])}:0"
    with store.lock():
        state = store.get(key)
        require(state['phase'] in {'FIRST_DRAFT', 'PAUSED'} and state.get('inflight'),
                'First-draft publication has no active reservation')
        require(state.get('first_draft_publication') == {
            name: publication[name] for name in sorted(state['first_draft_publication'])},
            'First-draft publication identity changed before push confirmation')
        require(state.get('first_draft_publication_status') in {'PREPARED', 'RETRY_PUSH', 'PUSHED'},
                'First-draft publication is not awaiting push confirmation')
        state.update(first_draft_publication_status='PUSHED',
                     reason=('Provider ref reconciled to the exact first-draft publication'
                             if reconciled else
                             'First-draft publication pushed; draft-PR creation pending'),
                     generation=state['generation'] + 1)
        store.save(state)
        return state


def complete_first_draft(store, config, snapshot, reconciled_run=None):
    """Atomically bind the reserved pr=0 record to the observed created PR."""
    old_key = f"{config.get('repository_id', str(config['key']).split(':', 1)[0])}:0"
    with store.lock():
        state = store.get(old_key)
        require(state['phase'] in {'FIRST_DRAFT', 'PAUSED'} and state['inflight'],
                'First-draft reservation is not resumable')
        if state['phase'] == 'PAUSED':
            require(reconciled_run == state['inflight']['id'],
                    'Inspect and reconcile the retained first-draft run before enrollment')
        publication = state.get('first_draft_publication')
        require(isinstance(publication, dict),
                'First-draft publication was not durably recorded before enrollment')
        require(state.get('first_draft_publication_status') == 'PUSHED',
                'First-draft publication was not reconciled as pushed before enrollment')
        require(snapshot.get('head') == publication['head'],
                'Created PR observation does not match the published head')
        require(snapshot.get('base') == publication['base'],
                'Created PR base does not match the publication base; enrollment remains paused')
        require(snapshot.get('head_ref') == publication['branch'],
                'Created PR head branch does not match the published branch')
        require(snapshot.get('repository_id') == config.get('repository_id'),
                'Created PR repository does not match the reserved repository')
        require(snapshot.get('pr') == config.get('pr') and config.get('pr', 0) > 0,
                'Created PR number is not bound to the host configuration')
        require_first_draft_config_binding(state, config, allow_bound_pr=True)
        state['key'] = config['key']
        state['owner'] = config['repository'] + ':' + snapshot['head_ref']
        state['config_hash'] = config['config_hash']
        state.update(phase='REVIEW', candidate=snapshot, inflight=None,
                     resume_ready=False,
                     reason='Enrolled after first draft', generation=state['generation'] + 1)
        body, artifacts = store._prepare_artifacts(state)
        store.db.execute('BEGIN IMMEDIATE')
        try:
            store._insert_artifacts(artifacts)
            store.db.execute('DELETE FROM prs WHERE key=?', (old_key,))
            store.db.execute('INSERT INTO prs VALUES (?,?,?)', (state['key'], state['owner'], body))
            store.db.execute('INSERT INTO events(key,at,state) VALUES (?,?,?)', (state['key'], now_text(), body))
            store.db.execute('COMMIT')
        except Exception:
            store.db.execute('ROLLBACK')
            raise
        return state


def first_draft_failure(store, config, reason):
    """Retain a failed first-draft reservation for explicit reconciliation."""
    repository_id = config.get('repository_id', str(config['key']).split(':', 1)[0])
    key = f"{repository_id}:0"
    with store.lock():
        try:
            state = store.get(key)
        except ValidationError:
            return None
        if state['phase'] == 'FIRST_DRAFT':
            state.update(phase='PAUSED', resume_ready=False, reason=reason,
                         generation=state['generation'] + 1)
            store.save(state)
        return state


def resume_first_draft(store, config, reconciled_run, *, publication_status=None):
    """Permit one retry after the operator reconciles local and remote effects.

    The retained reservation UUID is reused. A later ``first-draft`` call
    either resumes from the durably recorded worker receipt/publication
    without a worker charge, or durably charges another agent run before
    replaying a worker that produced no retained receipt.
    """
    key = f"{config.get('repository_id', str(config['key']).split(':', 1)[0])}:0"
    with store.lock():
        state = store.get(key)
        require(state['phase'] in {'PAUSED', 'FIRST_DRAFT'},
                'First-draft reservation is not awaiting reconciliation')
        require(config.get('pr') == 0,
                'A provider-bound first draft must be completed from its observed PR')
        require_first_draft_config_binding(state, config)
        require(state.get('inflight') and reconciled_run == state['inflight']['id'],
                'Inspect and reconcile the retained first-draft run before resuming')
        require(1 <= state['agent_runs'] and (not legacy_run_quota(config) or state['agent_runs'] <= config['max_agent_runs'])
                and state['cycles'] == 0,
                'First-draft retry accounting is invalid')
        publication = state.get('first_draft_publication')
        if publication is None:
            require(publication_status is None,
                    'Pre-publication recovery cannot assert a remote publication state')
        else:
            require(publication_status in {'PUSHED', 'RETRY_PUSH'},
                    'Prepared first-draft publication requires exact remote-ref reconciliation')
        # Recover the exact host attempt, not just the loop reservation UUID:
        # retries retain that UUID but have distinct operational bindings.
        from .safeio import Tree
        from .budget_enrollment import validate_binding
        run = store.directory / 'runs' / reconciled_run
        if run.is_dir():
            with Tree(run) as tree:
                attempt = None
                if tree.inspect('first-draft-attempt.json') is not None:
                    attempt = json.loads(tree.read('first-draft-attempt.json', maximum=16384))
                else:
                    # Earlier hosts used the loop's durably charged attempt
                    # number, without a pointer. Recover only that exact path.
                    number = state['inflight'].get('attempt', 1)
                    require(type(number) is int and 1 <= number < 1000,
                            'Operational first-draft attempt number is invalid')
                    directory = '.' if number == 1 else f'attempt-{number}'
                    relative = '' if number == 1 else directory + '/'
                    if tree.inspect(relative + 'execution-outcome.json') is not None:
                        outcome = json.loads(tree.read(relative + 'execution-outcome.json', maximum=16384))
                        if outcome.get('binding'):
                            attempt = dict(controller_run_id=reconciled_run, directory=directory,
                                           binding=outcome['binding'])
                if attempt is not None:
                    require(attempt['controller_run_id'] == reconciled_run,
                            'Operational first-draft resume differs from retained reservation')
                    directory = attempt['directory']
                    require(directory == '.' or (re.fullmatch(r'attempt-[1-9][0-9]{0,2}', directory)
                            and int(directory.split('-')[1]) >= 2),
                            'Operational first-draft attempt path is invalid')
                    outcome_path = 'execution-outcome.json' if directory == '.' else directory + '/execution-outcome.json'
                    outcome = json.loads(tree.read(outcome_path, maximum=16384))
                    binding = validate_binding(attempt['binding'])
                    intent_path = 'budget-intent.json' if directory == '.' else directory + '/budget-intent.json'
                    intent = json.loads(tree.read(intent_path, maximum=16384))
                    expected = reconciled_run if directory == '.' else str(uuid.uuid5(
                        uuid.NAMESPACE_URL, 'awf:review-execution:' + reconciled_run + ':' + directory))
                    require(binding['run_id'] == expected and binding['dispatch_id'] == expected
                            and binding['session_id'] == expected and binding['role'] == 'worker'
                            and outcome['binding'] == binding and intent == binding,
                            'Operational first-draft resume differs from retained execution')
                    if not outcome['success']:
                        operational_recovery(config, binding['project_id']).resolve(binding)
        state.update(phase='FIRST_DRAFT', resume_ready=True,
                     first_draft_publication_status=publication_status,
                     reason='Operator reconciled first-draft local and provider state; one retry is ready',
                     generation=state['generation'] + 1)
        store.save(state)
        return state


def pause(store, key, reason):
    with store.lock():
        state = store.get(key)
        state.update(phase='PAUSED', reason=reason, generation=state['generation'] + 1)
        store.save(state)
        return state


def resume(store, config, snapshot, reconciled_run, disposition=None):
    """Resume a paused enrollment. A cap pause resumes only through an owner disposition record."""
    with store.lock():
        state = store.get(config['key'])
        require(state['phase'] == 'PAUSED', 'Only paused enrollments can resume')
        require(state['config_hash'] == config['config_hash'], 'Configuration changed; retire and enroll a new reviewed configuration')
        expected = state['inflight']['id'] if state['inflight'] else 'none'
        require(reconciled_run == expected, 'Inspect and reconcile the inflight run before resuming')
        at_cap = state['cycles'] >= cap_limit(config, state)
        if disposition is None:
            require(not at_cap and not str(state.get('reason', '')).startswith((CAP_REASON, PARKED_REASON)),
                    'Amendment budget exhausted; resume cannot reset it. Record an owner cap disposition (MERGE_WITH_NOTES, PARK, RESCOPE or EXTEND_ONE_CYCLE)')
            if state['inflight']:
                from .safeio import Tree
                from .budget_enrollment import validate_binding
                run = store.directory / 'runs' / expected
                if run.is_dir():
                    with Tree(run) as tree:
                        if tree.inspect('execution-outcome.json') is not None:
                            outcome = json.loads(tree.read('execution-outcome.json', maximum=16384))
                            if not outcome['success'] and outcome.get('binding'):
                                binding = validate_binding(outcome['binding'])
                                require(binding['run_id'] == expected, 'Operational resume differs from inflight execution')
                                operational_recovery(config, binding['project_id']).resolve(binding)
            state.update(phase='REVIEW', candidate=snapshot, inflight=None, last_review=None,
                         wait_ticks=0, reason='Operator reconciled and resumed', generation=state['generation'] + 1)
            store.save(state)
            return state
        return apply_cap_disposition(store, config, state, snapshot, disposition)


def apply_cap_disposition(store, config, state, snapshot, disposition):
    """Owner-signed cap disposition; the loop never produces one itself."""
    require(isinstance(disposition, dict) and set(disposition) >= {'decision', 'disposition_id', 'owner', 'open_finding_ids'}, 'Invalid cap disposition record')
    require(disposition['decision'] in CAP_DECISIONS, 'Unknown cap disposition decision')
    operator = (config.get('qualification') or {}).get('operator')
    require(isinstance(disposition['owner'], str) and disposition['owner'].strip() and 'agent' not in disposition['owner'].casefold()
            and (operator is None or disposition['owner'] == operator), 'Cap dispositions are decisions of the enrolled qualification operator')
    require(state['cycles'] >= cap_limit(config, state) or str(state.get('reason', '')).startswith((CAP_REASON, PARKED_REASON)), 'No amendment cap has been reached')
    open_ids = sorted(x['id'] for x in state['findings'] if x['status'] != 'RESOLVED' and serious(x))
    require(sorted(disposition['open_finding_ids']) == open_ids, f'Disposition must list the open serious findings exactly: {open_ids}')
    require(disposition['disposition_id'] not in {d['disposition_id'] for d in state['dispositions']}, 'Disposition already applied')
    decision = disposition['decision']
    limit = min(config.get('max_cap_extensions', 2), HARD_MAX_CAP_EXTENSIONS)
    state['dispositions'].append({k: disposition[k] for k in ('decision', 'disposition_id', 'owner', 'open_finding_ids')})
    if decision == 'EXTEND_ONE_CYCLE':
        require(state['cap_extensions'] < limit,
                f'Extension {state["cap_extensions"] + 1} exceeds max_cap_extensions = {limit} ($.execution.max_cap_extensions); choose MERGE_WITH_NOTES, PARK or RESCOPE')
        state['cap_extensions'] += 1
        state.update(phase='AMEND', candidate=snapshot, inflight=None, last_review=None, wait_ticks=0,
                     reason=f'Owner extended the amendment cap once ({state["cap_extensions"]} of {limit})', generation=state['generation'] + 1)
    elif decision == 'MERGE_WITH_NOTES':
        boundaries = [x['id'] for x in state['findings'] if x['id'] in open_ids and is_boundary(x)]
        require(not boundaries, 'MERGE_WITH_NOTES cannot carry open boundary findings: ' + ', '.join(boundaries))
        state['residual_notes'] = [f"{x['id']} {x['severity']} {x['file']}: {x['message']}" for x in state['findings'] if x['id'] in open_ids]
        state.update(phase='WAIT_CI', candidate=snapshot, inflight=None, wait_ticks=0,
                     reason='Owner chose merge with notes; open findings carried as residual risks to the final gate and merge authorization', generation=state['generation'] + 1)
    elif decision == 'PARK':
        state.update(phase='PAUSED', reason=f'{PARKED_REASON}: owner parked the enrollment; resume needs a further disposition', generation=state['generation'] + 1)
    else:
        require(isinstance(disposition.get('successor_ticket'), str) and disposition['successor_ticket'].strip(), 'RESCOPE needs a successor ticket')
        state.update(phase='CLOSED', reason=f"RESCOPED: superseded by {disposition['successor_ticket']}; no merge performed", generation=state['generation'] + 1)
    store.save(state)
    return state


def _compact_standards_enabled(context):
    """Do not load the optional policy module for an inactive compact record."""
    if context is None:
        return False
    from .coding_standards import AcceptedState
    if (not isinstance(context, dict)
            or getattr(context.get('policy'), 'accepted_state', None) is not AcceptedState.ENABLED):
        return False
    from .gates import _enrolled_standards
    return _enrolled_standards(context)


def compact_result_schema_path(kind, standards_context=None):
    """Select only a trusted runtime schema; inactive callers retain legacy bytes."""
    require(kind in {'critic', 'worker', 'first-draft-worker'}, 'Invalid compact result kind')
    suffix = '.standards' if _compact_standards_enabled(standards_context) else ''
    return Path(__file__).resolve().parents[2] / 'review-loop' / (kind + '-result' + suffix + '.schema.json')


def _validate_compact_standards(record, context, *, role, binding, run_id, paths,
                                findings=()):
    """Validate the exact enabled shape and its host sidecar; confer no authority."""
    from jsonschema import Draft202012Validator
    from .coding_standards_schema import MAX_RECORD_BYTES, _formats
    from .gates import validate_standards_review
    require(len(canonical(record)) <= MAX_RECORD_BYTES, 'CODING_STANDARDS_RESULT_TOO_LARGE')
    kind = {'critic': 'critic', 'specialist': 'critic', 'amendment': 'worker', 'worker': 'first-draft-worker'}[role]
    path = compact_result_schema_path(kind, context)
    with Tree(path.parent) as tree:
        schema = json.loads(tree.read(path.name, maximum=MAX_RECORD_BYTES))
    require(Draft202012Validator(schema, format_checker=_formats()).is_valid(record),
            'CODING_STANDARDS_SCHEMA_INVALID')
    require_current_admission(context, None, effect=lambda: validate_standards_review(context, role=role, binding=binding, run_id=run_id,
                             paths=paths, findings=findings))
    require(canonical(record['coding_standards']) == canonical(context['records'][run_id]['report']),
            'CODING_STANDARDS_REPORT_MISMATCH')


def validate_worker_result(report, candidate, *, paths, standards_context=None,
                           standards_binding=None, run_id=None, findings=()):
    """Dormant compact amendment validator; adapters must supply host context."""
    enabled = _compact_standards_enabled(standards_context)
    required = {'candidate', 'outcome', 'summary'} | ({'coding_standards'} if enabled else set())
    require(isinstance(report, dict) and set(report) == required,
            'Invalid worker record')
    require(report['candidate'] == candidate, 'Worker candidate is stale or incomplete')
    require(report['outcome'] in {'CHANGED', 'NO_CHANGE', 'BLOCKED'}, 'Unknown worker outcome')
    require(isinstance(report['summary'], str) and report['summary'].strip(), 'Worker summary is empty')
    if enabled:
        require_current_admission(standards_context, None, effect=lambda: _validate_compact_standards(report, standards_context, role='amendment',
            binding=standards_binding, run_id=run_id, paths=paths, findings=findings))
    return deepcopy(report)


def validate_review(report, candidate, prior, files, *, standards_context=None,
                    standards_binding=None, run_id=None, standards_role='critic'):
    enabled = _compact_standards_enabled(standards_context)
    required = {'candidate','verdict','reviewed_files','findings','summary'} | ({'coding_standards'} if enabled else set())
    require(isinstance(report, dict) and set(report) == required, 'Invalid critic record')
    require(report['candidate'] == candidate, 'Critic candidate is stale or incomplete')
    require(report['verdict'] in {'APPROVE','CHANGES_REQUESTED','BLOCKED'}, 'Unknown critic verdict')
    require(isinstance(report['summary'], str) and report['summary'].strip(), 'Critic summary is empty')
    require(isinstance(report['reviewed_files'], list) and len(report['reviewed_files']) == len(set(report['reviewed_files'])) and set(report['reviewed_files']) == set(files), 'Critic did not cover every changed file')
    require(isinstance(report['findings'], list), 'Invalid finding ledger')
    old = {x['id']: x for x in prior}
    seen = set()
    loci = {}
    for item in prior:
        if valid_basis(item.get('basis', '')):
            loci.setdefault((item['file'], item['basis']), []).append(item['id'])
    for item in report['findings']:
        optional_finding = {'basis', 'supersedes'} | ({'code'} if enabled else set())
        require(isinstance(item, dict) and set(item) - optional_finding == {'id','severity','status','file','message','evidence'}, 'Invalid finding')
        if 'code' in item:
            require(item['code'] in (None, 'CODING_STANDARDS_NON_ADHERENCE'), 'Invalid standards finding code')
        require(all(isinstance(item[k], str) for k in ('id','severity','status','file','message','evidence'))
                and (item.get('basis') is None or isinstance(item.get('basis'), str))
                and (item.get('supersedes') is None or isinstance(item.get('supersedes'), str)), 'Finding fields must be strings or nullable lineage fields')
        require(item['id'].strip() and item['id'] not in seen and item['message'].strip(), 'Empty or duplicate finding identity/message')
        seen.add(item['id'])
        require(item['severity'] in {'BLOCKER','MAJOR','MINOR'} and item['status'] in {'OPEN','DISPUTED','RESOLVED'}, 'Unknown finding severity/status')
        if item['severity'] in {'BLOCKER', 'MAJOR'}:
            # Block only on an acceptance criterion or a mandatory boundary; the
            # record is refused so the critic re-emits, never silently downgraded.
            require(valid_basis(item.get('basis')), f"Finding {item['id']}: BLOCKER/MAJOR needs basis 'criterion:<id>' or 'boundary:<code>'")
        previous = old.get(item['id'])
        if previous:
            require(item['severity'] == previous['severity'] and item['file'] == previous['file'] and item['message'] == previous['message'], 'Finding identity/severity changed; retain the original lineage')
            require(item.get('basis', previous.get('basis')) == previous.get('basis'), 'Finding basis changed; retain the original lineage')
        elif item['severity'] in {'BLOCKER', 'MAJOR'}:
            lineage = loci.get((item['file'], item['basis']), [])
            require(not lineage or item.get('supersedes') in lineage,
                    f"Finding {item['id']}: locus already has {lineage}; name the superseded finding")
            require(not item.get('supersedes') or item.get('supersedes') in old, 'supersedes names an unknown prior finding')
        require(item['status'] != 'RESOLVED' or item['evidence'].strip(), 'Resolution requires critic evidence')
    require(set(old) <= seen, 'Prior findings were dropped')
    blockers = any(serious(x) and x['status'] != 'RESOLVED' for x in report['findings'])
    require(report['verdict'] != 'APPROVE' or not blockers, 'Critic approved unresolved blocking findings')
    require(report['verdict'] != 'CHANGES_REQUESTED' or any(x['status'] != 'RESOLVED' for x in report['findings']), 'Changes requested without actionable findings')
    if enabled:
        require(standards_role in ('critic', 'specialist'), 'CODING_STANDARDS_ROLE_INVALID')
        require_current_admission(standards_context, None, effect=lambda: _validate_compact_standards(report, standards_context, role=standards_role, binding=standards_binding,
                                   run_id=run_id, paths=files, findings=report['findings']))
    return deepcopy(report['findings'])


def tick(store, config, driver, *, standards_context=None, standards_binding=None):
    """One review, amendment or CI observation per invocation; scheduler repeats.

    The host adapter validates raw observations. Synthetic adapters are test seams,
    not selectable by the production CLI. Every side effect has durable intent.
    """
    with store.lock():
        state = store.get(config['key'])
        if state['phase'] in {'PAUSED','CLOSED'}:
            return state
        if state['inflight']:
            state.update(phase='PAUSED', reason='Uncertain prior run; inspect processes, Git and retained run evidence')
            store.save(state)
            return state
        try:
            require(state['config_hash'] == config['config_hash'], 'Configuration changed since enrollment')
            current = require_current_admission(standards_context, driver, effect=lambda: driver.snapshot())
            if current is None:
                state.update(phase='CLOSED', reason='PR is closed; no merge performed')
                store.save(state)
                return state
            if current != state['candidate']:
                # Unsolicited head changes break writer ownership; base-only changes
                # safely invalidate review and re-review the complete new tuple.
                require(current['head'] == state['candidate']['head'] and current['head_ref'] == state['candidate']['head_ref'] and current['base_ref'] == state['candidate']['base_ref'], 'Unexpected writer/head/target change')
                state.update(candidate=current, phase='REVIEW', last_review=None, wait_ticks=0)
            if state['last_review'] and state['phase'] in {'WAIT_CI','READY_FOR_FINAL_GATE'}:
                age = (timestamp(now_text()) - timestamp(state['last_review']['completed_at'])).total_seconds()
                require(age >= 0, 'Host clock moved backwards')
                if age > config.get('max_review_age_seconds', 3600):
                    state.update(phase='REVIEW', last_review=None, wait_ticks=0, reason='Review freshness expired')
            if state['phase'] == 'READY_FOR_FINAL_GATE':
                ci = require_current_admission(standards_context, driver, effect=lambda: driver.ci(current))
                require(require_current_admission(standards_context, driver, effect=lambda: driver.snapshot()) == current, 'PR moved during CI observation')
                if ci != 'PASS':
                    state.update(phase='WAIT_CI', reason='CI readiness invalidated', wait_ticks=0)
                    store.save(state)
                return state
            phase = state['phase']
            if phase == 'WAIT_CI':
                ci = require_current_admission(standards_context, driver, effect=lambda: driver.ci(current))
                require(require_current_admission(standards_context, driver, effect=lambda: driver.snapshot()) == current, 'PR moved during CI observation')
                if ci == 'FAIL':
                    finding = next((x for x in state['findings'] if x['id'] == 'AWF-CI'), None)
                    if finding is None:
                        finding = {'id':'AWF-CI','severity':'MAJOR','status':'OPEN','file':'','basis':'boundary:CI_BINDING',
                            'message':'Required current-head CI failed; inspect the configured GitHub Actions checks and repair within scope.', 'evidence':''}
                        state['findings'].append(finding)
                    finding.update(status='OPEN', evidence='')
                    state.update(phase='AMEND', reason='Required CI failed; bounded automatic amendment requested', last_review=None)
                elif ci == 'PASS':
                    require(state['last_review'] is not None and state['last_review']['candidate'] == current, 'CI has no matching independent review')
                    state.update(phase='READY_FOR_FINAL_GATE', reason='Review and current-head checks passed; final gate and human merge still required')
                else:
                    state['wait_ticks'] += 1
                    require(state['wait_ticks'] <= config['max_ci_wait_ticks'], 'CI wait budget exhausted')
                store.save(state)
                return state
            require(phase in {'REVIEW','AMEND'}, 'Unknown review loop phase')
            budgeting = getattr(driver, 'budgeting', None)
            if budgeting is not None:
                from .budgeting import ControllerBudgeting
                require(isinstance(budgeting, ControllerBudgeting), 'Review budgeting requires a validated controller context')
            # Explicit modes use lifetime token admission when enforced. Legacy
            # total-run quotas are not recovery limits or amendment caps.
            if legacy_run_quota(config, budgeting):
                require(state['agent_runs'] < config['max_agent_runs'], 'Total agent-run budget exhausted')
            if phase == 'AMEND' and state['cycles'] >= cap_limit(config, state):
                # Cap reached is a state, not a dead end: present the open findings
                # and wait for one owner disposition. No further amendment runs.
                open_ids = sorted(x['id'] for x in state['findings'] if x['status'] != 'RESOLVED' and serious(x))
                state.update(phase='PAUSED', reason=f'{CAP_REASON}: {state["cycles"]} of {cap_limit(config, state)} amendment cycles used; open findings {open_ids}; '
                             f'owner decides MERGE_WITH_NOTES, PARK, RESCOPE or EXTEND_ONE_CYCLE (extensions used {state["cap_extensions"]} of {min(config.get("max_cap_extensions", 2), HARD_MAX_CAP_EXTENSIONS)})')
                store.save(state)
                return state
            if phase == 'AMEND':
                state['cycles'] += 1  # Attempts, including interrupted or failed runs.
            run_id = str(uuid.uuid4())
            state['agent_runs'] += 1
            state['inflight'] = {'id': run_id, 'phase': phase, 'candidate': current, 'started_at': now_text()}
            store.save(state)
            if phase == 'REVIEW':
                files = require_current_admission(standards_context, driver, effect=lambda: driver.files(current))
                if getattr(driver, 'requires_critic_binding', False):
                    driver.last_critic_binding = None
                report = require_current_admission(standards_context, driver, effect=lambda: driver.review(current, deepcopy(state['findings']), run_id, files))
                require(require_current_admission(standards_context, driver, effect=lambda: driver.snapshot()) == current, 'PR moved during review')
                critic_binding = getattr(driver, 'last_critic_binding', None)
                if getattr(driver, 'requires_critic_binding', False):
                    require(isinstance(critic_binding, dict)
                            and critic_binding.get('controller_run_id') == run_id,
                            'Critic result lacks the host-observed execution binding')
                if critic_binding is not None:
                    from .provenance import validate_critic_run_binding
                    validate_critic_run_binding({
                        'run_id': critic_binding.get('critic_run_id'),
                        'head_sha': critic_binding.get('head_sha'),
                        'result_sha256': critic_binding.get('result_sha256'),
                        'critic_run_carrier': critic_binding.get('critic_run_carrier'),
                    }, reviewed_head=current['head'])
                standards_options = dict(standards_context=standards_context,
                    standards_binding=standards_binding, run_id=run_id)
                evidence = getattr(driver, 'standards_evidence', None)
                if callable(evidence):
                    standards_options.update(evidence(run_id, 'critic'))
                findings = require_current_admission(standards_context, driver, effect=lambda: validate_review(report, current, state['findings'], files,
                    **standards_options))
                state['findings'] = findings
                state['last_review'] = {'run_id': run_id, 'candidate': current,
                    'report': report, 'critic_binding': deepcopy(critic_binding),
                    'completed_at': now_text()}
                if report['verdict'] == 'BLOCKED':
                    state.update(phase='PAUSED', reason=_pause_diagnostic(
                        'REVIEW_LOOP_CRITIC_BLOCKED', 'Critic blocked: ' + report['summary']))
                elif report['verdict'] == 'CHANGES_REQUESTED':
                    state.update(phase='AMEND', reason='Critic requested changes')
                else:
                    state.update(phase='WAIT_CI', reason='Independent review passed', wait_ticks=0)
            else:
                amended = require_current_admission(standards_context, driver, effect=lambda: driver.amend(current, deepcopy(state['findings']), run_id))
                require(amended != current and amended['head'] != current['head'], 'Amendment made no commit progress')
                require(all(amended[k] == current[k] for k in current if k != 'head'), 'Amendment changed base or PR identity')
                require(require_current_admission(standards_context, driver, effect=lambda: driver.snapshot()) == amended, 'Published amendment is not current')
                paths = getattr(driver, 'last_amendment_paths', None)
                standards_options = dict(standards_context=standards_context,
                    standards_binding=standards_binding, run_id=run_id)
                evidence = getattr(driver, 'standards_evidence', None)
                if callable(evidence):
                    standards_options.update(evidence(run_id, 'amendment'))
                if _compact_standards_enabled(standards_options['standards_context']):
                    from .gates import validate_standards_review
                    require_current_admission(standards_context, driver, effect=lambda: validate_standards_review(standards_options['standards_context'], role='amendment',
                        binding=standards_options['standards_binding'], run_id=run_id, paths=paths,
                        findings=state['findings']))
                if paths is not None and evidence_only(paths, config.get('evidence_paths', [])):
                    state['cycles'] -= 1  # Evidence/documentation-only amendments do not consume a cycle.
                    state['evidence_only_amendments'] += 1
                state.update(candidate=amended, phase='REVIEW', last_review=None, reason='Amendment published; fresh critic required', wait_ticks=0)
            state['history'].append(state['inflight'])
            state['inflight'] = None
            store.save(state)
        except Exception as exc:
            # Retain intent on any uncertain operation; an operator must reconcile.
            state.update(phase='PAUSED', reason=_pause_diagnostic(
                'REVIEW_LOOP_DRIVER_FAILURE', f'{type(exc).__name__}: {exc}'))
            store.save(state)
        return state
