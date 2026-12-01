"""Synthetic offline review consistency and findings-plus-marks gate regressions."""
import copy
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic.specification_review import validate_review, location_digest
from agentic.specification_checks import check_specification, fences


def raw(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + '\n').encode('utf-8')


def digest(value):
    return hashlib.sha256(value).hexdigest()


def identity(family='synthetic-family', kind='MODEL'):
    return dict(kind=kind, family=family, model='synthetic-model', session='synthetic-session',
                run='synthetic-run', effort='UNKNOWN', tool_version='UNKNOWN')


class SpecificationReviewTests(unittest.TestCase):
    def test_member_link_reproductions_and_controls_in_check_and_validate_review(self):
        original = self.spec.decode()
        before, rest = original.split('```awf-spec-json\n', 1)
        payload, after = rest.split('\n```', 1)
        doc = json.loads(payload)
        doc['members'].append('notes.md')
        linked = (before + '```awf-spec-json\n' + json.dumps(doc, indent=2) +
                  '\n```' + after + '\n[notes](notes.md#notes)\n')
        bad = '[details](missing.md) [details][undefined] see REQ-999'
        cases = (
            ('inline-broken', '[details](missing.md)', '', True),
            ('reference-broken', '[details][missing]\n[missing]: missing.md', '', True),
            ('identifier-undeclared', 'see REQ-999 for details', '', True),
            ('member-valid', '[details](specification.md#section-2) see REQ-001', '', False),
            ('member-code-span', f'`{bad}`', '', False),
            ('member-code-fence', f'```text\n{bad}\n```', '', False),
            ('prose-broken-control', '', '\n[details](missing.md)\n', True),
        )
        cli = [sys.executable, '-B', str(ROOT / '.agentic/scripts/check_specification.py')]
        common = ['--root', str(self.root), '--spec', 'specification.md']
        for name, content, suffix, broken in cases:
            with self.subTest(probe=name):
                (self.root / 'notes.md').write_text(
                    '<a id="notes"></a>\n' + content + '\n', encoding='utf-8', newline='\n')
                self.spec = (linked + suffix).encode('utf-8')
                (self.root / 'specification.md').write_bytes(self.spec)
                checked = subprocess.run(cli + ['check', *common], capture_output=True, timeout=30)
                self.mechanical = json.loads(checked.stdout)
                with self.subTest(command='check'):
                    self.assertEqual(1 if broken else 0, checked.returncode, self.mechanical)
                    self.assertFalse(self.mechanical['execution_authority'])
                    check = next(c for c in self.mechanical['checks'] if c['id'] == 'SC-LINKS')
                    self.assertEqual('FAIL' if broken else 'PASS', check['status'])
                    self.assertEqual(broken, any(s['check_id'] == 'SC-LINKS'
                                                for s in self.mechanical['finding_seeds']))
                    if broken and not suffix:
                        self.assertTrue(any(p.startswith('notes.md/') for p in check['locations']))
                self.record = self.make_record()
                self.run_review()
                validated = subprocess.run(cli + ['validate-review', *common,
                    '--mechanical', 'mechanical.json', '--review', 'review.json'],
                    capture_output=True, timeout=30)
                result = json.loads(validated.stdout)
                self.assertEqual(2 if broken else 0, validated.returncode, result)
                self.assertEqual('INVALID' if broken else 'PASS', result['status'])
                self.assertFalse(result['execution_authority'])
                if broken:
                    self.assertIn('SR-MECHANICAL-SEEDS', result['errors'])

    def accepted_major(self):
        for mark in self.record['scorecard']:
            mark['mark'] = 9
        finding = self.add_finding()
        finding.update(status='OWNER_ACCEPTED', resolution=dict(kind='OWNER_DECISION',
            actor='synthetic owner', reason='accept local rework', evidence=['synthetic decision'],
            document_sha256=digest(self.spec)))
        self.owner_decision(finding)
        self.record['gate'] = 'PASS'
        return finding

    def test_accepted_major_with_other_nines_passes_and_history_recomputes(self):
        self.accepted_major()
        result, code = self.run_review()
        self.assertEqual((0, 'PASS', 'PASS'), (code, result['gate'], result['status']), result)
        previous = self.advance()
        result, code = self.run_review(previous)
        self.assertEqual((0, 'PASS'), (code, result['gate']), result)

    def test_accepted_major_with_one_other_eight_passes(self):
        self.accepted_major()
        self.record['scorecard'][0]['mark'] = 8
        result, code = self.run_review()
        self.assertEqual((0, 'PASS'), (code, result['gate']), result)

    def test_accepted_major_with_two_other_eights_fails(self):
        self.accepted_major()
        for mark in self.record['scorecard'][:2]:
            mark['mark'] = 8
        self.record['gate'] = 'FAIL'
        result, code = self.run_review()
        self.assertEqual((1, 'FAIL'), (code, result['gate']), result)

    def test_accepted_major_without_bound_reason_fails(self):
        finding = self.accepted_major()
        finding['resolution']['reason'] = 'different unbound reason'
        self.assertIn('SR-OWNER-DECISION', self.assert_invalid()['errors'])

    def test_unaccepted_major_cannot_use_exemption(self):
        self.accepted_major()
        self.record['findings'][0].update(status='OPEN', resolution=None)
        self.record['gate'] = 'FAIL'
        result, code = self.run_review()
        self.assertEqual((1, 'FAIL'), (code, result['gate']), result)

    def test_accepted_major_with_open_minor_on_same_criterion_is_not_exempt(self):
        self.accepted_major()
        minor = self.finding('MINOR')
        minor['id'] = 'SF-002'
        self.record['findings'].append(minor)
        self.record['scorecard'][3]['findings'].append(minor['id'])
        self.record['gate'] = 'FAIL'
        result, code = self.run_review()
        self.assertEqual((1, 'FAIL'), (code, result['gate']), result)

    def test_cli_accepted_major_and_one_other_eight_passes(self):
        self.accepted_major()
        self.record['scorecard'][0]['mark'] = 8
        self.run_review()
        command = [sys.executable, '-B', str(ROOT / '.agentic/scripts/check_specification.py'),
                   'validate-review', '--root', str(self.root), '--spec', 'specification.md',
                   '--mechanical', 'mechanical.json', '--review', 'review.json']
        proc = subprocess.run(command, capture_output=True, timeout=30, env=os.environ.copy())
        result = json.loads(proc.stdout)
        self.assertEqual((0, 'PASS', 'PASS'), (proc.returncode, result['gate'], result['status']), result)
        self.assertFalse(result['execution_authority'])

    def test_nine_plus_gate_with_clear_findings(self):
        for mark in self.record['scorecard']:
            mark['mark'] = 9
        result, code = self.run_review()
        self.assertEqual((0, 'PASS'), (code, result['gate']), result)

    def test_single_eight_without_open_major_passes(self):
        for mark in self.record['scorecard']:
            mark['mark'] = 9
        self.record['scorecard'][0]['mark'] = 8
        result, code = self.run_review()
        self.assertEqual((0, 'PASS'), (code, result['gate']), result)

    def test_single_eight_with_open_major_fails(self):
        self.add_finding()
        self.record['scorecard'][3]['mark'] = 8
        result = self.assert_invalid()
        self.assertEqual('FAIL', result['gate'])
        self.assertIn('SR-SCORE-OPEN-SERIOUS', result['errors'])

    def test_two_eights_fail_clear_findings_gate(self):
        for mark in self.record['scorecard'][:2]:
            mark['mark'] = 8
        self.record['gate'] = 'FAIL'
        result, code = self.run_review()
        self.assertEqual((1, 'FAIL'), (code, result['gate']), result)

    def test_seven_fails_clear_findings_gate(self):
        self.record['scorecard'][0]['mark'] = 7
        self.record['gate'] = 'FAIL'
        result, code = self.run_review()
        self.assertEqual((1, 'FAIL'), (code, result['gate']), result)

    def test_all_tens_cannot_override_open_blocker(self):
        self.add_finding('BLOCKER')
        self.record['scorecard'][3]['mark'] = 10
        result = self.assert_invalid()
        self.assertEqual('FAIL', result['gate'])

    def test_marks_failure_at_round_three_requires_owner(self):
        self.record['scorecard'][0]['mark'] = 7
        self.record['gate'] = 'FAIL'
        self.advance()
        previous = self.advance()
        result, code = self.run_review(previous)
        self.assertEqual((1, 'FAIL', 'OWNER_DECISION_REQUIRED', 'OWNER_DECISION'),
                         (code, result['gate'], result['status'], result['next_action']), result)
        self.record['round'] = 4
        self.assert_invalid(previous)

    def test_first_review_without_marks_cannot_pass(self):
        self.record['scorecard'] = []
        self.assert_invalid()

    def test_enabled_module_uses_the_same_single_eight_allowance(self):
        self.enable('C')
        self.record['scorecard'][-1]['mark'] = 8
        self.assertEqual(0, self.run_review()[1])
        self.record['scorecard'][0]['mark'] = 8
        self.record['gate'] = 'FAIL'
        self.assertEqual(1, self.run_review()[1])

    def test_previous_gate_recomputed_from_marks(self):
        self.record['scorecard'][0]['mark'] = 7
        previous = self.advance()  # Forged historical PASS despite a seven.
        self.record['gate'] = 'FAIL'
        self.assertIn('SR-PREVIOUS-GATE', self.assert_invalid(previous)['errors'])

    def test_cli_recomputes_marks_gate(self):
        self.record['scorecard'][0]['mark'] = 7
        self.record['gate'] = 'FAIL'
        self.run_review()
        command = [sys.executable, '-B', str(ROOT / '.agentic/scripts/check_specification.py'),
                   'validate-review', '--root', str(self.root), '--spec', 'specification.md',
                   '--mechanical', 'mechanical.json', '--review', 'review.json']
        proc = subprocess.run(command, capture_output=True, timeout=30, env=os.environ.copy())
        result = json.loads(proc.stdout)
        self.assertEqual((1, 'FAIL', 'AMEND_WITHIN_CAP'),
                         (proc.returncode, result['gate'], result['next_action']), result)
        self.assertFalse(result['execution_authority'])

    def test_profile_override_cannot_remove_declared_independence(self):
        original = self.spec
        for module in 'AB':
            with self.subTest(module=module):
                self.spec = original
                self.enable(module)
                self.assertIn('SR-INDEPENDENCE', self.assert_invalid()['errors'])
                question = f'P-{ord(module) - ord("A") + 1}'
                self.record['effective_profile'][question]['enabled'] = False
                self.record['overrides'] = [dict(question=question, reason='critic judgement', evidence=['#scope'])]
                for row in self.record['coverage']:
                    if row['criterion'] == module:
                        row['status'] = 'N/A'
                self.record['scorecard'] = [m for m in self.record['scorecard'] if m['criterion'] != module]
                self.assertIn('SR-INDEPENDENCE', self.assert_invalid()['errors'])
                self.record['rounds'][0]['reviewer']['family'] = 'other-synthetic-family'
                self.assertEqual(0, self.run_review()[1])
                self.record['rounds'][0]['reviewer']['family'] = 'UNKNOWN'
                self.assertIn('SR-UNKNOWN-FAMILY', self.assert_invalid()['errors'])

    def test_canonical_broken_links_and_digest_claims_cannot_pass_clean_review(self):
        original = self.spec
        fields = [('tests', 'expectation'), ('requirements', 'statement'),
                  ('components', 'description'), ('evidence', 'description'),
                  ('decisions', 'value')]
        for group, field in fields:
            for check, claim in (
                    ('SC-LINKS', ' output matches [expected fixture](missing.md)'),
                    ('SC-DIGESTS', ' the block-lf sha256 of #value-example is ' + '0' * 64)):
                with self.subTest(group=group, check=check):
                    doc = fences(original.decode())[0]['specification'][2]
                    doc[group][0][field] += claim
                    before, rest = original.decode().split('```awf-spec-json\n', 1)
                    _, after = rest.split('\n```', 1)
                    self.change_specification((before + '```awf-spec-json\n' +
                                               json.dumps(doc, indent=2) + '\n```' + after).encode())
                    self.assertTrue(any(s['check_id'] == check
                                        for s in self.mechanical['finding_seeds']))
                    self.record = self.make_record()
                    self.assert_invalid()  # A clean record cannot omit the new seed.
                    for seed in self.mechanical['finding_seeds']:
                        finding = self.add_finding(criterion=seed['criterion'])
                        finding.update(seed_id=seed['id'], evidence=[seed['evidence']])
                    for mark in self.record['scorecard']:
                        mark['mark'] = 5
                    result, code = self.run_review()
                    self.assertEqual((1, 'FAIL'), (code, result['gate']), result)

    def setUp(self):
        self.root = Path(tempfile.gettempdir()) / ('awf-review-' + uuid.uuid4().hex)
        self.root.mkdir()
        self.spec = (ROOT / '.agentic/examples/specification.md').read_bytes()
        (self.root / 'specification.md').write_bytes(self.spec)
        self.mechanical, code = check_specification(self.root, 'specification.md')
        self.assertEqual(0, code)
        self.record = self.make_record()

    def make_record(self):
        profile = fences(self.spec.decode())[0]['specification'][2]['profile']
        criteria = [f'C-{i:02}' for i in range(1, 13)]
        enabled = [m for i, m in enumerate('ABCDE', 1) if profile[f'P-{i}']['enabled']]
        return dict(format='awf-spec-review-1', synthetic=True,
            document=dict(id='SYNTHETIC-FORMATTER', version='1', sha256=digest(self.spec)),
            rubric_sha256=digest((ROOT / '.agentic/docs/53-SPECIFICATION-REVIEW.md').read_bytes()),
            policy_sha256=digest((ROOT / '.agentic/defaults/specification-review-policy.json').read_bytes()),
            declared_profile=copy.deepcopy(profile), effective_profile=copy.deepcopy(profile), overrides=[],
            mechanical=copy.deepcopy(self.mechanical), mechanical_sha256=digest(raw(self.mechanical)),
            author=identity(), round=1, rounds=[dict(round=1, reviewer=identity(), evidence=['synthetic review only'])],
            coverage=[dict(criterion=c, status='REVIEWED', reason='synthetic coverage') for c in criteria] +
                     [dict(criterion=c, status='REVIEWED' if c in enabled else 'N/A',
                           reason='synthetic profile coverage') for c in 'ABCDE'],
            findings=[], gate='PASS', previous_record_sha256=None,
            scorecard=[dict(criterion=c, mark=10, previous_mark=None, previous_reason='FIRST_REVIEW',
                            findings=[], rationale='synthetic coverage; all checks clean') for c in criteria + enabled])

    def finding(self, severity='MAJOR', criterion='C-04'):
        return dict(id='SF-001', criterion=criterion, severity=severity, status='OPEN',
                    location='#scope', evidence=['synthetic contradictory statement'], consequence='rework',
                    raised=dict(document_sha256=digest(self.spec), location_sha256=location_digest(self.spec, '#scope')),
                    closure_condition='change the specification', resolution=None, seed_id=None, boundary_code=None)

    def add_finding(self, severity='MAJOR', criterion='C-04'):
        finding = self.finding(severity, criterion)
        self.record['findings'].append(finding)
        mark = next(m for m in self.record['scorecard'] if m['criterion'] == criterion)
        mark.update(mark=9 if severity == 'MINOR' else 5, findings=[finding['id']])
        self.record['gate'] = 'PASS' if severity == 'MINOR' else 'FAIL'
        return finding

    def run_review(self, previous=None):
        if previous is None:
            previous = getattr(self, 'previous_record', None)
        for name, value in [('mechanical.json', self.mechanical), ('review.json', self.record)]:
            (self.root / name).write_bytes(raw(value))
        if previous is not None:
            (self.root / 'previous.json').write_bytes(raw(previous))
        return validate_review(self.root, 'specification.md', 'mechanical.json', 'review.json',
                               'previous.json' if previous is not None else None)

    def change_specification(self, value):
        self.spec = value
        (self.root / 'specification.md').write_bytes(value)
        self.mechanical, _ = check_specification(self.root, 'specification.md')
        self.record.update(document=dict(self.record['document'], sha256=digest(value)),
                           mechanical=copy.deepcopy(self.mechanical), mechanical_sha256=digest(raw(self.mechanical)))

    def owner_decision(self, finding):
        decision = dict(kind='OWNER_DECISION', document=copy.deepcopy(self.record['document']),
                        finding_id=finding['id'], actor=finding['resolution']['actor'],
                        reason=finding['resolution']['reason'])
        payload = raw(decision)
        (self.root / 'owner-decision.json').write_bytes(payload)
        finding['resolution']['owner_decision'] = dict(path='owner-decision.json', sha256=digest(payload))

    def test_unrelated_change_cannot_close_located_defect(self):
        finding = self.add_finding()
        previous = self.advance()
        previous_text = self.spec.decode()
        self.change_specification(self.spec.replace(b'a local formatter', b'a synthetic local formatter'))
        finding.update(status='FIXED', resolution=dict(kind='SPECIFICATION_CHANGE', actor='author',
            reason='changed design', evidence=['author explanation'], document_sha256=digest(self.spec),
            previous_specification_text=previous_text))
        self.record['gate'] = 'PASS'
        result = self.assert_invalid(previous)
        self.assertIn('SR-SPECIFICATION-CHANGE', result['errors'])

    def test_owner_decision_reference_required_and_bound_to_document_version(self):
        finding = self.add_finding()
        finding.update(status='OWNER_ACCEPTED', resolution=dict(kind='OWNER_DECISION', actor='synthetic owner',
            reason='accepted local rework', evidence=['author explanation'], document_sha256=digest(self.spec)))
        self.record['gate'] = 'PASS'
        self.assertIn('SR-OWNER-DECISION', self.assert_invalid()['errors'])
        self.owner_decision(finding)
        self.assertEqual(0, self.run_review()[1])
        for field in ('id', 'version', 'sha256'):
            self.owner_decision(finding)
            decision = json.loads((self.root / 'owner-decision.json').read_bytes())
            decision['document'][field] = 'different'
            payload = raw(decision)
            (self.root / 'owner-decision.json').write_bytes(payload)
            finding['resolution']['owner_decision']['sha256'] = digest(payload)
            self.assertIn('SR-OWNER-DECISION', self.assert_invalid()['errors'])

    def assert_invalid(self, previous=None):
        result, code = self.run_review(previous)
        self.assertEqual(2, code, result)
        self.assertEqual('INVALID', result['status'])
        self.assertFalse(result['execution_authority'])
        return result

    def enable(self, module):
        doc = fences(self.spec.decode())[0]['specification'][2]
        question = f'P-{ord(module) - ord("A") + 1}'
        doc['profile'][question]['enabled'] = True
        body = self.spec.decode()
        start = body.index('```awf-spec-json\n') + len('```awf-spec-json\n')
        end = body.index('```', start)
        self.spec = (body[:start] + raw(doc).decode() + body[end:]).encode()
        (self.root / 'specification.md').write_bytes(self.spec)
        self.mechanical, code = check_specification(self.root, 'specification.md')
        self.assertEqual(0, code)
        self.record = self.make_record()

    def test_clean_passes_and_low_marks_fail_without_authority(self):
        result, code = self.run_review()
        self.assertEqual(0, code, result)
        self.assertEqual('PASS', result['gate'])
        self.assertFalse(result['execution_authority'])
        for mark in self.record['scorecard']:
            mark['mark'] = 0
        self.record['gate'] = 'FAIL'
        again, code = self.run_review()
        self.assertEqual((1, 'FAIL'), (code, again['gate']))

    def test_forged_pass_recomputed(self):
        self.add_finding('BLOCKER')
        self.record['gate'] = 'PASS'
        self.assertEqual('FAIL', self.assert_invalid()['gate'])

    def test_score_based_gate_injection(self):
        self.record['score_threshold'] = 0
        self.assert_invalid()
        self.record.pop('score_threshold')
        self.record['gate'] = {'minimum_score': 0}
        self.assert_invalid()

    def test_eight_plus_with_open_major_or_blocker(self):
        for severity in ('MAJOR', 'BLOCKER'):
            for mark in (8, 9, 10):
                self.record = self.make_record()
                self.add_finding(severity)
                self.record['scorecard'][3]['mark'] = mark
                self.assertEqual('FAIL', self.assert_invalid()['gate'])

    def test_invalid_ten_even_with_fixed_or_minor_finding(self):
        self.add_finding('MINOR')
        self.record['scorecard'][3]['mark'] = 10
        self.assert_invalid()

    def test_missing_previous_marks_first_review(self):
        del self.record['scorecard'][0]['previous_mark']
        self.assert_invalid()

    def test_off_module_skip_and_applicable_core_cannot_skip(self):
        self.assertEqual(0, self.run_review()[1])
        self.record['coverage'][0]['status'] = 'N/A'
        self.assert_invalid()
        self.record = self.make_record()
        self.record['coverage'][-1]['status'] = 'REVIEWED'
        self.assert_invalid()

    def test_exact_coverage_and_marks(self):
        for field in ('coverage', 'scorecard'):
            original = copy.deepcopy(self.record[field])
            self.record[field].append(copy.deepcopy(original[0]))
            self.assert_invalid()
            self.record[field] = original[1:]
            self.assert_invalid()
            self.record[field] = original
        self.record['scorecard'][0]['mark'] = True
        self.assert_invalid()
        self.record['scorecard'][0]['mark'] = 10.0
        self.assert_invalid()

    def test_evidence_and_mark_citations_required(self):
        finding = self.add_finding()
        finding['evidence'] = ['   ']
        self.assert_invalid()
        finding['evidence'] = ['synthetic evidence']
        self.record['scorecard'][3]['findings'] = []
        self.assert_invalid()

    def test_author_explanation_cannot_close(self):
        finding = self.add_finding()
        finding.update(status='FIXED', resolution=dict(kind='AUTHOR_EXPLANATION', actor='author',
            reason='I meant something else', evidence=['author explanation'], document_sha256=digest(self.spec)))
        self.record['gate'] = 'PASS'
        self.assert_invalid()

    def test_relabelled_author_explanation_cannot_close_unchanged_specification(self):
        finding = self.add_finding()
        previous = self.advance()
        finding.update(status='FIXED', resolution=dict(kind='SPECIFICATION_CHANGE', actor='author',
            reason='I meant something else', evidence=['author explanation'], document_sha256=digest(self.spec),
            previous_specification_text=self.spec.decode()))
        self.record['gate'] = 'PASS'
        self.assert_invalid(previous)

    def test_unfilled_independence_provenance_fails(self):
        for module in 'AB':
            for field in ('family', 'model', 'session', 'run'):
                for value in ('UNFILLED', ' ', 'placeholder', 'UNKNOWN', 'CHANGE_ME', 'TBD', '?'):
                    with self.subTest(module=module, field=field, value=value):
                        self.enable(module)
                        reviewer = self.record['rounds'][0]['reviewer']
                        reviewer['family'] = 'other-synthetic-family'
                        reviewer[field] = value
                        self.assert_invalid()

    def test_mechanical_minor_with_reason_remains_nonblocking(self):
        self.spec += b'\n[broken](missing.md)\n'
        (self.root / 'specification.md').write_bytes(self.spec)
        self.mechanical, _ = check_specification(self.root, 'specification.md')
        self.record = self.make_record()
        seed = self.mechanical['finding_seeds'][0]
        finding = self.add_finding('MINOR', seed['criterion'])
        finding.update(seed_id=seed['id'], evidence=[seed['evidence']],
                       severity_reason='local, cheap link correction')
        for mark in self.record['scorecard']:
            mark['mark'] = 9
        result, code = self.run_review()
        self.assertEqual((0, 'PASS'), (code, result['gate']), result)
        del finding['severity_reason']
        self.assertIn('SR-SEED-SEVERITY', self.assert_invalid()['errors'])
        finding['severity_reason'] = ' '
        self.assert_invalid()
        finding.update(severity='BLOCKER', severity_reason='missing safety-critical reference')
        next(m for m in self.record['scorecard'] if m['criterion'] == seed['criterion'])['mark'] = 5
        self.record['gate'] = 'FAIL'
        self.assertEqual(1, self.run_review()[1])
        del finding['severity_reason']
        self.assertIn('SR-SEED-SEVERITY', self.assert_invalid()['errors'])

    def test_owner_accepted_major_requires_bound_reason_and_evidence(self):
        finding = self.add_finding()
        finding.update(status='OWNER_ACCEPTED', resolution=dict(kind='OWNER_DECISION', actor='synthetic owner',
            reason='synthetic local rework accepted', evidence=['synthetic owner decision'], document_sha256=digest(self.spec)))
        self.record['gate'] = 'PASS'
        self.owner_decision(finding)
        self.assertEqual(0, self.run_review()[1])
        finding['resolution']['reason'] = ' '
        self.assert_invalid()
        finding['resolution']['reason'] = 'accepted'
        finding['boundary_code'] = 'UNSAFE_PATH'
        self.assert_invalid()

    def test_open_minor_does_not_block(self):
        self.add_finding('MINOR')
        self.assertEqual(0, self.run_review()[1])

    def test_omitted_mechanical_seeds_and_forged_mechanical(self):
        self.spec = self.spec.replace(b'lowercase', b'Undefined') if b'lowercase' in self.spec else self.spec + b'\n[broken](missing.md)\n'
        (self.root / 'specification.md').write_bytes(self.spec)
        self.mechanical, _ = check_specification(self.root, 'specification.md')
        self.assertTrue(self.mechanical['finding_seeds'])
        self.record = self.make_record()
        self.assert_invalid()
        for i, seed in enumerate(self.mechanical['finding_seeds'], 1):
            finding = self.finding(criterion=seed['criterion'])
            finding.update(id=f'SF-{i:03}', seed_id=seed['id'], evidence=[seed['evidence']])
            self.record['findings'].append(finding)
        for mark in self.record['scorecard']:
            mark.update(mark=5, findings=[f['id'] for f in self.record['findings'] if f['criterion'] == mark['criterion']])
        self.record['gate'] = 'FAIL'
        result, code = self.run_review()
        self.assertEqual((1, 'FAIL'), (code, result['gate']), result)
        self.mechanical['checks'][0]['message'] = 'forged'
        self.record['mechanical'] = copy.deepcopy(self.mechanical)
        self.record['mechanical_sha256'] = digest(raw(self.mechanical))
        self.assert_invalid()

    def test_same_family_and_unknown_fail_with_a_or_b(self):
        for module in 'AB':
            self.enable(module)
            self.assert_invalid()
            self.record['rounds'][0]['reviewer']['family'] = 'UNKNOWN'
            self.assert_invalid()
            self.record['rounds'][0]['reviewer']['family'] = 'other-synthetic-family'
            self.assertEqual(0, self.run_review()[1])
            self.record['rounds'][0]['reviewer'] = identity('UNKNOWN', 'HUMAN')
            self.assertEqual(0, self.run_review()[1])

    def advance(self):
        previous = copy.deepcopy(self.record)
        self.record['round'] += 1
        self.record['rounds'].append(dict(round=self.record['round'], reviewer=identity(), evidence=['synthetic next review']))
        self.record['previous_record_sha256'] = digest(raw(previous))
        for mark in self.record['scorecard']:
            old = next(m for m in previous['scorecard'] if m['criterion'] == mark['criterion'])
            mark.update(previous_mark=old['mark'], previous_reason='PREVIOUS_REVIEW')
        return previous

    def test_previous_marks_digest_history_and_retained_findings(self):
        self.add_finding('MINOR')
        previous = self.advance()
        self.assertEqual(0, self.run_review(previous)[1])
        self.record['scorecard'][0]['previous_mark'] = None
        self.assert_invalid(previous)
        self.record['scorecard'][0]['previous_mark'] = 10
        self.record['findings'] = []
        self.record['scorecard'][3].update(mark=10, findings=[])
        self.assert_invalid(previous)

    def test_cap_exhaustion_never_round_four(self):
        self.add_finding()
        self.advance()
        previous = self.advance()
        result, code = self.run_review(previous)
        self.assertEqual((1, 'OWNER_DECISION_REQUIRED', 'FAIL'), (code, result['status'], result['gate']), result)
        self.record['round'] = 4
        self.assert_invalid(previous)

    def test_stale_spec_policy_and_mechanical_bindings(self):
        for field in ('rubric_sha256', 'policy_sha256', 'mechanical_sha256'):
            saved = self.record[field]
            self.record[field] = '0' * 64
            self.assert_invalid()
            self.record[field] = saved
        self.record['document']['sha256'] = '0' * 64
        self.assert_invalid()

    def test_profile_override_requires_evidence(self):
        self.record['effective_profile']['P-3']['enabled'] = True
        self.assert_invalid()

    def test_enabled_module_cannot_skip_and_override_can_enable(self):
        self.enable('C')
        next(c for c in self.record['coverage'] if c['criterion'] == 'C')['status'] = 'N/A'
        self.assert_invalid()
        self.record = self.make_record()
        self.record['effective_profile']['P-4']['enabled'] = True
        self.record['overrides'] = [dict(question='P-4', reason='synthetic operator required',
                                          evidence=['synthetic delivery statement'])]
        next(c for c in self.record['coverage'] if c['criterion'] == 'D')['status'] = 'REVIEWED'
        mark = copy.deepcopy(self.record['scorecard'][0])
        mark['criterion'] = 'D'
        self.record['scorecard'].append(mark)
        self.assertEqual(0, self.run_review()[1])

    def test_owner_accepted_major_stays_below_eight(self):
        finding = self.add_finding()
        finding.update(status='OWNER_ACCEPTED', resolution=dict(kind='OWNER_DECISION', actor='synthetic owner',
            reason='synthetic accepted rework', evidence=['synthetic decision'], document_sha256=digest(self.spec)))
        self.record['gate'] = 'PASS'
        self.owner_decision(finding)
        self.record['scorecard'][3]['mark'] = 8
        self.assertEqual('PASS', self.assert_invalid()['gate'])

    def test_fixed_finding_requires_specification_change_and_current_binding(self):
        finding = self.add_finding()
        self.previous_record = self.advance()
        previous_text = self.spec.decode()
        self.change_specification(self.spec.replace(b'one return value;', b'one constant return value;'))
        finding.update(status='FIXED', resolution=dict(kind='SPECIFICATION_CHANGE', actor='synthetic verifier',
            reason='synthetic change verified', evidence=['synthetic change evidence'], document_sha256=digest(self.spec),
            previous_specification_text=previous_text))
        self.record['gate'] = 'PASS'
        self.record['scorecard'][3]['mark'] = 9
        self.assertEqual(0, self.run_review()[1])
        finding['resolution']['document_sha256'] = '0' * 64
        self.assert_invalid()

    def test_closed_mechanical_seed_retained_on_next_review(self):
        original = self.spec
        self.spec += b'\n<a id="broken-link"></a>\n[broken](missing.md)\n'
        (self.root / 'specification.md').write_bytes(self.spec)
        self.mechanical, _ = check_specification(self.root, 'specification.md')
        self.record = self.make_record()
        seed = self.mechanical['finding_seeds'][0]
        finding = self.add_finding(criterion=seed['criterion'])
        finding.update(location='#broken-link', raised=dict(document_sha256=digest(self.spec),
            location_sha256=location_digest(self.spec, '#broken-link')))
        finding.update(seed_id=seed['id'], evidence=[seed['evidence']])
        for mark in self.record['scorecard']:
            mark['mark'] = 5
        self.assertEqual(1, self.run_review()[1])
        previous_text = self.spec.decode()
        previous = self.advance()
        self.spec = original
        (self.root / 'specification.md').write_bytes(self.spec)
        self.mechanical, _ = check_specification(self.root, 'specification.md')
        self.record.update(document=dict(self.record['document'], sha256=digest(self.spec)),
                           mechanical=copy.deepcopy(self.mechanical), mechanical_sha256=digest(raw(self.mechanical)), gate='PASS')
        finding.update(status='FIXED', resolution=dict(kind='SPECIFICATION_CHANGE', actor='synthetic verifier',
            reason='broken link removed', evidence=['synthetic link change verified'], document_sha256=digest(self.spec),
            previous_specification_text=previous_text))
        for mark in self.record['scorecard']:
            mark['mark'] = 9
        self.assertEqual(0, self.run_review(previous)[1])

    def test_previous_digest_and_independent_round_cannot_be_rewritten(self):
        self.enable('A')
        self.record['rounds'][0]['reviewer']['family'] = 'different-synthetic-family'
        previous = self.advance()
        self.assertEqual(0, self.run_review(previous)[1])
        self.record['rounds'][0]['reviewer']['family'] = 'synthetic-family'
        self.assert_invalid(previous)
        self.record['rounds'][0] = copy.deepcopy(previous['rounds'][0])
        self.record['previous_record_sha256'] = '0' * 64
        self.assert_invalid(previous)

    def test_previous_scorecard_must_be_complete_unique_and_obey_marks_rules(self):
        for alteration in ('duplicate', 'missing', 'open_major_eight'):
            self.record = self.make_record()
            if alteration == 'open_major_eight':
                self.add_finding()
            previous = self.advance()
            if alteration == 'duplicate':
                previous['scorecard'].append(copy.deepcopy(previous['scorecard'][0]))
            elif alteration == 'missing':
                previous['scorecard'].pop()
            else:
                previous['scorecard'][3]['mark'] = 8
                self.record['scorecard'][3]['previous_mark'] = 8
            self.record['previous_record_sha256'] = digest(raw(previous))
            self.assert_invalid(previous)

    def test_generated_worked_example_validates(self):
        result, code = validate_review(ROOT / '.agentic/examples', 'specification.md',
                                      'specification-mechanical.json', 'specification-review.json')
        self.assertEqual((0, 'PASS'), (code, result['gate']), result)

    def test_missing_schema_tooling_returns_invalid(self):
        self.run_review()
        with mock.patch('agentic.specification_review.Draft202012Validator', None):
            result, code = validate_review(self.root, 'specification.md', 'mechanical.json', 'review.json')
        self.assertEqual(2, code)
        self.assertEqual('INVALID', result['status'])

    def test_cli_single_json_no_mutation_or_network(self):
        self.run_review()
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        with mock.patch.object(socket, 'socket', side_effect=AssertionError('network')), \
             mock.patch.object(subprocess, 'Popen', side_effect=AssertionError('child')):
            result, code = validate_review(self.root, 'specification.md', 'mechanical.json', 'review.json')
        self.assertEqual(0, code, result)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})
        command = [sys.executable, '-B', str(ROOT / '.agentic/scripts/check_specification.py'),
                   'validate-review', '--root', str(self.root), '--spec', 'specification.md',
                   '--mechanical', 'mechanical.json', '--review', 'review.json']
        proc = subprocess.run(command, capture_output=True, timeout=30, env=os.environ.copy())
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertFalse(json.loads(proc.stdout)['execution_authority'])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})
        for path, payload in [('review.json', b'{"a":1,"a":2}'), ('review.json', b'[]')]:
            (self.root / path).write_bytes(payload)
            result, code = validate_review(self.root, 'specification.md', 'mechanical.json', path)
            self.assertEqual(2, code)
            self.assertEqual('INVALID', result['status'])
        result, code = validate_review(self.root, '../escape', 'mechanical.json', 'review.json')
        self.assertEqual(2, code)

    def test_unsafe_aliases_and_hardlinked_record_refused(self):
        self.run_review()
        # Construct the synthetic absolute path to avoid publication-scan local-path literals.
        drive = 'C'
        for path in ('../review.json', '/review.json', drive + ':/review.json', 'REVIEW.json', './review.json',
                     'review.json:stream', 'review%2ejson', 'REVIEW~1.JSON'):
            with self.subTest(path=path):
                self.assertEqual(2, validate_review(self.root, 'specification.md', 'mechanical.json', path)[1])
        os.link(self.root / 'review.json', self.root / 'alias.json')
        self.assertEqual(2, validate_review(self.root, 'specification.md', 'mechanical.json', 'alias.json')[1])


if __name__ == '__main__':
    unittest.main()
