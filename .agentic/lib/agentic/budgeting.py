"""AWF-242 modes and enrollment facade over the canonical routing usage ledger.

Fresh setup explicitly installs new_project_settings(). Missing fields in an
existing installation mean legacy behavior, never implicit consent to disable.
Budget accounting never confers dispatch, security, recovery or merge authority.
"""
from copy import deepcopy
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path

from .budget_enrollment import ProtectedDatabase, encoded, require, text_id

SETTINGS_KEYS = frozenset({'accounting_enabled', 'enforcement_enabled',
                           'max_tokens_per_ticket', 'max_tokens_per_project', 'enforcement_mode'})
REQUIRED_SETTINGS_KEYS = SETTINGS_KEYS - {'enforcement_mode'}


def pre_run_enabled(settings):
    return settings.get('enforcement_enabled', False) and settings.get('enforcement_mode', 'strict') == 'pre_run'


def fresh_settings():
    return dict(accounting_enabled=False, enforcement_enabled=False,
                max_tokens_per_ticket=4_000_000, max_tokens_per_project=1_000_000_000)


def new_project_settings():
    """Explicit provisioning only; never an absent/partial-block fallback."""
    return dict(accounting_enabled=True, enforcement_enabled=True, enforcement_mode='pre_run',
                max_tokens_per_ticket=6_000_000_000, max_tokens_per_project=600_000_000_000)


def budget_readiness(settings, *, provider='codex'):
    """Read-only setup diagnostics; reports never qualify or enable a host."""
    if not settings.get('enforcement_enabled', False):
        return dict(status='OFF', missing=[], admission_required=False)
    if pre_run_enabled(settings):
        return dict(status='ADMISSION_REQUIRED' if provider == 'codex' else 'BUDGET_NOT_READY',
            reason='PRE_RUN_CHECK_REQUIRED' if provider == 'codex' else 'UNSUPPORTED_PROVIDER',
            provider=provider, enforcement_mode='pre_run', admission_required=True,
            missing=['accounted_usage', 'reservation_estimate'] if provider == 'codex' else ['supported_provider'],
            ticket_headroom_tokens=None, project_headroom_tokens=None,
            running_run_may_overshoot=True)
    missing = ['trusted_host_enrollment', 'reservation_estimate', 'qualification_receipt']
    if provider != 'codex':
        return dict(status='BUDGET_NOT_READY', reason='UNSUPPORTED_PROVIDER',
                    provider=provider, missing=['supported_provider'], admission_required=True)
    return dict(status='BUDGET_NOT_READY', reason='HOST_QUALIFICATION_REQUIRED',
                provider=provider, missing=missing, admission_required=True)


def legacy_settings():
    """Diagnostic only: retain the installed legacy engine and its actual caps.

    No lifetime cap existed in 1.9.5. This marker cannot enter the new engine or
    be edited; versioned adoption must select an explicit new disposition.
    """
    return dict(accounting_enabled=True, enforcement_enabled=True,
                max_tokens_per_ticket=None, max_tokens_per_project=None,
                legacy_behavior='PRESERVE_INSTALLED_POLICY')


def resolve_settings(operating, *, fresh=False):
    """Resolve a budgeting block without guessing an installation's age.

    Only the trusted setup caller may declare fresh=True. Upgrade callers leave
    it false and continue using the legacy engine until explicit owner adoption.
    An explicit malformed/null block fails instead of falling back to defaults.
    """
    require(isinstance(operating, dict), 'Operating settings must be an object')
    require(type(fresh) is bool, 'Fresh setup classification must be boolean')
    if 'budgeting' in operating:
        return validate_settings(operating['budgeting'])
    return fresh_settings() if fresh else legacy_settings()


def validate_settings(value):
    require(isinstance(value, dict) and REQUIRED_SETTINGS_KEYS <= set(value) <= SETTINGS_KEYS,
            'Explicit complete 1.9.6 budget settings required')
    require(value.get('enforcement_mode', 'strict') in ('strict', 'pre_run'),
            'Budget enforcement_mode must be strict or pre_run')
    for key in ('accounting_enabled', 'enforcement_enabled'):
        require(type(value[key]) is bool, key + ' must be boolean')
    for key in ('max_tokens_per_ticket', 'max_tokens_per_project'):
        require(type(value[key]) is int and 0 < value[key] <= 2**63 - 1, key + ' must be a positive signed 64-bit integer')
    require(value['accounting_enabled'] or not value['enforcement_enabled'], 'Enforcement requires accounting')
    return deepcopy(value)


def transition_settings(current, changes):
    result = validate_settings(current)
    require(isinstance(changes, dict) and bool(changes) and set(changes) <= SETTINGS_KEYS,
            'Budget changes require supported settings only; identity assertions are not settings')
    result.update(deepcopy(changes))
    if changes.get('accounting_enabled') is False and 'enforcement_enabled' not in changes:
        result['enforcement_enabled'] = False
    return validate_settings(result)


def settings_hash(value):
    return hashlib.sha256(encoded(validate_settings(value)).encode('utf-8')).hexdigest()


def codex_usage(events):
    """Sum completed-turn input/output; cached input is a subset, not extra.

    Missing/malformed usage, an interrupted tail, or no completed turn is
    UNKNOWN. CLI reports do not authenticate provider billing or establish a
    token enforcement capability.
    """
    return codex_usage_observation(events)['actual_tokens']


def codex_usage_observation(events, *, stream_complete=True):
    """Separate completed usage from a diagnostic lower bound on an open tail.

    Process failure is independent of telemetry completeness. Legacy completed
    events without turn.started remain supported by accounting-only hosts.
    """
    total, seen, unfinished, open_turn, unknown = 0, False, False, False, not stream_complete
    for event in events:
        if not isinstance(event, dict):
            unknown = True
            continue
        kind = event.get('type')
        if not isinstance(kind, str) or kind not in (
                'thread.started', 'turn.started', 'turn.completed', 'turn.failed',
                'item.started', 'item.updated', 'item.completed', 'error'):
            unknown = True
            continue
        if kind == 'turn.failed' or kind == 'error' and unfinished:
            unknown = True
        if kind == 'turn.started':
            unknown |= open_turn
            open_turn = True
        if kind in ('turn.started', 'item.started', 'item.updated', 'item.completed'):
            unfinished = True
        if kind != 'turn.completed':
            continue
        unfinished = False
        open_turn = False
        seen = True
        usage = event.get('usage')
        if not isinstance(usage, dict) or any(type(usage.get(key)) is not int or usage[key] < 0
                for key in ('input_tokens', 'output_tokens')):
            unknown = True
            continue
        count = total + usage['input_tokens'] + usage['output_tokens']
        if count > 2**63 - 1:
            unknown = True
        else:
            total = count
    return dict(actual_tokens=total if seen and not unfinished and not unknown else None,
                lower_bound_tokens=total)


def codex_jsonl_usage(raw, *, stream_complete=True):
    """Parse a final object without a newline only with complete transport.

    The caller establishes an observed integer returncode and drained stdout,
    or passes stream_complete=False. An unparseable tail always poisons the total.
    """
    from .canonical import loads
    def events():
        completions = set()
        for line in raw.splitlines():
            try:
                event = loads(line.decode('utf-8', 'strict'))
                if isinstance(event, dict) and event.get('type') == 'turn.completed':
                    identity = hashlib.sha256(json.dumps(event, sort_keys=True,
                        separators=(',', ':')).encode('utf-8')).digest()
                    if identity in completions:
                        yield None  # Replay poisons the total, without another delta.
                        continue
                    completions.add(identity)
                yield event
            except (ValueError, UnicodeError, TypeError, RecursionError):
                yield None
    return codex_usage_observation(events(), stream_complete=stream_complete)


def subprocess_budget_outcome(binding, selected, *, session_id, actual_tokens, success,
                              failure_kind='unknown'):
    """Normalize verified CLI completion for both trusted subprocess hosts.

    The caller verifies terminal process/log evidence. Missing thread or usage
    stays explicitly unknown; a failed command never becomes a successful run.
    """
    from .canonical import canonical
    context_known = text_id(session_id)
    require(type(success) is bool and (context_known or not success and session_id is None),
            'Successful CLI completion requires an observed context')
    context = session_id if context_known else binding['session_id']
    result = dict(actual_model=selected['model'], actual_reasoning_effort=selected['reasoning_effort'],
        actual_context_id=context, actual_tokens=actual_tokens, actual_cost_microusd=None,
        success=success, validation_passed=False, independent_review_passed=False, escaped_defect=False,
        observation_id=('codex-session-usage:' if context_known else 'codex-launch-usage:') +
            hashlib.sha256(canonical(context)).hexdigest())
    if not success:
        result['failure_kind'] = failure_kind
    if not context_known:
        result['actual_context_observed'] = False
    return result


def protected_state_roots(*roots):
    """Canonical exclusions including the loaded runtime, for every state store."""
    return tuple(dict.fromkeys(Path(root).resolve() for root in (*roots, Path(__file__).resolve().parents[3])))


def project_ledger_path(project_id, *, path=None, accounting_enabled, worktree_roots=(), previous_paths=()):
    """One host-owned lifetime ledger per project, independent of checkouts.

    AWF_STATE_HOME selects the host state directory; otherwise use the platform
    state home. A reviewed explicit path supports existing ledger migrations.
    Resolution is read-only, and unavailable state never blocks OFF work.
    """
    from . import ValidationError
    from .path_containment import is_within, is_reparse_point
    explicit = path is not None
    try:
        require(text_id(project_id), 'Budget project identity is unavailable')
        if path is None:
            home = os.environ.get('AWF_STATE_HOME')
            if home is None:
                home = (os.environ.get('LOCALAPPDATA') if os.name == 'nt' else
                        os.environ.get('XDG_STATE_HOME'))
                if home is None and os.name != 'nt':
                    home = str(Path.home() / '.local/state')
            require(isinstance(home, str) and bool(home.strip()) and Path(home).is_absolute(),
                    'Host state home is unavailable or not absolute')
            path = Path(home) / 'awf/projects' / hashlib.sha256(project_id.encode('utf-8')).hexdigest() / 'routing.sqlite3'
        candidate = Path(path)
        require(candidate.is_absolute(), 'Project ledger path must be absolute')
        for parent in (candidate, *candidate.parents):
            require(not is_reparse_point(parent),
                    'Project ledger path traverses a link/reparse point')
        candidate = candidate.resolve()
        require(not any(is_within(candidate, root) for root in protected_state_roots(*worktree_roots)),
                'Project ledger must be outside worker and reviewer worktrees')
        require(explicit or not any(Path(prior).exists() and Path(prior).resolve() != candidate
                                    for prior in previous_paths),
                'Preserve/migrate existing per-host budget history before selecting the canonical ledger')
        return candidate
    except (OSError, RuntimeError, ValueError, TypeError, ValidationError) as exc:
        if accounting_enabled:
            detail = str(exc) + '; ' if isinstance(exc, ValidationError) else ''
            raise ValidationError('Enabled budgeting cannot resolve the canonical project ledger; ' + detail +
                'configure an absolute host-owned AWF_STATE_HOME or budget_ledger_path outside worktrees') from exc
        return None


def subprocess_budget_request(binding, *, worker_context_id=None, stream=None):
    """Conservative routing facts for an explicitly dispatched CLI run."""
    value = dict(ticket_id=binding['ticket_id'], role=binding['role'],
        agent_id=binding['session_id'], context_id=None, phase=binding['role'],
        task_class='awf-subprocess', complexity='high', risk='high',
        uncertainty='high', verification='none', risk_flags=[],
        reservation_tokens=None, reservation_cost_microusd=None)
    if binding['role'] in ('critic', 'specialist'):
        require(worker_context_id is None or text_id(worker_context_id), 'Review worker context is invalid')
        # A standalone review has no enrolled worker to compare. UNKNOWN is
        # diagnostic, never an observed execution or an independence attestation.
        value['worker_context_id'] = worker_context_id if worker_context_id is not None else 'UNKNOWN'
        value['worker_context_observed'] = worker_context_id is not None
    if stream is not None:
        value['stream'] = stream
    return value


def policy_repository_root(repository_root, operating):
    """Only trusted construction selects the checkout; provenance is data."""
    root = Path(repository_root).resolve(strict=True)
    provenance_path = operating.provenance.get('path')
    require(not provenance_path or Path(provenance_path).resolve().parent == root,
            'Operating snapshot provenance disagrees with the accepted repository root')
    return root


def accepted_budget_snapshot(repository_root, governance, operating, *, credential_envs=()):
    """Read policy only from the repository selected by trusted construction."""
    from .operating import validate_snapshot
    from .protected_settings import budget_snapshot
    validate_snapshot(operating, governance)
    root = policy_repository_root(repository_root, operating)
    return budget_snapshot(root, governance, operating, credential_envs=credential_envs)


class ControllerBudgeting:
    """Lazy trusted-host bridge shared by dispatch and review adapters.

    ``session_id`` is the host execution identity allocated before launch, not
    a predicted Codex thread. The host must observe the actual context/usage at
    completion. Neither ticket content nor process ancestry enrolls a run.
    Constructing an OFF context opens no enrollment or accounting database.
    """
    def __init__(self, path, governance, operating, host, *, repository_root, worktree_roots=(), legacy_store=None, credential_envs=()):
        from .budget_enrollment import EnrollmentRegistry
        operating = accepted_budget_snapshot(repository_root, governance, operating,
            credential_envs=credential_envs)
        self.governance = deepcopy(governance)
        self.operating = operating
        self.settings = resolve_settings(operating.config)
        self.host = host
        self.legacy_store = legacy_store
        self.worktree_roots = worktree_roots = protected_state_roots(*worktree_roots)
        require(path is not None or not self.settings['accounting_enabled'],
                'Enabled budgeting requires the canonical project ledger')
        self.database = None if path is None else ProtectedDatabase(path, worktree_roots)
        self.registry = None if path is None else EnrollmentRegistry(self.database.path.with_suffix('.enrollment.sqlite'), host, worktree_roots)
        if pre_run_enabled(self.settings):
            contexts = getattr(host, '_pre_run_contexts', None)
            if contexts is None:
                contexts = host._pre_run_contexts = {}
            contexts[self.governance['project']['id']] = self

    @property
    def operations(self):
        from .budget_enrollment import OperationalRegistry
        operations = OperationalRegistry.for_project(self.governance['project']['id'], self.worktree_roots,
            retry_limit=self.governance['execution']['model_routing']['reconciliation']['max_reconciled_incident_retries_per_ticket'])
        operations.ceiling_source = self._operational_retry_ceiling
        return operations

    def _operational_retry_ceiling(self):
        # An optional ledger is a ceiling source, never an OFF availability
        # dependency. Copy a readable protected ceiling into operational state;
        # once recorded, that reduction survives loss/corruption of this source.
        # No usage, failures, enrollment or accounting schema is read/created.
        try:
            from .model_routing import _current_retry_ceiling
            db = self._recovery_database()
            if db is not None:
                try:
                    ceiling = _current_retry_ceiling(db, self.governance['project']['id'])
                    if ceiling is not None:
                        require(type(ceiling['retry_limit']) is int and ceiling['retry_limit'] >= 0,
                                'Optional protected retry ceiling is invalid')
                        return ceiling['retry_limit']
                finally:
                    db.close()
        except Exception:
            # This entire source (including path validation, decoding, query
            # and close) is optional. Required operational state is validated
            # separately and never passes through this availability fallback.
            pass
        return None

    def start_execution(self, binding):
        limit = self.governance['execution']['model_routing']['reconciliation']['max_reconciled_incident_retries_per_ticket']
        self.operations.begin(binding, limit)

    def advance(self, store, *args, **kwargs):
        """Advance local lifecycle with the validated, effective mode."""
        require('budgeting' not in kwargs, 'Caller cannot replace the validated budget mode')
        settings = None if 'legacy_behavior' in self.settings else self.settings
        return store.advance(*args, budgeting=settings, **kwargs)

    def transition(self, *args, **kwargs):
        from .lifecycle import transition
        require('budgeting' not in kwargs, 'Caller cannot replace the validated budget mode')
        settings = None if 'legacy_behavior' in self.settings else self.settings
        return transition(*args, budgeting=settings, **kwargs)

    def _ledger(self):
        from .model_routing import RoutingLedger
        require(self.database is not None, 'Retained budget completion requires the canonical project ledger')
        # Apply the same containment/link checks before RoutingLedger opens it.
        with self.database.transaction(''):
            pass
        return RoutingLedger(self.database.path, worktree_roots=self.worktree_roots)

    def admit(self, binding, selected, *, stream=None, enrolled=True):
        from .budget_enrollment import validate_binding
        from .model_routing import policy_from_config
        require(type(enrolled) is bool, 'Enrollment classification must be boolean')
        if not enrolled:
            self.operations.admit(binding)
            return None  # Operational recovery applies without enrollment/usage.
        if binding.get('role') not in ('worker', 'fix', 'critic', 'specialist'):
            return None
        if 'legacy_behavior' in self.settings:
            return None  # Existing legacy host controls remain the host's responsibility.
        if binding['role'] in ('critic', 'specialist'):
            self.operations.worker_contexts(binding)
        self.operations.admit(binding)
        if not self.settings['accounting_enabled']:
            return None
        binding = validate_binding(binding)
        require(binding['project_id'] == self.governance['project']['id'], 'Budget project identity differs')
        require(not self.settings['enforcement_enabled'] or 'claude' not in selected.get('model', '').lower(),
                'BUDGET_NOT_READY: UNSUPPORTED_PROVIDER: Claude token enforcement unavailable')
        observer = getattr(self.host, 'observe_budget_admission', None)
        require(callable(observer), 'Trusted-host budget admission observer unavailable')
        observed = observer(deepcopy(binding), deepcopy(selected))
        require(isinstance(observed, dict) and set(observed) == {'request', 'capabilities', 'limits_enforced'},
                'Budget admission observation is malformed')
        require(type(observed['limits_enforced']) is bool, 'Host limit capability must be observed')
        pre_run = pre_run_enabled(self.settings)
        require(pre_run or not self.settings['enforcement_enabled'] or observed['limits_enforced'],
                'BUDGET_NOT_READY: qualification_receipt and reservation_estimate required; '
                'Budget enforcement requires observed host token limits')
        request = deepcopy(observed['request'])
        if pre_run and request.get('reservation_tokens') is None:
            from .pre_run_budgeting import conservative_estimate
            request['reservation_tokens'] = conservative_estimate()
        if binding['role'] in ('critic', 'specialist'):
            contexts = self.operations.worker_contexts(binding)
            request['worker_context_ids'] = sorted(set(request.get('worker_context_ids', [])) |
                                                    {row['context_id'] for row in contexts})
        require(request.get('ticket_id') == binding['ticket_id'] and request.get('role') == binding['role'],
                'Budget request differs from admission identity')
        # Verify the launch pair before creating a reservation, including floors.
        from .model_routing import select_route
        policy = policy_from_config(self.governance)
        route = select_route(policy, request, observed['capabilities'],
                             operating=self.operating, governance=self.governance)
        require(route['status'] == 'ready' and all(route[key] == selected.get(key)
                for key in ('model', 'reasoning_effort')), 'Budget route differs from the host launch route')
        if not pre_run:
            self.registry.enroll(binding)
        reservation = self._ledger().reserve(binding['project_id'], policy, request, observed['capabilities'],
            operating=self.operating, governance=self.governance, budget_registry=self.registry, budget_binding=binding,
            legacy_store=self.legacy_store)
        require(reservation['status'] == 'reserved', 'Budget routing admission refused: ' + str(reservation))
        require(all(reservation[key] == selected.get(key) for key in ('model', 'reasoning_effort')),
                'Budget recovery route differs from the host launch route')
        admission = {'binding': binding, 'reservation': reservation}
        if pre_run:
            # This trusted in-process context enables only the admission bridge;
            # it neither enrolls nor qualifies the strict native limiter.
            from .pre_run_budgeting import prepare_launch
            plan = prepare_launch(self, admission)
            if plan is not None:
                admission['limiter_plan'] = plan
            return admission
        binder = getattr(self.host, 'bind_budget_reservation', None)
        if self.settings['enforcement_enabled'] and callable(binder):
            plan = binder(deepcopy(admission))
            require(isinstance(plan, dict) and plan.get('limits_enforced') is True,
                    'BUDGET_NOT_READY: reservation limiter binding unavailable')
            admission['limiter_plan'] = plan
        return admission

    def _recovery_database(self):
        """Open existing protected recovery evidence read-only, never create it."""
        import sqlite3
        from .controller_state import is_link_component
        from .path_containment import is_within
        if self.database is None:
            return None
        path = self.database.path
        for parent in (path, *path.parents):
            require(not is_link_component(parent),
                    'Protected state path traverses a link/reparse point')
        if not path.is_file():
            return None
        require(path.stat().st_nlink == 1, 'Protected state has multiple hardlinks')
        require(not any(is_within(path, root) for root in self.database.worktree_roots),
                'Protected state must be outside worker worktrees')
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
        db.row_factory = sqlite3.Row
        return db

    def operational_failure_resolved(self, admission, binding=None):
        """Admission trusts only bounded operational resolution, in every mode."""
        if admission is not None:
            require(binding is None or binding == admission['binding'],
                    'Operational resolution differs from retained execution identity')
            binding = admission['binding']
        return binding is not None and self.operations.resolved(binding)

    def migrate_operational_recovery(self):
        """Explicit trusted upgrade step before resuming legacy-only history.

        Quiesce dispatch, select the verified old ledger and import failures,
        consumed resolutions and the retained retry ceiling. No usage/charge or
        old ledger bytes change. OFF admission never performs this migration.
        Missing/corrupt migration sources refuse rather than imply fresh state.
        """
        from .model_routing import RoutingLedger
        db = self._recovery_database()
        require(db is not None, 'Explicit recovery migration requires verified legacy budget history')
        try:
            db.execute('BEGIN')
            return RoutingLedger._migrate_operational_recovery(db, self.governance['project']['id'],
                self.operations)
        finally:
            db.close()

    def complete(self, admission, observation, *, failed=False):
        require(type(failed) is bool, 'Operational failure classification must be boolean')
        if admission is None:
            return None
        observer = getattr(self.host, 'observe_budget_outcome', None)
        require(callable(observer), 'Trusted-host budget outcome observer unavailable')
        outcome = observer(deepcopy(admission), deepcopy(observation))
        require(isinstance(outcome, dict), 'Budget outcome observation is malformed')
        outcome = deepcopy(outcome)
        if failed and outcome.get('success') is True:
            outcome.update(success=False, failure_kind='unknown')
        outcome.setdefault('actual_tokens', None)  # RoutingLedger's UNKNOWN normalization.
        require(text_id(outcome.get('observation_id')), 'Budget outcome needs an immutable usage observation')
        binding = admission['binding']
        ledger = self._ledger()
        # A crash between settlement and the adapter's receipt must not charge
        # twice. Only the exact saved observation can recover a closed run.
        with ledger._transaction() as db:
            row = db.execute('SELECT * FROM model_runs WHERE run_id=?', (binding['run_id'],)).fetchone()
            require(row is not None and json.loads(row['request']).get('_budget_binding') == binding,
                    'Budget completion differs from admission identity')
            if row['status'] != 'reserved':
                saved = json.loads(row['outcome'] or '{}')
                derived = {'operating_hash', 'operating_state', 'violations', 'settled_at'}
                require({k: v for k, v in saved.items() if k not in derived} ==
                        {k: v for k, v in outcome.items() if k not in derived}
                        and ('operating_hash' not in outcome or outcome['operating_hash'] == row['operating_hash']),
                        'Budget completion replay differs from retained observation')
                result = {'status': row['status'], 'run_id': binding['run_id'],
                        'accepted': not saved['violations'], 'violations': saved['violations'],
                        'operating_hash': row['operating_hash'], 'policy_sha256': row['policy_hash'],
                        'actual_model': saved['actual_model'], 'actual_reasoning_effort': saved['actual_reasoning_effort']}
            else:
                result = None
        result = result if result is not None else ledger.settle(binding['run_id'], outcome)
        security = [v for v in result['violations'] if v not in
                    ('host token ceiling overrun', 'host cost ceiling overrun')]
        if security:
            self.operations.quarantine(binding, security)
        return result


def require_unused_usage_observation(db, observation_id):
    """Consume through the caller's model_runs update under BEGIN IMMEDIATE.

    Both settlement interfaces hold the canonical write lock across this check
    and their outcome write. Retained outcomes (including bridged history) are
    the consumption record; no separate usage ledger or history rewrite is needed.
    """
    require(text_id(observation_id), 'Settlement requires immutable host observation identity')
    for other in db.execute('SELECT outcome FROM model_runs WHERE outcome IS NOT NULL'):
        require(json.loads(other['outcome']).get('observation_id') != observation_id,
                'Usage observation already belongs to another run')


def admit_totals(db, project_id, ticket_id, settings, tokens):
    """Check lifetime totals while holding RoutingLedger's BEGIN IMMEDIATE lock.

    Legacy rows remain charged conservatively. Explicit OFF/unattributed runs
    have no usage charge; unknown enabled usage retains its reservation.
    """
    rows = db.execute('SELECT * FROM model_runs WHERE project_id=?', (project_id,)).fetchall()
    charged = []
    for row in rows:
        request = json.loads(row['request'])
        mode = request.get('_budgeting')
        if mode is not None and not (mode['accounting_enabled'] and mode['attributable']):
            continue
        outcome = json.loads(row['outcome'] or '{}')
        require(row['actual_tokens'] is not None or not request.get('_reservation_unknown'),
                'Reservation estimate is UNKNOWN; enforced admission unavailable')
        require(row['status'] == 'reserved' or row['actual_tokens'] is not None,
                'Historical usage is UNKNOWN; enforced admission unavailable')
        require(row['status'] == 'reconciled' or not (outcome.get('budget_overrun') or
                set(outcome.get('violations', [])) & {'host token ceiling overrun', 'host cost ceiling overrun'}),
                'Unresolved budget overrun; owner recovery required')
        charged.append(row)
    def used(history):
        return sum(row['actual_tokens'] if row['actual_tokens'] is not None else row['reserved_tokens'] for row in history)
    require(used(charged) + tokens <= settings['max_tokens_per_project'], 'Lifetime project token budget exhausted')
    require(used([row for row in charged if row['ticket_id'] == ticket_id]) + tokens <= settings['max_tokens_per_ticket'],
            'Ticket token budget exhausted')


def bridge_stage_one(db):
    """Seal the pre-integration table as an archive; charge each identity once.

    Called within routing schema initialization's write transaction. Source rows
    are retained byte-for-byte. Stage one recorded no times: UNKNOWN placeholders
    are retained instead of inventing historical run/closure timestamps.
    """
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='budget_charges'").fetchone() is None:
        return
    for row in db.execute('SELECT * FROM budget_charges').fetchall():
        source_hash = hashlib.sha256(encoded(dict(row)).encode()).hexdigest()
        prior = db.execute('SELECT request FROM model_runs WHERE run_id=?', (row['run_id'],)).fetchone()
        if prior is not None:
            require(json.loads(prior['request']).get('_legacy_budget_source_sha256') == source_hash,
                    'Stage-one charge conflicts with canonical run identity; preserve both and reconcile')
            continue
        binding = json.loads(row['binding'])
        settings = validate_settings(json.loads(row['settings']))
        from .budget_enrollment import validate_binding
        validate_binding(binding)
        require((row['run_id'], row['project_id'], row['ticket_id']) ==
                (binding['run_id'], binding['project_id'], binding['ticket_id']), 'Stage-one charge binding mismatch')
        require(row['status'] in ('RESERVED', 'UNKNOWN', 'SETTLED'), 'Unrecognized stage-one charge status')
        request = {'role': binding['role'], '_budget_binding': binding,
                   '_budgeting': {**settings, 'attributable': True}, 'task_class': 'enrolled-host-run',
                   '_legacy_budget_source_sha256': source_hash}
        route = {'model': 'unobserved', 'reasoning_effort': 'unobserved', 'simple': False, 'high_risk': True}
        status = 'reserved' if row['status'] == 'RESERVED' else 'quarantined' if row['budget_overrun'] else 'settled'
        outcome = None if status == 'reserved' else encoded({
            'observation_id': row['observation_id'], 'budget_overrun': bool(row['budget_overrun']),
            'success': False, 'actual_usage_known': row['actual_tokens'] is not None,
            'historical_time': 'UNKNOWN',
            'violations': ['host token ceiling overrun'] if row['budget_overrun'] else []})
        db.execute("""INSERT INTO model_runs
            (run_id,project_id,ticket_id,role,agent_id,phase,created_at,day,policy_hash,status,
             reserved_tokens,reserved_cost,actual_tokens,actual_cost,escalated,request,route,outcome,operating_hash)
            VALUES(?,?,?,?,?,?,'UNKNOWN','UNKNOWN','enrolled-budget-1',?,?,NULL,?,NULL,0,?,?,?,NULL)""",
            (binding['run_id'], binding['project_id'], binding['ticket_id'], binding['role'], binding['session_id'],
             'enrolled-host-run', status, row['reserved_tokens'], row['actual_tokens'], encoded(request), encoded(route), outcome))
    for operation in ('INSERT', 'UPDATE', 'DELETE'):
        db.execute(f"CREATE TRIGGER IF NOT EXISTS stage_one_budget_no_{operation.lower()} BEFORE {operation} ON budget_charges BEGIN SELECT RAISE(ABORT,'archived budget charges; use canonical routing ledger'); END")


@contextmanager
def legacy_reservation_snapshot(store, canonical_path, project_id, *, enabled):
    """Freeze an external source through admission; same-file rows use its lock.

    OFF never opens a source. Trusted controllers supply their existing Store,
    rather than accepting a worker assertion that history has been imported.
    """
    if not enabled or store is None:
        yield ()
        return
    from .store import Store
    require(isinstance(store, Store), 'Legacy reservation source must be a trusted Store')
    if store.path.resolve() == Path(canonical_path).resolve():
        yield ()
        return
    with store.transaction() as db:
        retained = db.execute('SELECT rowid AS _source_id,* FROM reservations').fetchall()
        require(not retained or store.project_id == project_id,
                'Legacy reservation source differs from the admitted project')
        yield retained


class BudgetLedger(ProtectedDatabase):
    """Enrollment facade over RoutingLedger's sole authoritative model_runs.

    No second usage table is created. Hosts may use this facade for an enrolled
    run without routing, or RoutingLedger.reserve with the same registry/binding;
    the run ID is shared and cannot be charged twice. Existing routing history
    participates in lifetime admission under the same SQLite write lock.
    """
    def __init__(self, path, registry, worktree_roots=()):
        super().__init__(path, worktree_roots)
        self.registry = registry

    def _routing(self):
        from .model_routing import RoutingLedger
        # Apply the protected-state path/permission checks before schema access.
        with self.transaction(''):
            pass
        return RoutingLedger(self.path, worktree_roots=self.worktree_roots)

    @staticmethod
    def validate_legacy_imports(db, project_id, reservations):
        """Validate retained source rows and their actual canonical charges.

        The caller holds both the source snapshot lock and the canonical write
        lock through admission. Proofs are protected import records, not owner
        authorization or independent release provenance. Never trust a proof's
        claimed canonical digest without deriving the charge from the source.
        """
        import re
        from .upgrade import _budget_row_hash, _legacy_reservation_row
        # The selected canonical database may itself be the legacy Store. Read
        # it under the very same write lock, even when no external source was
        # supplied. A caller cannot bypass retained history by omitting rows.
        reservations = list(reservations)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reservations'").fetchone():
            retained = db.execute('SELECT rowid AS _source_id,* FROM reservations').fetchall()
            owner = db.execute("SELECT value FROM meta WHERE key='project'").fetchone()
            require(not retained or owner is not None and owner['value'] == project_id,
                    'Legacy reservation source differs from the admitted project')
            reservations.extend(retained)
        if not reservations:
            return
        message = ('Unproven legacy reservation import; preserve/import all retained '
                   'state-store reservations into the canonical routing ledger before admission')
        require(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='budget_history_imports'").fetchone()
                is not None, message)
        columns = [r['name'] for r in db.execute('PRAGMA table_info(model_runs)')]
        for entry in reservations:
            legacy = dict(entry)
            source_id = str(legacy.pop('_source_id'))
            source_digest = _budget_row_hash(legacy)
            expected_digest = _budget_row_hash(_legacy_reservation_row(legacy, project_id, columns))
            actual = db.execute('SELECT * FROM model_runs WHERE run_id=?', (legacy['run_id'],)).fetchone()
            require(actual is not None and _budget_row_hash(actual) == expected_digest, message)
            proofs = db.execute("SELECT * FROM budget_history_imports WHERE source_table='reservations' "
                'AND source_id=? AND run_id=?', (source_id, legacy['run_id'])).fetchall()
            require(any(isinstance(p['source_sha256'], str) and
                        re.fullmatch('[0-9a-f]{64}', p['source_sha256']) and
                        p['source_row_sha256'] == source_digest and
                        p['canonical_row_sha256'] == expected_digest for p in proofs), message)

    def reserve(self, binding, settings, tokens, *, legacy_reservations=()):
        from datetime import datetime, timezone
        settings = validate_settings(settings)
        if not settings['accounting_enabled']:
            return {'status': 'OFF', 'budget_required': False, 'created': False}
        if not self.registry.enrolled(binding):
            return {'status': 'UNKNOWN', 'budget_required': False, 'attribution': 'UNKNOWN', 'created': False}
        unknown = tokens is None and not settings['enforcement_enabled']
        require(unknown or (type(tokens) is int and 0 < tokens <= 2**63 - 1),
                'Enforcement requires a positive token reservation; accounting estimates may be UNKNOWN')
        stored_tokens = 0 if unknown else tokens
        with self._routing()._transaction() as db:
            self.validate_legacy_imports(db, binding['project_id'], legacy_reservations)
            old = db.execute('SELECT * FROM model_runs WHERE run_id=?', (binding['run_id'],)).fetchone()
            if old is not None:
                request = json.loads(old['request'])
                require(request.get('_budget_binding') == binding and
                        request.get('_budgeting') == {**settings, 'attributable': True} and
                        old['reserved_tokens'] == stored_tokens and bool(request.get('_reservation_unknown')) == unknown,
                        'Reservation identity collision')
                return {'status': self._status(old), 'run_id': binding['run_id'], 'settings_hash': settings_hash(settings), 'created': False}
            if settings['enforcement_enabled']:
                admit_totals(db, binding['project_id'], binding['ticket_id'], settings, tokens)
            now = datetime.now(timezone.utc).isoformat()
            request = {'role': binding['role'], '_budget_binding': binding,
                       '_budgeting': {**settings, 'attributable': True}, 'task_class': 'enrolled-host-run'}
            if unknown:
                request['_reservation_unknown'] = True
            route = {'model': 'unobserved', 'reasoning_effort': 'unobserved', 'simple': False, 'high_risk': True}
            db.execute("""INSERT INTO model_runs
                (run_id,project_id,ticket_id,role,agent_id,phase,created_at,day,policy_hash,status,
                 reserved_tokens,reserved_cost,actual_tokens,actual_cost,escalated,request,route,outcome,operating_hash)
                VALUES(?,?,?,?,?,?,?,?,?,'reserved',?,NULL,NULL,NULL,0,?,?,NULL,NULL)""",
                (binding['run_id'], binding['project_id'], binding['ticket_id'], binding['role'],
                 binding['session_id'], 'enrolled-host-run', now, now[:10], 'enrolled-budget-1',
                 stored_tokens, encoded(request), encoded(route)))
        return {'status': 'RESERVED', 'run_id': binding['run_id'], 'settings_hash': settings_hash(settings), 'created': True}

    @staticmethod
    def _status(row):
        if row['status'] == 'reserved':
            return 'RESERVED'
        return 'UNKNOWN' if row['actual_tokens'] is None else 'SETTLED'

    def settle(self, binding, tokens, observation_id):
        """Admission-time mode survives later OFF settings; UNKNOWN is never zero."""
        from datetime import datetime, timezone
        require(self.registry.enrolled(binding), 'Settlement requires the exact enrolled identity')
        require(tokens is None or (type(tokens) is int and 0 <= tokens <= 2**63 - 1), 'Observed tokens must be a nonnegative integer or UNKNOWN (null)')
        require(text_id(observation_id), 'Settlement requires immutable host observation identity')
        with self._routing()._transaction() as db:
            row = db.execute('SELECT * FROM model_runs WHERE run_id=?', (binding['run_id'],)).fetchone()
            require(row is not None and json.loads(row['request']).get('_budget_binding') == binding,
                    'Unknown reservation or mismatched identity')
            require(row['phase'] == 'enrolled-host-run',
                    'Routed runs must complete through RoutingLedger.settle to retain host security checks')
            prior = json.loads(row['outcome'] or '{}')
            if row['status'] != 'reserved':
                require(row['actual_tokens'] == tokens and prior.get('observation_id') == observation_id, 'Conflicting or replayed settlement')
                return {'status': self._status(row), 'budget_overrun': bool(prior.get('budget_overrun'))}
            require_unused_usage_observation(db, observation_id)
            settings = json.loads(row['request'])['_budgeting']
            overrun = bool(settings['enforcement_enabled'] and tokens is not None and tokens > row['reserved_tokens'])
            now = datetime.now(timezone.utc).isoformat()
            outcome = {'observation_id': observation_id, 'budget_overrun': overrun, 'success': False,
                       'actual_usage_known': tokens is not None, 'settled_at': now,
                       'violations': ['host token ceiling overrun'] if overrun else []}
            db.execute('UPDATE model_runs SET status=?,actual_tokens=?,outcome=?,closed_day=? WHERE run_id=?',
                       ('quarantined' if overrun else 'settled', tokens, encoded(outcome), now[:10], binding['run_id']))
        return {'status': 'UNKNOWN' if tokens is None else 'SETTLED', 'budget_overrun': overrun}

    def summary(self, project_id):
        require(text_id(project_id), 'Project identity required')
        with self._routing()._transaction() as db:
            rows = db.execute('SELECT * FROM model_runs WHERE project_id=?', (project_id,)).fetchall()
        rows = [r for r in rows if json.loads(r['request']).get('_budgeting') is None or
                (json.loads(r['request'])['_budgeting']['accounting_enabled'] and
                 json.loads(r['request'])['_budgeting']['attributable'])]
        return {'known_tokens': sum(r['actual_tokens'] for r in rows if r['actual_tokens'] is not None),
                'reserved_tokens': sum(r['reserved_tokens'] for r in rows if r['status'] == 'reserved'),
                'unresolved_reserved_tokens': sum(r['reserved_tokens'] for r in rows if r['status'] != 'reserved' and r['actual_tokens'] is None),
                'unknown_runs': sum(r['actual_tokens'] is None and
                                    (r['status'] != 'reserved' or json.loads(r['request']).get('_reservation_unknown', False)) for r in rows),
                'reservations': len(rows), 'budget_overruns': sum(bool(json.loads(r['outcome'] or '{}').get('budget_overrun')) for r in rows)}
