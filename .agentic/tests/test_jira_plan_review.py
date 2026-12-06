"""Owner's twelve-criterion, three-round gate."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from agentic.jira_plan_review import evaluate_review as bound_review, ReviewError
from agentic.jira_plan import canonical_bytes, digest
from test_jira_plan import fixture
from agentic.jira_plan import build_plan, check_plan


def artifacts():
    p, s, c = fixture()
    p['tickets'][2]['dependencies'] = ['PLAN-2']
    plan = build_plan(p, s, c)
    report = check_plan(p, s, c, plan, [])
    return plan, report, (p, s, c, [])


def evaluate_review(record):
    """Existing score cases now use real bound artifacts and decision bytes."""
    r = copy.deepcopy(record)
    plan, report, inputs = artifacts()
    decisions = {}
    for f in r['findings']:
        f.setdefault('seed_id', None)
        resolution = f['resolution']
        if resolution:
            decision = dict(kind='OWNER_DECISION', plan_sha256=r['plan_sha256'],
                finding_id=f['id'], actor=resolution['actor'], reason=resolution['reason'])
            path = f['id'] + '.json'
            decisions[path] = canonical_bytes(decision)
            resolution.update(kind='OWNER_DECISION', plan_sha256=r['plan_sha256'],
                owner_decision={'path': path, 'sha256': digest(decision)})
    history = []
    for number in range(1, r['round']):
        prior = copy.deepcopy(r)
        prior.update(round=number, previous_record_sha256=(
            digest(history[-1]['record']) if history else None))
        history.append(dict(record=prior, record_raw=canonical_bytes(prior),
            plan_raw=canonical_bytes(plan), mechanical_raw=canonical_bytes(report), checker_inputs=inputs))
    if history:
        r['previous_record_sha256'] = digest(history[-1]['record'])
    return bound_review(r, plan_raw=canonical_bytes(plan), mechanical_raw=canonical_bytes(report),
                        checker_inputs=inputs, previous=history, owner_decisions=decisions)


def record():
    plan, mechanical, _ = artifacts()
    return {'format': 'awf-jira-plan-review-1', 'plan_sha256': digest(plan),
        'mechanical_sha256': digest(mechanical), 'round': 1, 'previous_record_sha256': None,
        'inputs': {name: name + ('.md' if name == 'spec' else '.json') for name in
                   ('proposal', 'spec', 'config', 'plan', 'existing', 'mechanical')},
        'reviewer': {'identity': 'independent reviewer', 'family': 'human'},
        'marks': [{'criterion_id': f'J-{i:02}', 'mark': 9, 'reason': 'evidence checked'}
                  for i in range(1, 13)], 'findings': []}


class ReviewTests(unittest.TestCase):
    def test_all_nine(self):
        result = evaluate_review(record())
        self.assertEqual('PASS', result['gate'])
        self.assertFalse(result['execution_authority'])

    def test_one_eight(self):
        r = record()
        r['marks'][0]['mark'] = 8
        self.assertEqual('PASS', evaluate_review(r)['gate'])

    def finding(self, severity='MAJOR', status='OPEN'):
        return {'id': 'JF-001', 'criterion_id': 'J-01', 'severity': severity,
                'status': status, 'evidence': '/coverage/REQ-001',
                'description': 'Coverage needs correction', 'resolution': None}

    def test_one_eight_open_major(self):
        r = record()
        r['marks'][0]['mark'] = 8
        r['findings'] = [self.finding()]
        self.assertEqual('FAIL', evaluate_review(r)['gate'])

    def test_two_eights(self):
        r = record()
        r['marks'][0]['mark'] = r['marks'][1]['mark'] = 8
        self.assertEqual('FAIL', evaluate_review(r)['gate'])

    def test_open_blocker(self):
        r = record()
        r['findings'] = [self.finding('BLOCKER')]
        self.assertEqual('FAIL', evaluate_review(r)['gate'])

    def test_third_round_failure_requires_owner(self):
        r = record()
        r['round'] = 3
        r['marks'][0]['mark'] = 7
        self.assertEqual('OWNER_DECISION_REQUIRED', evaluate_review(r)['next_action'])
        r['round'] = 4
        with self.assertRaises(ReviewError):
            evaluate_review(r)

    def test_missing_or_duplicate_criterion_refused(self):
        for marks in [record()['marks'][:-1], [record()['marks'][0]] * 12]:
            r = record()
            r['marks'] = marks
            with self.assertRaises(ReviewError):
                evaluate_review(r)

    def test_major_acceptance_needs_reason_and_blocker_cannot_be_accepted(self):
        r = record()
        r['findings'] = [self.finding(status='OWNER_ACCEPTED')]
        with self.assertRaises(ReviewError):
            evaluate_review(r)
        r['findings'][0]['resolution'] = {'actor': 'owner', 'reason': 'bounded risk',
            'evidence': 'recorded decision'}
        r['marks'][0]['mark'] = 7
        self.assertEqual('PASS', evaluate_review(r)['gate'])
        r['findings'][0]['severity'] = 'BLOCKER'
        self.assertEqual('FAIL', evaluate_review(r)['gate'])

    def test_accepted_major_exception_is_local_and_below_eight(self):
        r = record()
        finding = self.finding(status='OWNER_ACCEPTED')
        finding['resolution'] = {'actor': 'owner', 'reason': 'bounded risk',
                                 'evidence': 'recorded decision'}
        r['findings'] = [finding]
        r['marks'][0]['mark'] = 7
        r['marks'][1]['mark'] = 8
        self.assertEqual('PASS', evaluate_review(r)['gate'])
        r['marks'][2]['mark'] = 8
        self.assertEqual('FAIL', evaluate_review(r)['gate'])
        r['marks'][2]['mark'] = 9
        r['marks'][0]['mark'] = 9
        self.assertEqual('FAIL', evaluate_review(r)['gate'])

    def test_accepted_major_cannot_hide_another_open_finding(self):
        r = record()
        accepted = self.finding(status='OWNER_ACCEPTED')
        accepted['resolution'] = {'actor': 'owner', 'reason': 'bounded risk',
                                  'evidence': 'recorded decision'}
        minor = self.finding('MINOR')
        minor['id'] = 'JF-002'
        r['findings'] = [accepted, minor]
        r['marks'][0]['mark'] = 7
        self.assertEqual('FAIL', evaluate_review(r)['gate'])

    def test_boundary_major_cannot_be_owner_accepted(self):
        r = record()
        finding = self.finding(status='OWNER_ACCEPTED')
        finding['criterion_id'] = 'BOUNDARY'
        finding['resolution'] = {'actor': 'owner', 'reason': 'bounded risk',
                                 'evidence': 'recorded decision'}
        r['findings'] = [finding]
        self.assertEqual('FAIL', evaluate_review(r)['gate'])


class AdvisoryReviewTests(unittest.TestCase):
    def bundle(self, number=1, previous=None):
        from test_jira_plan import fixture
        from agentic.jira_plan import build_plan, check_plan, canonical_bytes, digest
        p, s, c = fixture()
        p['tickets'][2]['dependencies'] = ['PLAN-2']
        plan = build_plan(p, s, c)
        mechanical = check_plan(p, s, c, plan, [])
        r = record()
        r.update(round=number, plan_sha256=digest(plan), mechanical_sha256=digest(mechanical),
                 previous_record_sha256=digest(previous['record']) if previous else None)
        return dict(record=r, plan_raw=canonical_bytes(plan), mechanical_raw=canonical_bytes(mechanical),
                    checker_inputs=(p, s, c, []))

    def run_bundle(self, b, previous=(), decisions=None):
        from agentic.jira_plan_review import evaluate_review as bound_gate
        return bound_gate(b['record'], plan_raw=b['plan_raw'], mechanical_raw=b['mechanical_raw'],
                          checker_inputs=b['checker_inputs'], previous=[
                              {**p, 'record_raw': canonical_bytes(p['record'])} for p in previous],
                          owner_decisions=decisions or {})

    def test_checker_and_plan_bytes_bound(self):
        b = self.bundle()
        self.assertEqual('PASS', self.run_bundle(b)['gate'])
        for field in ('plan_sha256', 'mechanical_sha256'):
            bad = copy.deepcopy(b)
            bad['record'][field] = '0' * 64
            with self.assertRaises(ReviewError):
                self.run_bundle(bad)
        bad = copy.deepcopy(b)
        bad['mechanical_raw'] = b'{}'
        with self.assertRaises(ReviewError):
            self.run_bundle(bad)
        with self.assertRaises(ReviewError):
            bound_review(record())

    def test_failed_and_unverified_checks_require_retained_seeds(self):
        from agentic.jira_plan import canonical_bytes, check_plan, digest
        import json
        for mode in ('date', 'overlap', 'invalid'):
            b = self.bundle()
            plan = json.loads(b['plan_raw'])
            p, s, c, existing = b['checker_inputs']
            if mode == 'date':
                plan['tickets'][0]['due_date'] = '2027-01-01'
            elif mode == 'overlap':
                p['tickets'][2]['dependencies'] = []
            else:
                c['jira']['planning'].pop('team')
            b['plan_raw'] = canonical_bytes(plan)
            report = check_plan(p, s, c, plan, existing)
            b['mechanical_raw'] = canonical_bytes(report)
            b['record'].update(plan_sha256=digest(plan), mechanical_sha256=digest(report))
            with self.assertRaises(ReviewError):
                self.run_bundle(b)
            b['record']['findings'] = [dict(id=f'JF-{i:03}', criterion_id=k, seed_id=k,
                severity='MAJOR', status='OPEN', evidence='checker: ' + k,
                description='Mechanical result requires correction', resolution=None)
                for i, (k, v) in enumerate(report['checks'].items(), 1) if v['status'] != 'PASS']
            for mark in b['record']['marks']:
                if any(f['criterion_id'] == mark['criterion_id'] for f in b['record']['findings']):
                    mark['mark'] = 7
            self.assertEqual('FAIL', self.run_bundle(b)['gate'])

    def test_round_chain_gaps_resets_fourth_and_dropped_finding(self):
        from agentic.jira_plan import digest
        a = self.bundle()
        a['record']['marks'][0]['mark'] = 7
        a['record']['findings'] = [ReviewTests().finding() | {'seed_id': None}]
        b = self.bundle(2, a)
        with self.assertRaises(ReviewError):
            self.run_bundle(b, [a])
        b['record']['findings'] = copy.deepcopy(a['record']['findings'])
        b['record']['marks'][0]['mark'] = 7
        self.assertEqual('FAIL', self.run_bundle(b, [a])['gate'])
        c = self.bundle(3, b)
        c['record']['findings'] = copy.deepcopy(b['record']['findings'])
        c['record']['marks'][0]['mark'] = 7
        self.assertEqual('OWNER_DECISION_REQUIRED', self.run_bundle(c, [a, b])['next_action'])
        for history, number in [([b], 3), ([a, b], 1), ([a, b, c], 4)]:
            bad = copy.deepcopy(c)
            bad['record']['round'] = number
            with self.assertRaises(ReviewError):
                self.run_bundle(bad, history)
        b['record']['previous_record_sha256'] = '0' * 64
        with self.assertRaises(ReviewError):
            self.run_bundle(b, [a])

    def test_marks_and_owner_decision_binding(self):
        from agentic.jira_plan import canonical_bytes, digest
        for mark in (8.0, True, -1, 11):
            b = self.bundle()
            b['record']['marks'][0]['mark'] = mark
            with self.assertRaises(ReviewError):
                self.run_bundle(b)
        b = self.bundle()
        f = ReviewTests().finding('MINOR') | {'seed_id': None}
        b['record']['findings'] = [f]
        b['record']['marks'][0]['mark'] = 10
        self.assertEqual('FAIL', self.run_bundle(b)['gate'])
        f['severity'] = 'MAJOR'
        b['record']['marks'][0]['mark'] = 9
        self.assertEqual('FAIL', self.run_bundle(b)['gate'])
        f['status'] = 'OWNER_ACCEPTED'
        f['resolution'] = {'actor': 'worker', 'reason': 'bounded risk', 'evidence': 'decision'}
        b['record']['marks'][0]['mark'] = 7
        with self.assertRaises(ReviewError):
            self.run_bundle(b)
        decisions = {}
        for i, severity in [(1, 'MAJOR'), (2, 'MINOR')]:
            f = ReviewTests().finding(severity, 'OWNER_ACCEPTED') | {'id': f'JF-{i:03}', 'seed_id': None}
            decision = {'kind': 'OWNER_DECISION', 'plan_sha256': b['record']['plan_sha256'],
                        'finding_id': f['id'], 'actor': 'owner', 'reason': 'bounded risk'}
            path = f'decision-{i}.json'
            decisions[path] = canonical_bytes(decision)
            f['resolution'] = {'actor': 'owner', 'reason': 'bounded risk', 'evidence': 'decision',
                'kind': 'OWNER_DECISION', 'plan_sha256': b['record']['plan_sha256'],
                'owner_decision': {'path': path, 'sha256': digest(decision)}}
            if i == 1:
                b['record']['findings'] = []
            b['record']['findings'].append(f)
        self.assertEqual('PASS', self.run_bundle(b, decisions=decisions)['gate'])
        decisions['decision-1.json'] = b'{}'
        with self.assertRaises(ReviewError):
            self.run_bundle(b, decisions=decisions)


    def test_fix_requires_new_plan_and_retains_seed_history(self):
        from agentic.jira_plan import canonical_bytes, digest, build_plan, check_plan
        a = self.bundle()
        a['record']['findings'] = [ReviewTests().finding() | {'seed_id': None}]
        a['record']['marks'][0]['mark'] = 7
        b = self.bundle(2, a)
        f = copy.deepcopy(a['record']['findings'][0])
        f.update(status='FIXED', resolution=dict(kind='PLAN_CHANGE', actor='writer',
            reason='coverage corrected', evidence='changed plan', owner_decision=None,
            plan_sha256=b['record']['plan_sha256']))
        b['record']['findings'] = [f]
        with self.assertRaises(ReviewError):
            self.run_bundle(b, [a])
        # Merely reformatting the same plan is not a corrective plan change.
        b['plan_raw'] += b'\n'
        b['record']['plan_sha256'] = __import__('hashlib').sha256(b['plan_raw']).hexdigest()
        f['resolution']['plan_sha256'] = b['record']['plan_sha256']
        with self.assertRaises(ReviewError):
            self.run_bundle(b, [a])
        p, spec, c, existing = b['checker_inputs']
        p['tickets'][0]['summary'] += ' revised'
        plan = build_plan(p, spec, c)
        report = check_plan(p, spec, c, plan, existing)
        b.update(plan_raw=canonical_bytes(plan), mechanical_raw=canonical_bytes(report))
        b['record'].update(plan_sha256=digest(plan), mechanical_sha256=digest(report))
        f['resolution']['plan_sha256'] = digest(plan)
        self.assertEqual('PASS', self.run_bundle(b, [a])['gate'])
        b['record']['findings'] = []
        with self.assertRaises(ReviewError):
            self.run_bundle(b, [a])

    def test_file_validation_and_cli_bind_actual_files(self):
        import tempfile, uuid, json, importlib.util, contextlib, io
        from agentic.jira_plan_review import validate_review
        b = self.bundle()
        root = Path(tempfile.gettempdir()) / ('awf319-review-' + uuid.uuid4().hex)
        root.mkdir()
        p, spec, config, existing = b['checker_inputs']
        values = dict(proposal=canonical_bytes(p), spec=spec, config=canonical_bytes(config),
                      existing=canonical_bytes(existing), plan=b['plan_raw'], mechanical=b['mechanical_raw'])
        for key, raw in values.items():
            (root / b['record']['inputs'][key]).write_bytes(raw)
        (root / 'review.json').write_bytes(canonical_bytes(b['record']))
        self.assertEqual(0, validate_review(root, 'review.json')[1])
        module_spec = importlib.util.spec_from_file_location('review_checker',
            Path(__file__).resolve().parents[1] / 'scripts/check_jira_plan.py')
        checker = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(checker)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(0, checker.main(['--root', str(root), '--review', 'review.json']))
        self.assertFalse(json.loads(out.getvalue())['execution_authority'])
        (root / 'plan.json').write_bytes(b'{}')
        self.assertEqual(2, validate_review(root, 'review.json')[1])
        (root / 'plan.json').write_bytes(b['plan_raw'])
        (root / 'mechanical.json').write_bytes(b'{}')
        self.assertEqual(2, validate_review(root, 'review.json')[1])
        (root / 'mechanical.json').write_bytes(b['mechanical_raw'])
        for severity, mark in [('MINOR', 10), ('MAJOR', 9), ('BLOCKER', 8)]:
            b['record']['findings'] = [ReviewTests().finding(severity) | {'seed_id': None}]
            b['record']['marks'][0]['mark'] = mark
            (root / 'review.json').write_bytes(canonical_bytes(b['record']))
            self.assertEqual(2, validate_review(root, 'review.json')[1])



    def test_mechanical_finding_cannot_disappear_after_checker_recovers(self):
        a = self.bundle()
        p, spec, config, existing = a['checker_inputs']
        import json
        plan = json.loads(a['plan_raw'])
        plan['tickets'][0]['due_date'] = '2027-01-01'
        report = check_plan(p, spec, config, plan, existing)
        a.update(plan_raw=canonical_bytes(plan), mechanical_raw=canonical_bytes(report))
        a['record'].update(plan_sha256=digest(plan), mechanical_sha256=digest(report))
        a['record']['findings'] = [dict(id=f'JF-{i:03}', criterion_id=k, seed_id=k,
            severity='MAJOR', status='OPEN', evidence='checker: ' + k,
            description='Incorrect mechanical field', resolution=None)
            for i, (k, v) in enumerate(report['checks'].items(), 1) if v['status'] != 'PASS']
        for mark in a['record']['marks']:
            if any(f['criterion_id'] == mark['criterion_id'] for f in a['record']['findings']):
                mark['mark'] = 7
        b = self.bundle(2, a)
        with self.assertRaises(ReviewError):
            self.run_bundle(b, [a])
        b['record']['findings'] = copy.deepcopy(a['record']['findings'])
        for f in b['record']['findings']:
            f.update(status='FIXED', resolution=dict(kind='PLAN_CHANGE', actor='writer',
                reason='dates recomputed', evidence='new plan', owner_decision=None,
                plan_sha256=b['record']['plan_sha256']))
        self.assertEqual('PASS', self.run_bundle(b, [a])['gate'])
        b['record']['marks'][0]['mark'] = 10
        self.assertEqual('PASS' if not any(f['criterion_id'] == 'J-01' for f in b['record']['findings'])
                         else 'FAIL', self.run_bundle(b, [a])['gate'])


    def test_reviewer_exempt_marks_and_round_probes(self):
        for score, count in [(0, 1), (5, 2)]:
            r = record()
            for index in range(count):
                f = ReviewTests().finding(status='OWNER_ACCEPTED')
                f.update(id=f'JF-{index + 1:03}', criterion_id=f'J-{index + 1:02}',
                         resolution={'actor': 'owner', 'reason': 'bounded risk', 'evidence': 'decision'})
                r['findings'].append(f)
                r['marks'][index]['mark'] = score
            self.assertEqual('PASS', evaluate_review(r)['gate'])
        r = record()
        r['round'] = 3
        self.assertEqual('OWNER_REVIEW', evaluate_review(r)['next_action'])
        r['round'] = 0
        with self.assertRaises(ReviewError):
            evaluate_review(r)
        r = record()
        f = ReviewTests().finding('MINOR')
        f['criterion_id'] = 'BOUNDARY'
        r['findings'] = [f]
        self.assertEqual('PASS', evaluate_review(r)['gate'])


if __name__ == '__main__':
    unittest.main()
