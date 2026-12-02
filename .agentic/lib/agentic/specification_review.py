"""Offline specification review consistency; no acceptance or execution authority.

Bindings and recorded decisions are checked, not authenticated. Human review of
evidence, actor authenticity and acceptance remains necessary in AWF 1.9.7.
"""
from __future__ import annotations

from pathlib import Path
import os
import re
import json

try:
    from jsonschema import Draft202012Validator
    from referencing import Registry
except ImportError:
    Draft202012Validator = None

from .safeio import Tree
from .specification_checks import (MAX_FILE, MAX_TOTAL, bounded_json,
                                   check_specification, fences, safe_path, sha)

CORE = tuple(f'C-{i:02}' for i in range(1, 13))
MODULES = dict(zip('ABCDE', (f'P-{i}' for i in range(1, 6))))


def known(value):
    """Provenance placeholders never establish a reviewer identity."""
    value = value.strip().casefold()
    return bool(value) and not (
        value in {'n/a', '?', 'not recorded', 'not provided'} or
        set(re.split(r'[\s_-]+', value)) & {'unknown', 'unobserved', 'unverified', 'none', 'null',
                                         'tbd', 'todo', 'unset', 'missing', 'pending'} or
        any(marker in value for marker in ('unfilled', 'placeholder', 'change_me', 'change-me', '<', '>')))


def location_digest(raw, location):
    """Bind a JSON pointer or one uniquely located Markdown passage, not the whole document."""
    text = raw.decode('utf-8')
    if location.startswith('/'):
        value = fences(text)[0]['specification'][2]
        try:
            for token in location[1:].split('/'):
                token = re.sub(r'~[01]', lambda match: '/' if match[0] == '~1' else '~', token)
                value = value[int(token)] if isinstance(value, list) else value[token]
            return sha(json.dumps(value, sort_keys=True, ensure_ascii=False).encode('utf-8'))
        except (KeyError, IndexError, ValueError, TypeError):
            return None
    if not location.startswith('#'):
        return None
    anchor = location[1:]
    lines = text.splitlines(keepends=True)
    starts = []
    for index, line in enumerate(lines):
        heading = re.match(r'^(#{1,6})\s+(.+?)\s*$', line)
        slug = re.sub(r' ', '-', re.sub(r'[^\w -]', '', heading[2]).strip().lower()) if heading else None
        if line.strip() == f'<a id="{anchor}"></a>' or slug == anchor:
            starts.append(index)
    if len(starts) != 1:
        return None
    start = starts[0]
    end = start + 1
    # Include the heading following an explicit anchor, then stop at the next section.
    while end < len(lines):
        if re.match(r'<a id="', lines[end]) or (
                lines[end].startswith('#') and end != start + 1):
            break
        end += 1
    return sha(''.join(lines[start:end]).encode('utf-8'))


def findings_gate(findings):
    """Compute the findings condition without trusting a supplied verdict."""
    return 'FAIL' if any(
        (row['severity'] == 'BLOCKER' and row['status'] != 'FIXED') or
        (row['severity'] == 'MAJOR' and row['status'] not in ('FIXED', 'OWNER_ACCEPTED'))
        for row in findings) else 'PASS'


def review_gate(record):
    """Exempt only accepted open Majors; validate their bound decisions separately."""
    findings, scores = record['findings'], record['scorecard']
    applicable = set(CORE) | {m for m, q in MODULES.items() if record['effective_profile'][q]['enabled']}
    if (findings_gate(findings) != 'PASS' or len(scores) != len(applicable) or
            {m['criterion'] for m in scores} != applicable or
            any(type(m['mark']) is not int for m in scores)):
        return 'FAIL'
    exempt = set()
    for criterion in applicable:
        opened = [f for f in findings if f['criterion'] == criterion and f['status'] != 'FIXED']
        if opened and all(f['severity'] == 'MAJOR' and f['status'] == 'OWNER_ACCEPTED' for f in opened):
            exempt.add(criterion)
    gated = [m for m in scores if m['criterion'] not in exempt]
    if any(m['mark'] < 8 for m in gated) or sum(m['mark'] == 8 for m in gated) > 1:
        return 'FAIL'
    if any(m['mark'] == 8 and any(
            f['criterion'] == m['criterion'] and f['severity'] == 'MAJOR' and
            f['status'] not in ('FIXED', 'OWNER_ACCEPTED') for f in findings) for m in scores):
        return 'FAIL'
    return 'PASS'


def previous_summary_consistent(record):
    """Reject ambiguous or invalid historical marks before displaying them."""
    applicable = set(CORE) | {m for m, q in MODULES.items() if record['effective_profile'][q]['enabled']}
    scores, coverage, findings = record['scorecard'], record['coverage'], record['findings']
    if (len({m['criterion'] for m in scores}) != len(scores) or
            {m['criterion'] for m in scores} != applicable or
            len({c['criterion'] for c in coverage}) != len(coverage) or
            {c['criterion'] for c in coverage} != set(CORE) | set(MODULES) or
            len({f['id'] for f in findings}) != len(findings) or
            any(f['criterion'] not in applicable for f in findings) or
            any(c['status'] != ('REVIEWED' if c['criterion'] in applicable else 'N/A') for c in coverage)):
        return False
    clean = all(c['status'] == 'PASS' for c in record['mechanical']['checks'])
    for mark in scores:
        related = [f for f in findings if f['criterion'] == mark['criterion']]
        serious = any(f['severity'] in ('BLOCKER', 'MAJOR') and f['status'] != 'FIXED' for f in related)
        if (type(mark['mark']) is not int or
                (mark['previous_mark'] is not None and type(mark['previous_mark']) is not int) or
                set(mark['findings']) != {f['id'] for f in related} or
                (mark['mark'] >= 8 and serious) or (mark['mark'] == 10 and (related or not clean)) or
                (record['round'] == 1 and (mark['previous_mark'] is not None or mark['previous_reason'] != 'FIRST_REVIEW'))):
            return False
    return True


def validate_review(root, spec, mechanical, review, previous=None):
    """Validate explicit relative files; return a report and exit 0/1/2.

    Re-execute the mechanical checker to bind the supplied complete output.
    Candidate instructions, supplied thresholds and asserted gates grant nothing.
    """
    report = {'format': 'awf-spec-review-validation-1', 'status': 'INVALID',
        'execution_authority': False, 'gate': None, 'round': None,
        'next_action': 'CORRECT_RECORD', 'errors': []}
    errors = report['errors']
    snapshots = {}
    total = 0

    def require(condition, code):
        if not condition and code not in errors:
            errors.append(code)

    try:
        if Draft202012Validator is None:
            raise ValueError('local schema tooling unavailable')
        runtime = Path(__file__).absolute().parents[2]
        with Tree(root, authenticate_root=False) as tree, Tree(runtime, authenticate_root=False) as installed:
            def read(name):
                nonlocal total
                safe_path(name)
                parts = name.split('/')
                for index in range(len(parts)):
                    parent, handle, leaf = tree.parent('/'.join(parts[:index + 1]))
                    if leaf not in os.listdir(parent if os.name == 'nt' else handle):
                        raise ValueError('noncanonical path spelling')
                data = tree.read(name, MAX_FILE)
                total += len(data)
                if total > MAX_TOTAL:
                    raise ValueError('input bound')
                snapshots[name] = data
                return data

            spec_raw, mechanical_raw, review_raw = read(spec), read(mechanical), read(review)
            if len({p.casefold() for p in [spec, mechanical, review, *([previous] if previous else [])]}) != (4 if previous else 3):
                raise ValueError('aliased inputs')
            doc = fences(spec_raw.decode('utf-8'))[0]['specification'][2]
            supplied, record = bounded_json(mechanical_raw), bounded_json(review_raw)
            schema_raw = installed.read('schemas/specification-review.schema.json', MAX_FILE)
            schema = bounded_json(schema_raw)
            validator = Draft202012Validator(schema, registry=Registry())
            validator.check_schema(schema)
            if not validator.is_valid(record):
                raise ValueError('record schema')
            report['round'] = record['round']
            report['gate'] = review_gate(record)
            rubric_raw = installed.read('docs/53-SPECIFICATION-REVIEW.md', MAX_FILE)
            policy_raw = installed.read('defaults/specification-review-policy.json', MAX_FILE)
            require(record['rubric_sha256'] == sha(rubric_raw), 'SR-RUBRIC-BINDING')
            require(record['policy_sha256'] == sha(policy_raw), 'SR-POLICY-BINDING')
            require(record['document'] == {'id': doc['id'], 'version': doc['version'],
                                           'sha256': sha(spec_raw)}, 'SR-DOCUMENT-BINDING')
            require(record['mechanical_sha256'] == sha(mechanical_raw) and
                    record['mechanical'] == supplied, 'SR-MECHANICAL-BINDING')
            actual, _ = check_specification(root, spec)
            require(supplied == actual, 'SR-MECHANICAL-REPLAY')
            require(record['declared_profile'] == doc['profile'], 'SR-DECLARED-PROFILE')
            old = None
            if previous is not None:
                previous_raw = read(previous)
                old = bounded_json(previous_raw)
                if not validator.is_valid(old):
                    raise ValueError('previous schema')
                require(record['previous_record_sha256'] == sha(previous_raw), 'SR-PREVIOUS-BINDING')
                require(old['gate'] == review_gate(old), 'SR-PREVIOUS-GATE')
                require(previous_summary_consistent(old), 'SR-PREVIOUS-SUMMARY')

            overrides = record['overrides']
            changed = {q for q in doc['profile'] if doc['profile'][q] != record['effective_profile'][q]}
            require(len({o['question'] for o in overrides}) == len(overrides) and
                    {o['question'] for o in overrides} == changed, 'SR-PROFILE-OVERRIDES')
            applicable = set(CORE) | {m for m, q in MODULES.items() if record['effective_profile'][q]['enabled']}
            coverage = record['coverage']
            require(len({c['criterion'] for c in coverage}) == len(coverage) and
                    {c['criterion'] for c in coverage} == set(CORE) | set(MODULES), 'SR-COVERAGE')
            require(all(c['status'] == ('REVIEWED' if c['criterion'] in applicable else 'N/A')
                        for c in coverage), 'SR-APPLICABILITY')
            findings = record['findings']
            previous_findings = {f['id']: f for f in old['findings']} if old else {}
            require(len({f['id'] for f in findings}) == len(findings), 'SR-FINDING-IDS')
            require(all(f['criterion'] in applicable for f in findings), 'SR-FINDING-APPLICABILITY')
            for finding in findings:
                prior = previous_findings.get(finding['id'])
                raised = finding['raised']
                if prior is None:
                    require(raised == {'document_sha256': sha(spec_raw),
                            'location_sha256': location_digest(spec_raw, finding['location'])},
                            'SR-RAISED-BINDING')
                else:
                    require(raised == prior['raised'], 'SR-RAISED-BINDING')
                resolution = finding['resolution']
                status = finding['status']
                if status in ('FIXED', 'OWNER_ACCEPTED'):
                    require(resolution is not None, 'SR-CLOSURE-EVIDENCE')
                    if resolution:
                        require(resolution['document_sha256'] == sha(spec_raw), 'SR-CLOSURE-BINDING')
                        require(resolution['kind'] == ('SPECIFICATION_CHANGE' if status == 'FIXED'
                                                       else 'OWNER_DECISION'), 'SR-CLOSURE-KIND')
                        if status == 'FIXED':
                            require(prior is not None and raised['document_sha256'] != sha(spec_raw) and
                                    raised['location_sha256'] is not None and
                                    raised['location_sha256'] != location_digest(spec_raw, finding['location']),
                                    'SR-SPECIFICATION-CHANGE')
                            snapshot = resolution.get('previous_specification_text')
                            require(snapshot is not None, 'SR-SPECIFICATION-SNAPSHOT')
                            if snapshot is not None and prior is not None:
                                prior_raw = snapshot.encode('utf-8')
                                if prior['status'] == 'FIXED':
                                    require(prior['resolution'] is not None and snapshot ==
                                            prior['resolution'].get('previous_specification_text'),
                                            'SR-SPECIFICATION-SNAPSHOT')
                                else:
                                    prior_doc = fences(snapshot)[0]['specification'][2]
                                    require(sha(prior_raw) == old['document']['sha256'] and
                                            prior_doc['id'] == old['document']['id'] and
                                            prior_doc['version'] == old['document']['version'],
                                            'SR-SPECIFICATION-SNAPSHOT')
                                    require(sha(prior_raw) != sha(spec_raw) and
                                            location_digest(prior_raw, prior['location']) is not None and
                                            location_digest(prior_raw, prior['location']) !=
                                            location_digest(spec_raw, finding['location']),
                                            'SR-SPECIFICATION-CHANGE')
                        else:
                            reference = resolution.get('owner_decision')
                            require(reference is not None, 'SR-OWNER-DECISION')
                            if reference:
                                decision_raw = read(reference['path'])
                                decision = bounded_json(decision_raw)
                                require(sha(decision_raw) == reference['sha256'] and
                                        decision == {'kind': 'OWNER_DECISION', 'document': record['document'],
                                            'finding_id': finding['id'], 'actor': resolution['actor'],
                                            'reason': resolution['reason']}, 'SR-OWNER-DECISION')
                    require(not (status == 'OWNER_ACCEPTED' and
                                 (finding['boundary_code'] or finding['severity'] == 'BLOCKER')),
                            'SR-BOUNDARY-WAIVER')
                else:
                    require(resolution is None, 'SR-OPEN-RESOLUTION')

            # Retain every current failed/unevaluable check as an evidenced finding.
            seeds = {seed['id']: seed for seed in actual['finding_seeds']}
            seeded = [f for f in findings if f['seed_id'] is not None]
            historic_seeds = {f['seed_id'] for f in old['findings'] if f['seed_id']} if old else set()
            require(set(seeds) <= {f['seed_id'] for f in seeded} <= set(seeds) | historic_seeds and
                    len({f['seed_id'] for f in seeded}) == len(seeded), 'SR-MECHANICAL-SEEDS')
            for finding in seeded:
                seed = seeds.get(finding['seed_id'])
                if seed:
                    require(finding['criterion'] == seed['criterion'] and
                            seed['evidence'] in finding['evidence'] and finding['status'] != 'FIXED',
                            'SR-SEED-EVIDENCE')
                    require(finding['severity'] == seed['severity'] or
                            bool(finding.get('severity_reason', '').strip()), 'SR-SEED-SEVERITY')

            rounds = record['rounds']
            require([r['round'] for r in rounds] == list(range(1, record['round'] + 1)), 'SR-ROUND-HISTORY')
            if any(profile[q]['enabled'] for profile in (doc['profile'], record['effective_profile'])
                   for q in ('P-1', 'P-2')):
                author_family = record['author']['family'].strip().casefold()
                def identified(reviewer):
                    fields = ('model', 'session', 'run')
                    return all(known(reviewer[field]) for field in fields)
                require(all(identified(r['reviewer']) and (r['reviewer']['kind'] == 'HUMAN' or
                            (known(r['reviewer']['family']) and known(author_family))) for r in rounds),
                        'SR-UNKNOWN-FAMILY')
                require(any(identified(r['reviewer']) and (r['reviewer']['kind'] == 'HUMAN' or
                            (known(author_family) and known(r['reviewer']['family']) and
                             r['reviewer']['family'].strip().casefold() != author_family)) for r in rounds),
                        'SR-INDEPENDENCE')

            if old is not None:
                require(record['round'] == old['round'] + 1 and rounds[:-1] == old['rounds'], 'SR-PREVIOUS-ROUNDS')
                require(old['document']['id'] == record['document']['id'] and
                        old['rubric_sha256'] == record['rubric_sha256'] and
                        old['policy_sha256'] == record['policy_sha256'] and
                        old['author'] == record['author'], 'SR-PREVIOUS-IDENTITY')
                current = {f['id']: f for f in findings}
                for prior in old['findings']:
                    retained = current.get(prior['id'])
                    require(retained is not None and all(retained[k] == prior[k] for k in
                        ('criterion', 'severity', 'location', 'evidence', 'consequence',
                         'closure_condition', 'boundary_code', 'seed_id')), 'SR-RETAINED-FINDINGS')
            else:
                require(record['round'] == 1 and record['previous_record_sha256'] is None,
                        'SR-PREVIOUS-REQUIRED')

            scores = record['scorecard']
            require(len({m['criterion'] for m in scores}) == len(scores) and
                    {m['criterion'] for m in scores} == applicable, 'SR-SCORE-COVERAGE')
            clean = all(c['status'] == 'PASS' for c in actual['checks'])
            previous_marks = {m['criterion']: m['mark'] for m in old['scorecard']} if old else {}
            for mark in scores:
                require(type(mark['mark']) is int and
                        (mark['previous_mark'] is None or type(mark['previous_mark']) is int), 'SR-INTEGER-MARKS')
                related = [f for f in findings if f['criterion'] == mark['criterion']]
                require(set(mark['findings']) == {f['id'] for f in related}, 'SR-SCORE-CITATIONS')
                serious = any(f['severity'] in ('BLOCKER', 'MAJOR') and f['status'] != 'FIXED' for f in related)
                require(mark['mark'] < 8 or not serious, 'SR-SCORE-OPEN-SERIOUS')
                require(mark['mark'] != 10 or (not related and clean), 'SR-SCORE-TEN')
                expected = previous_marks.get(mark['criterion'])
                reason = 'FIRST_REVIEW' if old is None else ('PREVIOUS_REVIEW' if expected is not None else 'PROFILE_CHANGED')
                require(mark['previous_mark'] == expected and mark['previous_reason'] == reason,
                        'SR-PREVIOUS-MARKS')
            require(record['gate'] == report['gate'], 'SR-FORGED-GATE')

            # Recheck raw snapshots, including installed contract bytes; concurrent changes refuse.
            for name, data in snapshots.items():
                require(tree.read(name, MAX_FILE) == data, 'SR-CHANGED-INPUT')
            for name, data in [('schemas/specification-review.schema.json', schema_raw),
                               ('docs/53-SPECIFICATION-REVIEW.md', rubric_raw),
                               ('defaults/specification-review-policy.json', policy_raw)]:
                require(installed.read(name, MAX_FILE) == data, 'SR-CHANGED-RUNTIME')
    except Exception:
        require(False, 'SR-INPUT')
    if errors:
        return report, 2
    if report['gate'] == 'FAIL':
        report.update(status='OWNER_DECISION_REQUIRED' if report['round'] == 3 else 'FAIL',
                      next_action='OWNER_DECISION' if report['round'] == 3 else 'AMEND_WITHIN_CAP')
        return report, 1
    report.update(status='PASS', next_action='REVIEWER_AND_OWNER_ACCEPTANCE')
    return report, 0
