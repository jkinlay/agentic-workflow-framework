"""Offline Jira review binding and history validation; no authority granted.

Recorded owner decisions are bound to bytes, never authenticated here.
"""
from hashlib import sha256
import os
from .jira_plan import (PlanError, validate_schema, check_plan, canonical_bytes)
from .specification_checks import bounded_json, safe_path, MAX_FILE, MAX_TOTAL
from .safeio import Tree


class ReviewError(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise ReviewError(message)


def _sha(raw):
    return sha256(raw).hexdigest()


def _score(record, *, strict=False):
    marks = {r['criterion_id']: r['mark'] for r in record['marks']}
    _require(set(marks) == {f'J-{i:02}' for i in range(1, 13)},
             'exactly one mark per criterion required')
    _require(all(type(r['mark']) is int for r in record['marks']), 'integer marks required')
    findings = record['findings']
    failed_findings = any(
        (f['severity'] == 'BLOCKER' and f['status'] != 'FIXED') or
        (f['severity'] == 'MAJOR' and f['status'] not in ('FIXED', 'OWNER_ACCEPTED')) or
        (f['criterion_id'] == 'BOUNDARY' and f['severity'] in ('BLOCKER', 'MAJOR')
         and f['status'] != 'FIXED') for f in findings)
    exempt = set()
    consistent = True
    for key, mark in marks.items():
        related = [f for f in findings if f['criterion_id'] == key]
        outstanding = [f for f in related if f['status'] != 'FIXED']
        if (any(f['severity'] == 'MAJOR' and f['status'] == 'OWNER_ACCEPTED'
                for f in outstanding) and
                all(f['status'] == 'OWNER_ACCEPTED' and f['severity'] in ('MAJOR', 'MINOR', 'NOTE')
                    for f in outstanding)):
            exempt.add(key)
        if ((mark == 10 and related) or
                (mark >= 8 and any(f['severity'] in ('MAJOR', 'BLOCKER') for f in outstanding))):
            consistent = False
    if strict:
        _require(consistent, 'marks contradict findings')
    eights = [key for key, mark in marks.items() if mark == 8 and key not in exempt]
    marks_pass = all(m < 8 if key in exempt else m >= 8 for key, m in marks.items()) and len(eights) <= 1
    passed = consistent and marks_pass and not failed_findings
    return {'format': 'awf-jira-plan-review-result-1', 'execution_authority': False,
        'gate': 'PASS' if passed else 'FAIL', 'round': record['round'],
        'next_action': 'OWNER_REVIEW' if passed else (
            'OWNER_DECISION_REQUIRED' if record['round'] == 3 else 'AMEND_AND_REVIEW')}


def evaluate_review(record, *, plan_raw=None, mechanical_raw=None, checker_inputs=None,
                    previous=(), owner_decisions=None, _controller_prior=None):
    """Recompute each supplied round, its raw artifact digests and full chain.

    previous is the complete chronological sequence of bundles containing
    record_raw, plan_raw, mechanical_raw and checker_inputs. Exact raw record
    bytes bind links. No round may be omitted, restarted or automatically added
    past three. Callers must supply the complete lineage, not a selected suffix.
    """
    _require(isinstance(plan_raw, bytes) and isinstance(mechanical_raw, bytes)
             and checker_inputs is not None, 'bound plan and checker inputs required')
    _require(len(previous) <= 2, 'at most three review rounds')
    old, old_raw = None, None
    decisions = owner_decisions or {}
    rounds = [*previous, dict(record_raw=canonical_bytes(record), plan_raw=plan_raw,
                             mechanical_raw=mechanical_raw, checker_inputs=checker_inputs)]
    try:
        # Only controller admission supplies this protected terminal snapshot,
        # after consuming authenticated owner permission for one further round.
        # Its raw digest continues the chain and its findings still govern.
        if _controller_prior is not None:
            old_raw, prior_plan_raw = _controller_prior
            old, old_plan = bounded_json(old_raw), bounded_json(prior_plan_raw)
            validate_schema(old, 'jira-plan-review', 'J-12')
            _score(old, strict=True)
        for number, bundle in enumerate(rounds, 1):
            raw = bundle['record_raw']
            current = bounded_json(raw)
            validate_schema(current, 'jira-plan-review', 'J-12')
            _require(type(current['round']) is int and current['round'] == number,
                     'round history gap or reset')
            _require(current['previous_record_sha256'] == (_sha(old_raw) if old else None),
                     'previous record digest mismatch')
            plan = bounded_json(bundle['plan_raw'])
            supplied = bounded_json(bundle['mechanical_raw'])
            _require(current['plan_sha256'] == _sha(bundle['plan_raw']), 'plan digest mismatch')
            _require(current['mechanical_sha256'] == _sha(bundle['mechanical_raw']),
                     'checker report digest mismatch')
            proposal, spec, config, existing = bundle['checker_inputs']
            actual = check_plan(proposal, spec, config, plan, existing)
            _require(actual == supplied, 'checker replay mismatch')
            if old:
                _require(plan['source_specification_sha256'] == old_plan['source_specification_sha256'],
                         'review lineage specification mismatch')
            findings = {f['id']: f for f in current['findings']}
            _require(len(findings) == len(current['findings']), 'duplicate finding identifiers')
            prior = {f['id']: f for f in old['findings']} if old else {}
            _require(set(prior) <= set(findings), 'previous findings must remain represented')
            for key, finding in findings.items():
                earlier = prior.get(key)
                if earlier:
                    _require(all(finding[field] == earlier[field] for field in
                        ('criterion_id', 'severity', 'seed_id', 'description', 'evidence')),
                        'finding identity changed')
                status, resolution = finding['status'], finding['resolution']
                if status == 'OPEN':
                    _require(resolution is None, 'open finding cannot carry resolution')
                else:
                    _require(resolution is not None, 'closed finding requires attributed reason and evidence')
                    retained_fix = (earlier is not None and earlier['status'] == 'FIXED'
                                    and status == 'FIXED' and resolution == earlier['resolution'])
                    _require(retained_fix or resolution['plan_sha256'] == current['plan_sha256'],
                             'closure plan digest mismatch')
                    if status == 'FIXED':
                        _require(resolution['kind'] == 'PLAN_CHANGE' and earlier is not None,
                                 'fix requires previous finding and plan change')
                        if earlier['status'] == 'FIXED':
                            _require(resolution == earlier['resolution'], 'fixed finding closure changed')
                        else:
                            _require(current['plan_sha256'] != old['plan_sha256'] and plan != old_plan,
                                     'fix requires a new plan digest')
                        _require(resolution['owner_decision'] is None, 'plan change is not owner acceptance')
                    else:
                        _require(resolution['kind'] == 'OWNER_DECISION', 'owner decision required')
                        reference = resolution['owner_decision']
                        _require(reference is not None, 'bound owner decision reference required')
                        safe_path(reference['path'])
                        decision_raw = decisions.get(reference['path'])
                        _require(isinstance(decision_raw, bytes) and _sha(decision_raw) == reference['sha256'],
                                 'owner decision digest mismatch')
                        _require(bounded_json(decision_raw) == {'kind': 'OWNER_DECISION',
                            'plan_sha256': current['plan_sha256'], 'finding_id': key,
                            'actor': resolution['actor'], 'reason': resolution['reason']},
                            'owner decision content mismatch')
            failed = {key for key, row in actual['checks'].items() if row['status'] != 'PASS'}
            seeds = [f for f in findings.values() if f['seed_id'] is not None]
            _require(len({f['seed_id'] for f in seeds}) == len(seeds), 'duplicate checker findings')
            historic = {f['seed_id'] for f in prior.values() if f['seed_id'] is not None}
            _require(failed <= {f['seed_id'] for f in seeds} <= failed | historic,
                     'failed or unverified checker results require findings')
            for finding in seeds:
                _require(finding['criterion_id'] == finding['seed_id'] and
                         finding['severity'] in ('MAJOR', 'BLOCKER'), 'checker findings default Major')
                if finding['seed_id'] in failed:
                    _require(finding['status'] != 'FIXED', 'failed checker finding cannot be fixed')
            result = _score(current)
            old, old_raw, old_plan = current, raw, plan
        return result
    except (PlanError, KeyError, TypeError, ValueError, OSError) as exc:
        if isinstance(exc, ReviewError):
            raise
        raise ReviewError('invalid bound review inputs: ' + str(exc)) from exc


def validate_review(root, review, previous=(), *, _controller_prior=None):
    """Read explicitly inventoried round artifacts, replay, then recheck bytes.

    Each record's inputs names proposal/spec/config/plan/existing/mechanical
    relative files for that round. previous names all earlier record files.
    Return report and exit 0 (PASS), 1 (FAIL), or 2 (invalid/unavailable).
    """
    snapshots, total = {}, 0
    try:
        with Tree(root, authenticate_root=False) as tree:
            def read(name):
                nonlocal total
                safe_path(name)
                if name not in snapshots:
                    for index in range(len(name.split('/'))):
                        parent, handle, leaf = tree.parent('/'.join(name.split('/')[:index + 1]))
                        _require(leaf in os.listdir(parent if os.name == 'nt' else handle),
                                 'noncanonical review input spelling')
                    raw = tree.read(name, MAX_FILE)
                    total += len(raw)
                    _require(total <= MAX_TOTAL, 'review input bound')
                    snapshots[name] = raw
                return snapshots[name]

            def load(name):
                raw = read(name)
                record = bounded_json(raw)
                validate_schema(record, 'jira-plan-review', 'J-12')
                _score(record, strict=True)
                paths = record['inputs']
                _require(len({p.casefold() for p in [name, *paths.values()]}) == 7,
                         'aliased review inputs')
                for finding in record['findings']:
                    resolution = finding['resolution']
                    if resolution and resolution['owner_decision']:
                        read(resolution['owner_decision']['path'])
                return dict(record_raw=raw, plan_raw=read(paths['plan']),
                    mechanical_raw=read(paths['mechanical']), checker_inputs=(
                        bounded_json(read(paths['proposal'])), read(paths['spec']),
                        bounded_json(read(paths['config'])), bounded_json(read(paths['existing']))))

            history = [load(name) for name in previous]
            current = load(review)
            result = evaluate_review(bounded_json(current['record_raw']),
                plan_raw=current['plan_raw'], mechanical_raw=current['mechanical_raw'],
                checker_inputs=current['checker_inputs'], previous=history, owner_decisions=snapshots,
                _controller_prior=_controller_prior)
            _require(all(tree.read(name, MAX_FILE) == raw for name, raw in snapshots.items()),
                     'review inputs changed')
        return result, 0 if result['gate'] == 'PASS' else 1
    except (ReviewError, PlanError, ValueError, OSError, KeyError, TypeError):
        return {'format': 'awf-jira-plan-review-result-1', 'execution_authority': False,
                'status': 'INVALID', 'gate': None, 'errors': ['invalid or unavailable bound review inputs']}, 2
