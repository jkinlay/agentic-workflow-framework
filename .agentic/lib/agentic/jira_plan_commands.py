"""Jira planning and protected owner approval; only apply dispatches writes."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import os
import uuid
from weakref import WeakKeyDictionary

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry

from . import ValidationError
from .safeio import Tree
from .specification_checks import bounded_json, safe_path, MAX_FILE, MAX_TOTAL


class CommandError(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise CommandError(message)


def _sha(raw):
    return sha256(raw).hexdigest()


def _time(value):
    _require(isinstance(value, str) and value.endswith('Z'), 'UTC timestamp ending Z required')
    parsed = datetime.fromisoformat(value[:-1] + '+00:00')
    _require(parsed.isoformat(timespec='seconds')[:-6] + 'Z' == value, 'canonical UTC seconds required')
    return parsed


class Inputs:
    """Bounded, confined canonical input snapshots, re-read before publication."""
    def __init__(self, tree):
        self.tree, self.raw = tree, {}

    def read(self, name):
        safe_path(name)
        if name not in self.raw:
            for i in range(len(name.split('/'))):
                parent, handle, leaf = self.tree.parent('/'.join(name.split('/')[:i + 1]))
                _require(leaf in os.listdir(parent if os.name == 'nt' else handle),
                         'input unavailable with canonical spelling')
            self.raw[name] = self.tree.read(name, MAX_FILE)
            _require(sum(map(len, self.raw.values())) <= MAX_TOTAL, 'input inventory bound exceeded')
        return self.raw[name]

    def json(self, name):
        return bounded_json(self.read(name))

    def recheck(self):
        _require(all(self.tree.read(name, MAX_FILE) == raw for name, raw in self.raw.items()),
                 'inputs changed during verification')


def _proposal(value):
    schema = bounded_json((Path(__file__).absolute().parents[2] /
                           'schemas/jira-plan-proposal.schema.json').read_bytes())
    validator = Draft202012Validator(schema, registry=Registry(), format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(value), key=lambda e: str(list(e.absolute_path)))
    if errors:
        error = errors[0]
        location = '/'.join(map(str, error.absolute_path)) or '/'
        raise CommandError('proposal ' + location + ': ' + error.message[:400])


def render_preview(plan):
    """Stable Markdown, escaped so supplied text cannot introduce table rows."""
    def text(value):
        return str(value).translate(str.maketrans({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '|': '&#124;', '\r': ' ', '\n': ' '}))

    lines = ['# Jira plan preview', '', 'Provisional; execution_authority: false.', '',
             'Plan digest: `' + plan['plan_sha256'] + '`', '',
             'Team: ' + text(plan['planning_defaults']['team']), '', '## Epics', '',
             '| ID | Existing key | Summary | Component | Size | Start | Due |',
             '| --- | --- | --- | --- | --- | --- | --- |']
    for row in plan['epics']:
        values = [row['id'], row.get('existing_epic_key', '-')]
        values += [row[k] for k in ('summary', 'component', 'relative_size', 'start_date', 'due_date')]
        lines.append('| ' + ' | '.join(map(text, values)) + ' |')
    lines += ['', '## Tickets', '',
              '| ID | Existing key | Epic | Summary | Start | Due | Priority | Tier | Days | Points | Release | Dependencies |',
              '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for row in sorted(plan['tickets'], key=lambda r: r['id']):
        values = [row['id'], row.get('existing_issue_key', '-')]
        values += [row[k] for k in ('epic', 'summary', 'start_date', 'due_date', 'priority', 'risk_tier')]
        values += [row['estimate']['working_days'], row['story_points'], row.get('milestone') or '-', ', '.join(row['dependencies'])]
        lines.append('| ' + ' | '.join(map(text, values)) + ' |')
    sprint = plan['next_sprint']
    lines += ['', '## Critical path', '', ' -> '.join(map(text, plan['critical_path'])), '',
              '## Sprint', '', text(sprint['goal']), '',
              text(sprint['start_date']) + ' to ' + text(sprint['end_date']), '',
              'Capacity (working days): ' + text(sprint['capacity_working_days']), '',
              'Existing Sprint ID: ' + text(sprint.get('existing_sprint_id', '-')), '',
              'Only the next Sprint is assigned; later work remains dated in the backlog.', '',
              'Required tickets: ' + ', '.join(map(text, sprint['ticket_ids'])), '', '## Milestones', '']
    for row in plan['milestones']:
        lines += ['### ' + text(row['id']), '', 'Sprint ' + text(row['sprint_index']) +
                  '; Release: ' + text(row['release_date']) + '; Component: ' + text(row['component']), '',
                  'Release start: ' + text(row['start_date']) + '; Existing Release ID: ' +
                  text(row.get('existing_release_id', '-')), '',
                  'Demo points: ' + text(row['demo_story']['story_points']) + '; Priority: ' +
                  text(row['demo_story']['priority']) + '; Existing demo key: ' +
                  text(row['demo_story'].get('existing_issue_key', '-')), '',
                  'Demo assignment: ' + ('next Sprint' if row['sprint_index'] == 1 else 'dated backlog'), '',
                  'Show: ' + text(row['what_to_show']), '',
                  'Pass checks: ' + '; '.join(map(text, row['pass_checks'])), '',
                  'Required tickets: ' + ', '.join(map(text, row['required_ticket_ids'])), '']
    return '\n'.join(lines) + '\n'


def propose(root, *, spec, proposal, config='.agentic/PROJECT_CONFIG.yaml', output=None, preview=None):
    """Create new sealed plan and preview files; never replace owner files."""
    from .jira_plan import build_plan, canonical_bytes, PlanError
    try:
        output = output or Path(proposal).with_suffix('.plan.json').as_posix()
        preview = preview or Path(proposal).with_suffix('.preview.md').as_posix()
        for name in (output, preview):
            safe_path(name)
        _require(len({p.casefold() for p in (spec, proposal, config, output, preview)}) == 5,
                 'input/output aliases refused')
        with Tree(root, authenticate_root=False) as tree:
            inputs = Inputs(tree)
            p = inputs.json(proposal)
            _proposal(p)
            plan = build_plan(p, inputs.read(spec), inputs.json(config))
            preview_bytes = render_preview(plan).encode('utf-8')
            _require(all(tree.inspect(n) is None for n in (output, preview)), 'output exists; choose new paths')
            inputs.recheck()
            tree.write_exclusive(output, canonical_bytes(plan))
            tree.write_exclusive(preview, preview_bytes)
        return dict(status='PROPOSED', execution_authority=False, plan=output, preview=preview,
                    plan_sha256=plan['plan_sha256'])
    except (OSError, ValidationError, PlanError, ValueError, TypeError, KeyError) as exc:
        raise CommandError(str(exc)) from exc


def _review_binding(root, inputs, *, plan, spec, review, config, previous, trusted, prior=None):
    from .jira_plan import digest
    from .jira_plan_review import validate_review
    _require(isinstance(previous, (list, tuple)) and len(previous) <= 2 and
             all(isinstance(name, str) for name in previous), 'at most three review rounds')
    reviewed = inputs.json(review)
    rows, artifacts = [], []
    for index, name in enumerate([*previous, review]):
        row = inputs.json(name)
        for path in row['inputs'].values():
            inputs.read(path)
        for finding in row['findings']:
            resolution = finding['resolution']
            if resolution and resolution['owner_decision']:
                decision = inputs.json(resolution['owner_decision']['path'])
                _require(decision['actor'] in [str(x) for x in trusted],
                         'owner decision actor is not a configured trusted owner')
        result, code = validate_review(root, name, [*previous, review][:index], _controller_prior=prior)
        _require(code in (0, 1), 'invalid bound review inputs')
        rows.append((row['round'], _sha(inputs.read(name)), row['plan_sha256'], result['gate']))
        artifacts.append((inputs.read(name), inputs.read(row['inputs']['plan'])))
    paths = reviewed['inputs']
    _require(inputs.read(paths['plan']) == inputs.read(plan), 'review belongs to a different plan')
    _require(inputs.read(paths['spec']) == inputs.read(spec), 'review belongs to a different specification')
    _require(inputs.read(paths['config']) == inputs.read(config), 'review belongs to different configuration')
    sealed = inputs.json(plan)
    _require(sealed['source_specification_sha256'] == _sha(inputs.read(spec)), 'specification digest mismatch')
    _require(sealed['plan_sha256'] == digest({k: v for k, v in sealed.items() if k != 'plan_sha256'}),
             'sealed plan digest mismatch')
    binding = dict(plan_sha256=_sha(inputs.read(plan)), specification_sha256=_sha(inputs.read(spec)),
                   review_sha256=_sha(inputs.read(review)), planning_configuration_sha256=_sha(inputs.read(config)),
                   sealed_plan_sha256=sealed['plan_sha256'])
    return binding, result, rows, artifacts


def approval_text(request):
    from .authorization import render_plan_authorization
    return render_plan_authorization(request)


def record_review(root, *, review, ticket, previous=()):
    """Controller review admission; the standalone checker remains diagnostic."""
    from .jira_plan_state import accepted_configuration, controller_state, subject_key, retain_rounds, continuation_prior
    try:
        cfg, _, _ = accepted_configuration(root)
        with Tree(root, authenticate_root=False) as tree:
            inputs = Inputs(tree)
            paths = inputs.json(review)['inputs']
            with controller_state(root, cfg) as db:
                subject = subject_key(_sha(inputs.read(paths['spec'])), ticket, db=db)
                binding, result, rows, artifacts = _review_binding(root, inputs,
                    plan=paths['plan'], spec=paths['spec'], config=paths['config'], review=review,
                    previous=previous, trusted=cfg['merge_gate']['trusted_owner_ids'],
                    prior=continuation_prior(db, subject))
                generation = retain_rounds(db, subject, rows, artifacts)
                inputs.recheck()
                _require(accepted_configuration(root)[0] == cfg, 'accepted configuration changed')
            if generation and result['gate'] == 'FAIL':
                result['next_action'] = 'OWNER_DECISION_REQUIRED'
        return result, 0 if result['gate'] == 'PASS' else 1
    except (OSError, ValidationError, ValueError, TypeError, KeyError) as exc:
        raise CommandError(str(exc)) from exc


def approve_request(root, *, plan, spec, review, config, actor, ticket, number,
                    target_kind='pr', now=None, expires=None, previous=(), action='APPROVE_PLAN'):
    """Retain review history before issuing the exact expiring GitHub comment."""
    from .canonical import now_text, fingerprint
    from .jira_plan import canonical_bytes
    from .jira_plan_state import accepted_configuration, controller_state, subject_key, retain_rounds, continuation_prior
    try:
        cfg, _, policy = accepted_configuration(root)
        trusted = cfg['merge_gate']['trusted_owner_ids']
        _require(type(actor) is int and actor > 0 and actor in trusted, 'actor is not a configured trusted owner')
        _require(type(number) is int and number > 0 and target_kind in ('issue', 'pr'), 'GitHub issue or PR required')
        _require(action in ('APPROVE_PLAN', 'OPEN_REVIEW'), 'invalid owner decision action')
        now = now or now_text()
        issued = _time(now)
        end = (issued + timedelta(seconds=cfg['merge_gate']['authorization_ttl_seconds'])).strftime('%Y-%m-%dT%H:%M:%SZ')
        _require(expires is None or expires == end, 'expiry must equal configured authorization TTL')
        with Tree(root, authenticate_root=False) as tree:
            inputs = Inputs(tree)
            with controller_state(root, cfg) as db:
                subject = subject_key(_sha(inputs.read(spec)), ticket, db=db)
                binding, result, rows, artifacts = _review_binding(root, inputs, plan=plan, spec=spec,
                    review=review, config=config, previous=previous, trusted=trusted,
                    prior=continuation_prior(db, subject))
                generation = retain_rounds(db, subject, rows, artifacts)
                if generation and result['gate'] == 'FAIL':
                    result['next_action'] = 'OWNER_DECISION_REQUIRED'
                inputs.recheck()
                _require(accepted_configuration(root)[0] == cfg, 'accepted configuration changed')
                allowed = (result['gate'] == 'PASS' if action == 'APPROVE_PLAN' else
                           result['gate'] == 'FAIL' and (rows[-1][0] == 3 or generation > 0))
                if allowed:
                    request = dict(format='awf-jira-plan-approval-request-2', execution_authority=False,
                        inputs=dict(plan=plan, spec=spec, review=review, config=config),
                        action=action, request_id=uuid.uuid4().hex, actor=actor, ticket=ticket,
                        repository_id=cfg['github']['repository_id'], number=number, target_kind=target_kind,
                        issued_at=now, expires_at=end, previous=list(previous), generation=generation,
                        round=3 + generation if generation else rows[-1][0],
                        cap_reached=bool(generation or rows[-1][0] == 3),
                        configuration_sha256=fingerprint('jira-plan-configuration', cfg), policy_sha256=policy, **binding)
                    request['approval_text'] = approval_text(request)
                    db.execute('INSERT INTO requests VALUES (?,?,0)', (request['request_id'], canonical_bytes(request)))
            _require(allowed, 'review gate PASS required; ' + result['next_action'] if action == 'APPROVE_PLAN'
                     else 'OPEN_REVIEW requires failed round 3')
            return request
    except (OSError, ValidationError, ValueError, TypeError, KeyError) as exc:
        raise CommandError(str(exc)) from exc


def verify_approval(root, *, request, approval, plan, spec, review, config, now=None,
                    provider_verifier=None):
    """Reuse verify_record; the host adapter must observe the immutable comment.

    No CLI-selected replay store or owner configuration is accepted. The
    adapter receives the source and request, as in ready authorization. Its
    VERIFIED observation must bind the source, accepted config and trusted time.
    """
    from copy import deepcopy
    from .authorization import verify_record
    from .canonical import now_text, fingerprint, timestamp
    from .jira_plan import canonical_bytes
    from .jira_plan_state import accepted_configuration, controller_state, subject_key, retain_rounds, continuation_prior
    try:
        cfg, contracts, _ = accepted_configuration(root)
        supplied_now = now
        now = now or now_text()  # Same explicit offline --now override as verify-authorization.
        with Tree(root, authenticate_root=False) as tree:
            inputs = Inputs(tree)
            req, rec = inputs.json(request), inputs.json(approval)
            def admit(db, current):
                saved = db.execute('SELECT raw,consumed FROM requests WHERE id=?', (req['request_id'],)).fetchone()
                _require(saved is not None and saved[0] == canonical_bytes(req), 'request not issued by protected controller')
                _require(not saved[1], 'approval request replay refused')
                subject = subject_key(req['specification_sha256'], req['ticket'], db=db)
                binding, gate, rows, artifacts = _review_binding(root, inputs, plan=plan, spec=spec, review=review,
                    config=config, previous=req['previous'], trusted=cfg['merge_gate']['trusted_owner_ids'],
                    prior=continuation_prior(db, subject))
                _require(all(req[k] == v for k, v in binding.items()), 'approval artifact digest mismatch')
                _require(req['action'] != 'APPROVE_PLAN' or gate['gate'] == 'PASS', 'review gate PASS required')
                generation = retain_rounds(db, subject, rows, artifacts)
                _require(generation == req['generation'], 'request belongs to an earlier review generation')
                result = verify_record(rec, req, None, cfg, contracts, current, accepted_policy_root=root)
                _require(result['decision'] == 'AUTHORIZE', 'owner authorization required')
                return subject, generation

            with controller_state(root, cfg) as db:
                admit(db, now)
            # Provider I/O never holds the controller's SQLite write lock.
            _require(callable(provider_verifier), 'authenticated provider adapter unavailable')
            try:
                observation = provider_verifier(deepcopy(rec['source']), deepcopy(req))
            except Exception as exc:
                raise CommandError('authenticated provider observation failed') from exc
            now = supplied_now or now_text()
            _require(_time(req['issued_at']) <= _time(now) < _time(req['expires_at']),
                     'approval request expired during provider observation')
            source = rec['source']
            expected = dict(status='VERIFIED', source_id=('github-issue-comment:' if req['target_kind'] == 'issue'
                else 'github-pr-comment:') + str(source['comment_id']),
                configuration_status='ACCEPTED', configuration_sha256=req['configuration_sha256'])
            expected.update({key: source[key] for key in ('actor_id', 'actor_login', 'repository_id', 'pr_number',
                'created_at', 'updated_at', 'raw_body_sha256')})
            _require(isinstance(observation, dict) and set(observation) == set(expected) | {'observed_at'}
                     and all(type(observation[k]) is type(v) and observation[k] == v for k, v in expected.items()),
                     'provider observation differs from owner source or accepted configuration')
            _require(timestamp(source['created_at']) <= timestamp(observation['observed_at']) <= timestamp(now),
                     'provider observation time outside trusted interval')
            _require((timestamp(now) - timestamp(observation['observed_at'])).total_seconds() <=
                     cfg['merge_gate']['authorization_ttl_seconds'], 'stale provider observation')
            # Recheck the complete admission after observation, then consume
            # atomically. Concurrent verification or review movement refuses.
            with controller_state(root, cfg) as db:
                subject, generation = admit(db, supplied_now or now_text())
                inputs.recheck()
                _require(accepted_configuration(root)[0] == cfg, 'accepted configuration changed')
                current = supplied_now or now_text()
                _require(_time(req['issued_at']) <= _time(current) < _time(req['expires_at']),
                         'approval request expired before consumption')
                db.execute('INSERT INTO authorizations VALUES (?,?,?)',
                           (req['request_id'], inputs.read(approval), canonical_bytes(observation)))
                db.execute('UPDATE requests SET consumed=1 WHERE id=?', (req['request_id'],))
                if req['action'] == 'OPEN_REVIEW':
                    db.execute('INSERT INTO continuations VALUES (?,?,?)',
                               (subject, generation + 1, canonical_bytes(dict(record=rec, observation=observation))))
        return dict(status='BINDING_VALID', execution_authority=False, owner_authenticity='VERIFIED',
                    request_id=req['request_id'], plan_sha256=req['plan_sha256'])
    except (OSError, ValidationError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise CommandError(str(exc)) from exc


_VERIFIED_APPROVALS = WeakKeyDictionary()


class VerifiedPlanApproval:
    """Process-local capability issued only from a retained verify-approval result.

    Raw comments, CLI summaries and caller-defined objects are never capabilities.
    Every use rechecks original bytes, protected authorization and accepted policy.
    """
    def __init__(self):
        raise CommandError('Load a retained verify-approval authorization')

    def _binding(self):
        _require(self in _VERIFIED_APPROVALS, 'Verified approval required')
        return _VERIFIED_APPROVALS[self]

    @property
    def plan_sha256(self):
        return self._binding()['request']['sealed_plan_sha256']

    @property
    def specification_sha256(self):
        return self._binding()['request']['specification_sha256']

    @property
    def review_sha256(self):
        return self._binding()['request']['review_sha256']

    @property
    def expires_at(self):
        return self._binding()['request']['expires_at']

    @property
    def verified(self):
        self._binding()
        return True

    def recheck(self, plan, config, now):
        try:
            self._binding()['recheck'](plan, config, now)
        except CommandError as exc:
            raise ValidationError(str(exc)) from exc


def load_verified_approval(root, *, plan, approval, now):
    """Reload the exact comment already authenticated by verify-approval.

    Replay of an apply uses retained authorization; it never consumes or
    reissues the owner request. OPEN_REVIEW can never authorize Jira writes.
    """
    from .authorization import verify_record
    from .jira_plan_state import accepted_configuration, controller_state, subject_key, continuation_prior, retain_rounds
    try:
        cfg, contracts, _ = accepted_configuration(root)
        with Tree(root, authenticate_root=False) as tree:
            inputs = Inputs(tree)
            raw = inputs.read(approval)
            with controller_state(root, cfg) as db:
                matches = db.execute('SELECT r.raw,a.observation FROM requests r JOIN authorizations a '
                    'ON r.id=a.request_id WHERE r.consumed=1 AND a.record=?', (raw,)).fetchall()
                _require(len(matches) == 1, 'Approval has no unique retained verify-approval result')
                request_raw, observation_raw = matches[0]
                req = bounded_json(request_raw)
                _require(req['action'] == 'APPROVE_PLAN', 'PASS plan approval required')
                paths = req['inputs']
                subject = subject_key(req['specification_sha256'], req['ticket'], db=db)
                binding, gate, rows, artifacts = _review_binding(root, inputs, plan=plan,
                    spec=paths['spec'], config=paths['config'], review=paths['review'],
                    previous=req['previous'], trusted=cfg['merge_gate']['trusted_owner_ids'],
                    prior=continuation_prior(db, subject))
                _require(gate['gate'] == 'PASS' and all(req[k] == v for k, v in binding.items()),
                         'Approval differs from bound plan, specification or PASS review')
                _require(retain_rounds(db, subject, rows, artifacts) == req['generation'],
                         'Approval belongs to an earlier review generation')
                verify_record(inputs.json(approval), req, None, cfg, contracts, now,
                              accepted_policy_root=root)
            planned_config = inputs.json(paths['config'])
            if planned_config['jira']['enabled']:
                _require(cfg['jira']['enabled'] is True and all(
                    planned_config['jira'][key] == cfg['jira'][key] for key in
                    ('cloud_id', 'site', 'provider_project_id', 'project_key', 'controller_actor_id', 'scope')),
                    'Planning Jira identity or scope differs from accepted configuration')
            snapshot = dict(inputs.raw)
            expected_plan = inputs.json(plan)
            inputs.recheck()

        def recheck(candidate, config, current):
            _require(candidate == expected_plan and config == planned_config,
                     'Approval plan or planning configuration differs')
            stamp = current.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            _require(_time(req['issued_at']) <= current < _time(req['expires_at']), 'Approval expired or not yet issued')
            _require(accepted_configuration(root)[0] == cfg, 'Accepted configuration changed')
            with Tree(root, authenticate_root=False) as tree:
                _require(all(tree.read(name, MAX_FILE) == value for name, value in snapshot.items()),
                         'Approved input bytes changed')
            with controller_state(root, cfg) as db:
                saved = db.execute('SELECT r.raw,r.consumed,a.record,a.observation FROM requests r '
                    'JOIN authorizations a ON r.id=a.request_id WHERE r.id=?', (req['request_id'],)).fetchone()
                _require(saved == (request_raw, 1, raw, observation_raw), 'Retained authorization changed')
                generation = db.execute('SELECT COUNT(*) FROM continuations WHERE subject=?', (subject,)).fetchone()[0]
                _require(generation == req['generation'], 'Authorization review generation changed')
                retained = db.execute('SELECT round,record,plan,result FROM rounds WHERE subject=? AND generation=? '
                    'ORDER BY round', (subject, generation)).fetchall()
                _require(retained == rows, 'Authorization review head changed')
            verify_record(bounded_json(raw), req, None, cfg, contracts, stamp, accepted_policy_root=root)

        value = object.__new__(VerifiedPlanApproval)
        _VERIFIED_APPROVALS[value] = dict(request=req, recheck=recheck)
        value.recheck(expected_plan, planned_config, _time(now))
        return value, planned_config
    except (OSError, ValidationError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise CommandError(str(exc)) from exc


def _apply_ports(args, planning):
    # Reuse the controller's reviewed adapter loader and its existing injection port.
    import importlib.util
    from .canonical import load
    _require(args.adapter_config is not None, 'Reviewed controller adapter configuration required')
    host = load(args.adapter_config)
    _require(all(host['jira'].get(key) == planning['jira'].get(key) for key in
        ('enabled', 'cloud_id', 'site', 'provider_project_id', 'project_key', 'controller_actor_id', 'plan_writes')),
        'Adapter Jira identity or field mapping differs from approved planning configuration')
    script = Path(__file__).absolute().parents[2] / 'scripts/continuous_controller.py'
    spec = importlib.util.spec_from_file_location('awf_jira_plan_controller', script)
    controller = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(controller)
    return controller._load_reviewed_adapters(args.adapter_module, args.adapter_sha256, args.adapter_config)


def apply(root, *, plan, approval, ports=None, clock=None):
    """Only this command dispatches Jira writes; time is a trusted host service."""
    from .canonical import now_text
    from .jira_plan_apply import apply_plan
    clock = clock or now_text
    verified, config = load_verified_approval(root, plan=plan, approval=approval, now=clock())
    with Tree(root, authenticate_root=False) as tree:
        value = bounded_json(tree.read(plan, MAX_FILE))
    return apply_plan(value, verified, ports or {}, config, lambda: _time(clock()))


def run_command(args, *, ports=None, clock=None):
    from .output import emit_json
    from .jira_plan import canonical_bytes
    if args.jira_plan_command == 'apply':
        # Disabled Jira never loads a transport, including its factory side effects.
        from .canonical import now_text
        current = clock or now_text
        _, config = load_verified_approval(args.root, plan=args.plan, approval=args.approval, now=current())
        if config['jira']['enabled'] and ports is None:
            ports = _apply_ports(args, config)
        result = apply(args.root, plan=args.plan, approval=args.approval, ports=ports, clock=current)
        emit_json(result)
        return 0 if result['status'] in ('APPLIED', 'LOCAL_PROVISIONAL') else 1
    if args.jira_plan_command == 'check':
        if args.review:
            result, code = record_review(args.root, review=args.review, ticket=args.ticket, previous=args.previous)
            emit_json(result)
            return code
        # Import the installed checker through its explicit installed scripts path.
        import importlib.util
        script = Path(__file__).absolute().parents[2] / 'scripts/check_jira_plan.py'
        spec = importlib.util.spec_from_file_location('awf_jira_plan_checker', script)
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        argv = ['--root', str(args.root)]
        for name in ('spec', 'proposal', 'config', 'plan', 'existing', 'review'):
            if getattr(args, name):
                argv += ['--' + name, getattr(args, name)]
        for previous in args.previous:
            argv += ['--previous', previous]
        return checker.main(argv)
    if args.jira_plan_command == 'propose':
        result = propose(args.root, spec=args.spec, proposal=args.proposal, config=args.config,
                         output=args.output, preview=args.preview)
    else:
        now = args.now
        common = dict(plan=args.plan, spec=args.spec, review=args.review, config=args.config, now=now)
        if args.jira_plan_command in ('approve-request', 'review-decision-request'):
            safe_path(args.output)
            result = approve_request(args.root, actor=args.actor, ticket=args.ticket, number=args.number,
                                     target_kind=args.target_kind, action=('OPEN_REVIEW' if
                                         args.jira_plan_command == 'review-decision-request' else 'APPROVE_PLAN'),
                                     previous=args.previous, **common)
            with Tree(args.root, authenticate_root=False) as tree:
                tree.write_exclusive(args.output, canonical_bytes(result))
        else:
            result = verify_approval(args.root, request=args.request, approval=args.approval,
                                     **common)
    emit_json(result)
    return 0
