"""Offline plan files and single-use approval bindings; never calls an adapter.

Accepted specification and reviewed configuration selection are caller duties.
Actor consistency is not source authentication. A trusted controller must still
authenticate the human source and consume its own apply permit in a later slice.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import os
import uuid

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry

from . import ValidationError
from .jira_plan import build_plan, canonical_bytes, digest, PlanError
from .jira_plan_review import validate_review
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


def _review_binding(root, inputs, *, plan, spec, review, config, previous, actor):
    _require(isinstance(previous, (list, tuple)) and len(previous) <= 2 and
             all(isinstance(name, str) for name in previous), 'at most three review rounds')
    reviewed = inputs.json(review)
    cfg = inputs.json(config)
    trusted = cfg.get('merge_gate', {}).get('trusted_owner_ids', [])
    _require(type(actor) is int and actor > 0 and actor in trusted, 'actor is not a configured trusted owner')
    # Preload every artifact and owner decision before replay, then re-read at
    # publication. validate_review independently verifies the complete chain.
    for name in [*previous, review]:
        row = inputs.json(name)
        for path in row['inputs'].values():
            inputs.read(path)
        for finding in row['findings']:
            resolution = finding['resolution']
            if resolution and resolution['owner_decision']:
                decision = inputs.json(resolution['owner_decision']['path'])
                _require(decision['actor'] in [str(x) for x in trusted],
                         'owner decision actor is not a configured trusted owner')
    result, code = validate_review(root, review, previous)
    _require(code == 0 and result.get('gate') == 'PASS',
             'review gate PASS required; ' + str(result.get('next_action') or result.get('status')))
    paths = reviewed['inputs']
    _require(inputs.read(paths['plan']) == inputs.read(plan), 'review belongs to a different plan')
    _require(inputs.read(paths['spec']) == inputs.read(spec), 'review belongs to a different specification')
    _require(inputs.read(paths['config']) == inputs.read(config), 'review belongs to different configuration')
    sealed = inputs.json(plan)
    _require(sealed['source_specification_sha256'] == _sha(inputs.read(spec)), 'specification digest mismatch')
    _require(sealed['plan_sha256'] == digest({k: v for k, v in sealed.items() if k != 'plan_sha256'}),
             'sealed plan digest mismatch')
    return dict(plan_sha256=_sha(inputs.read(plan)), specification_sha256=_sha(inputs.read(spec)),
                review_sha256=_sha(inputs.read(review)), configuration_sha256=_sha(inputs.read(config)),
                sealed_plan_sha256=sealed['plan_sha256'])


def approval_text(request):
    fields = ('request_id', 'actor', 'plan_sha256', 'sealed_plan_sha256', 'specification_sha256',
              'review_sha256', 'configuration_sha256', 'issued_at', 'expires_at')
    return 'AWF-JIRA-PLAN APPROVE ' + ' '.join(k + '=' + str(request[k]) for k in fields)


def approve_request(root, *, plan, spec, review, config, actor, now, expires, previous=()):
    """Issue an expiring, unique signable request only after replayed PASS.

    A failed third round always stops for OWNER_DECISION_REQUIRED. An owner
    decision must resolve findings under chapter 55; it cannot replace PASS.
    """
    try:
        issued, end = _time(now), _time(expires)
        _require(issued < end <= issued + timedelta(hours=24), 'expiry must be within 24 hours of issue')
        with Tree(root, authenticate_root=False) as tree:
            inputs = Inputs(tree)
            binding = _review_binding(root, inputs, plan=plan, spec=spec, review=review,
                config=config, previous=previous, actor=actor)
            request = dict(format='awf-jira-plan-approval-request-1', execution_authority=False,
                request_id=uuid.uuid4().hex, actor=actor, issued_at=now, expires_at=expires,
                previous=list(previous), **binding)
            request['approval_text'] = approval_text(request)
            inputs.recheck()
            return request
    except (OSError, ValidationError, ValueError, TypeError, KeyError) as exc:
        raise CommandError(str(exc)) from exc


def verify_approval(root, *, request, approval, plan, spec, review, config, state_dir, now):
    """Validate bindings then exclusively record consumption in external state.

    Keep one controller-owned state directory for the complete request lifetime;
    a new/rolled-back store cannot establish replay protection. This is an
    offline binding check, not authenticated owner authority or an apply permit.
    """
    try:
        state = Path(state_dir).resolve(strict=True)
        _require(not state.is_relative_to(Path(root).resolve()), 'approval state must be outside the worktree')
        with Tree(root, authenticate_root=False) as tree:
            inputs = Inputs(tree)
            req, rec = inputs.json(request), inputs.json(approval)
            expected = {'format', 'execution_authority', 'request_id', 'actor', 'issued_at', 'expires_at',
                'previous', 'approval_text', 'plan_sha256', 'sealed_plan_sha256',
                'specification_sha256', 'review_sha256', 'configuration_sha256'}
            _require(set(req) == expected and req['format'] == 'awf-jira-plan-approval-request-1'
                     and req['execution_authority'] is False, 'invalid approval request')
            _require(uuid.UUID(hex=req['request_id']).hex == req['request_id'], 'invalid request identity')
            issued, end, current = _time(req['issued_at']), _time(req['expires_at']), _time(now)
            _require(issued <= current < end <= issued + timedelta(hours=24), 'request expired or not yet issued')
            _require(set(rec) == {'format', 'actor', 'request_sha256', 'approved_at', 'raw_body'}
                     and rec['format'] == 'awf-jira-plan-approval-1', 'invalid owner approval record')
            _require(type(rec['actor']) is int and rec['actor'] == req['actor'], 'wrong actor binding')
            _require(rec['request_sha256'] == _sha(inputs.read(request)), 'approval request digest mismatch')
            _require(issued <= _time(rec['approved_at']) <= current, 'approval time outside request interval')
            _require(rec['raw_body'] == req['approval_text'] == approval_text(req), 'edited approval body')
            binding = _review_binding(root, inputs, plan=plan, spec=spec, review=review,
                config=config, previous=req['previous'], actor=req['actor'])
            _require(all(req[k] == v for k, v in binding.items()), 'approval artifact digest mismatch')
            inputs.recheck()
            with Tree(state, authenticate_root=False) as store:
                try:
                    store.write_exclusive(req['request_id'] + '.json', canonical_bytes(dict(
                        request_sha256=_sha(inputs.read(request)), approval_sha256=_sha(inputs.read(approval)),
                        consumed_at=now)))
                except FileExistsError as exc:
                    raise CommandError('approval request replay refused') from exc
        return dict(status='BINDING_VALID', execution_authority=False, owner_authenticity='UNVERIFIED',
                    request_id=req['request_id'], plan_sha256=req['plan_sha256'])
    except (OSError, ValidationError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise CommandError(str(exc)) from exc


def register_commands(sub):
    parser = sub.add_parser('jira-plan', help='Offline accepted-specification planning and owner bindings; no Jira effects')
    commands = parser.add_subparsers(dest='jira_plan_command', required=True)
    p = commands.add_parser('propose', help='Validate proposal; create new sealed JSON plan and Markdown preview')
    p.add_argument('--spec', required=True, help='Accepted specification, relative to --root; acceptance is a caller prerequisite')
    p.add_argument('--proposal', required=True)
    p.add_argument('--config', default='.agentic/PROJECT_CONFIG.yaml', help='Reviewed planning configuration JSON, relative to --root')
    p.add_argument('--output', help='New plan path; default PROPOSAL.plan.json')
    p.add_argument('--preview', help='New Markdown path; default PROPOSAL.preview.md')
    p = commands.add_parser('check', help='Run offline mechanical checker or bound review validation; stdout only')
    for name in ('spec', 'proposal', 'config', 'plan', 'existing', 'review'):
        p.add_argument('--' + name)
    p.add_argument('--previous', action='append', default=[])
    for name in ('approve-request', 'verify-approval'):
        p = commands.add_parser(name, help=('Emit pre-issued owner request after replayed PASS' if name == 'approve-request'
                               else 'Check offline owner binding and consume once; does not authenticate source'))
        for field in ('plan', 'spec', 'review', 'config'):
            p.add_argument('--' + field, required=True, help='Explicit relative input path')
        p.add_argument('--now', help='UTC seconds; trusted host must supply trustworthy time for live use')
        if name == 'approve-request':
            p.add_argument('--actor', required=True, type=int, help='Configured trusted owner ID')
            p.add_argument('--expires', required=True, help='UTC seconds, at most 24 hours after issue')
            p.add_argument('--previous', action='append', default=[])
            p.add_argument('--output', required=True, help='New immutable request file, relative to --root')
        else:
            p.add_argument('--request', required=True)
            p.add_argument('--approval', required=True)
            p.add_argument('--state-dir', required=True, help='Existing controller-owned external replay store; reuse for all requests')


def run_command(args):
    from .output import emit_json
    if args.jira_plan_command == 'check':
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
        now = args.now or datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        common = dict(plan=args.plan, spec=args.spec, review=args.review, config=args.config, now=now)
        if args.jira_plan_command == 'approve-request':
            safe_path(args.output)
            result = approve_request(args.root, actor=args.actor, expires=args.expires,
                                     previous=args.previous, **common)
            with Tree(args.root, authenticate_root=False) as tree:
                tree.write_exclusive(args.output, canonical_bytes(result))
        else:
            result = verify_approval(args.root, request=args.request, approval=args.approval,
                                     state_dir=args.state_dir, **common)
    emit_json(result)
    return 0
