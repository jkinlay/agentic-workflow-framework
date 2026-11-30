"""Jira proposals and controller-retained owner approval; no Jira effects."""
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
import os
import uuid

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
             'Plan digest: `' + plan['plan_sha256'] + '`', '', '## Epics', '',
             '| ID | Summary | Component | Size | Start | Due |', '| --- | --- | --- | --- | --- | --- |']
    for row in plan['epics']:
        lines.append('| ' + ' | '.join(text(row[k]) for k in
            ('id', 'summary', 'component', 'relative_size', 'start_date', 'due_date')) + ' |')
    lines += ['', '## Tickets', '', '| ID | Epic | Summary | Start | Due | Priority | Tier | Days | Dependencies |',
              '| --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for row in sorted(plan['tickets'], key=lambda r: r['id']):
        values = [row[k] for k in ('id', 'epic', 'summary', 'start_date', 'due_date', 'priority', 'risk_tier')]
        values += [row['estimate']['working_days'], ', '.join(row['dependencies'])]
        lines.append('| ' + ' | '.join(map(text, values)) + ' |')
    sprint = plan['next_sprint']
    lines += ['', '## Critical path', '', ' -> '.join(map(text, plan['critical_path'])), '',
              '## Sprint', '', text(sprint['goal']), '',
              text(sprint['start_date']) + ' to ' + text(sprint['end_date']), '',
              'Capacity (working days): ' + text(sprint['capacity_working_days']), '',
              'Required tickets: ' + ', '.join(map(text, sprint['ticket_ids'])), '', '## Milestones', '']
    for row in plan['milestones']:
        lines += ['### ' + text(row['id']), '', 'Sprint ' + text(row['sprint_index']) +
                  '; Release: ' + text(row['release_date']) + '; Component: ' + text(row['component']), '',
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
            subject = subject_key(_sha(inputs.read(paths['spec'])), ticket)
            with controller_state(root, cfg) as db:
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
            subject = subject_key(_sha(inputs.read(spec)), ticket)
            with controller_state(root, cfg) as db:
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
                        action=action, request_id=uuid.uuid4().hex, actor=actor, ticket=ticket,
                        repository_id=cfg['github']['repository_id'], number=number, target_kind=target_kind,
                        issued_at=now, expires_at=end, previous=list(previous), generation=generation,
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
            with controller_state(root, cfg) as db:
                saved = db.execute('SELECT raw,consumed FROM requests WHERE id=?', (req['request_id'],)).fetchone()
                _require(saved is not None and saved[0] == canonical_bytes(req), 'request not issued by protected controller')
                _require(not saved[1], 'approval request replay refused')
                subject = subject_key(req['specification_sha256'], req['ticket'])
                binding, _, rows, artifacts = _review_binding(root, inputs, plan=plan, spec=spec, review=review,
                    config=config, previous=req['previous'], trusted=cfg['merge_gate']['trusted_owner_ids'],
                    prior=continuation_prior(db, subject))
                _require(all(req[k] == v for k, v in binding.items()), 'approval artifact digest mismatch')
                generation = retain_rounds(db, subject, rows, artifacts)
                _require(generation == req['generation'], 'request belongs to an earlier review generation')
                result = verify_record(rec, req, None, cfg, contracts, now, accepted_policy_root=root)
                _require(result['decision'] == 'AUTHORIZE', 'owner authorization required')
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
                inputs.recheck()
                _require(accepted_configuration(root)[0] == cfg, 'accepted configuration changed')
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


def run_command(args):
    from .output import emit_json
    from .jira_plan import canonical_bytes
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
