"""Owner's twelve-criterion, three-round gate."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from agentic.jira_plan_review import evaluate_review, ReviewError


def record():
    return {'format': 'awf-jira-plan-review-1', 'plan_sha256': 'a' * 64,
        'mechanical_sha256': 'b' * 64, 'round': 1,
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


if __name__ == '__main__':
    unittest.main()
