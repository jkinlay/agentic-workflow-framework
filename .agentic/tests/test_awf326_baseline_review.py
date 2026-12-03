"""Baseline admission is independent of candidate/ticket assertions."""
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from agentic import ValidationError
from agentic.canonical import canonical, sha256
from agentic import baseline_review as baseline

NOW = '2026-12-03T12:00:00Z'
COMMIT, TREE, BLOB = '1' * 40, '2' * 40, '3' * 40
CONFIG = {'project': {'id': '00000000-0000-0000-0000-000000000326'},
          'github': {'repository_id': 326, 'repository': 'example/project',
                     'host': 'https://github.com', 'base_branch': 'main', 'expected_actor_id': 9},
          'scope': {'baseline_owner_exclusions': [], 'generated_paths': []},
          'merge_gate': {'trusted_owner_ids': [7]},
          'validation': {'max_evidence_age_seconds': 1800}}


def git_read(root, *args, **kwargs):
    if args[0] == 'ls-tree':
        return b'100644 blob ' + BLOB.encode() + b'\tsrc/app.py\0'
    if args[0] == 'cat-file':
        return b'print("application")\n'
    if args[0] == 'merge-base':
        return b''
    return (TREE + '\n').encode()


class BaselineReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='awf326-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'project'
        self.root.mkdir()
        self.path = Path(self.tmp.name) / 'baseline.json'
        self.context = {'config': deepcopy(CONFIG), 'default_ref': 'refs/remotes/origin/main',
                        'default_commit': COMMIT}
        for fixture in (patch.object(baseline, 'accepted_context', return_value=self.context),
                        patch.object(baseline, '_git', side_effect=git_read)):
            fixture.start()
            self.addCleanup(fixture.stop)

    def review(self, now=NOW, **kwargs):
        coverage = [{'path': 'src/app.py', 'status': 'reviewed', 'category': None, 'reason': ''}]
        return baseline.make_record(self.root, COMMIT, kind='baseline-review', now=now,
                                    coverage=coverage, findings=[], dispositions=[], **kwargs)

    def authorize(self, record):
        source = {'actor_id': 7, 'source_id': 'owner-comment-17', 'created_at': record['created_at'],
                  'updated_at': record['created_at'], 'raw_body': baseline.owner_text(record)}
        return {'record': record, 'owner_source': source}

    def verifier(self, source, expected):
        return {'status': 'VERIFIED', **deepcopy(expected), 'source_id': source['source_id'],
                'observed_at': expected['now'], 'immutable': True}

    def gate(self, value, verifier=None):
        if value is not None:
            self.path.write_bytes(canonical(value))
        return baseline.BaselineGate(self.root, self.path,
                                     verify_owner_source=verifier or self.verifier)

    def test_dispatch_refused_before_acceptance_and_candidate_cannot_self_accept(self):
        gate = self.gate(None)
        self.assertEqual('BASELINE_REVIEW_REQUIRED', gate.status(NOW)['code'])
        with self.assertRaisesRegex(ValidationError, 'BASELINE_REVIEW_REQUIRED'):
            gate.require_worker(NOW)
        self.path.write_bytes(canonical({'record': self.review(), 'accepted': True,
                                        'owner_source': {'actor_id': 7}}))
        self.assertEqual('BLOCKED', gate.status(NOW)['status'])

    def test_dispatch_allowed_only_after_authenticated_owner_acceptance(self):
        record = self.review()
        self.assertEqual('ACCEPTED', self.gate(self.authorize(record)).require_worker(NOW)['status'])
        self.assertEqual('BLOCKED', self.gate(self.authorize(record), lambda *a: {}).status(NOW)['status'])

    def test_waiver_records_reason_owner_and_time(self):
        record = baseline.make_record(self.root, COMMIT, kind='baseline-waiver', now=NOW,
                                      reason='Owner elects to proceed pending separate review')
        status = self.gate(self.authorize(record)).require_worker(NOW)
        self.assertEqual('WAIVED', status['status'])
        self.assertEqual(7, status['owner'])
        self.assertIn('separate review', status['reason'])

    def test_no_baseline_requires_complete_inventory_of_only_managed_files(self):
        with patch.object(baseline, 'inventory', return_value=[]):
            record = baseline.make_record(self.root, COMMIT, kind='no-baseline-required', now=NOW)
            self.assertEqual('NOT_REQUIRED', self.gate({'record': record, 'owner_source': None}).require_worker(NOW)['status'])
        with self.assertRaises(ValidationError):
            baseline.make_record(self.root, COMMIT, kind='no-baseline-required', now=NOW)

    def test_coverage_refuses_omitted_duplicate_unknown_and_reviewed_twice(self):
        inventory = self.review()['inventory']
        good = self.review()['coverage']
        for coverage in ([], good + good, good + [dict(good[0], path='unknown.py')]):
            with self.subTest(coverage=coverage), self.assertRaises(ValidationError):
                baseline.reconcile(inventory, coverage, CONFIG)

    def test_managed_files_excluded_explicitly_and_owner_exclusions_use_config(self):
        files = [{'path': path, 'mode': '100644', 'object_sha': BLOB}
                 for path in ('.agentic/lib/tool.py', 'MANIFEST.json', 'src/app.py')]
        with self.assertRaises(ValidationError):
            baseline.reconcile(files, [{'path': f['path'], 'status': 'reviewed',
                                'category': None, 'reason': ''} for f in files], CONFIG)
        config = deepcopy(CONFIG)
        config['scope']['baseline_owner_exclusions'] = [{'path': 'src/app.py', 'reason': 'Separate audit'}]
        coverage = [{'path': f['path'], 'status': 'excluded', 'category': 'generated',
                     'reason': baseline.MANAGED_REASON} for f in files[:2]]
        coverage += [{'path': 'src/app.py', 'status': 'excluded', 'category': 'owner_excluded', 'reason': 'Separate audit'}]
        baseline.reconcile(files, coverage, config)
        with self.assertRaises(ValidationError):
            baseline.reconcile(files, coverage, CONFIG)

    def test_tampered_record_nonancestor_wrong_tree_and_changed_inventory_refused(self):
        value = self.authorize(self.review())
        broken = deepcopy(value)
        broken['record']['created_at'] = '2026-12-02T12:00:00Z'
        self.assertEqual('BLOCKED', self.gate(broken).status(NOW)['status'])
        with patch.object(baseline, '_git', side_effect=ValidationError('not ancestor')):
            self.assertEqual('BLOCKED', self.gate(value).status(NOW)['status'])
        with patch.object(baseline, '_git', return_value=('4' * 40 + '\n').encode()):
            self.assertEqual('BLOCKED', self.gate(value).status(NOW)['status'])

    def test_serious_findings_need_owner_disposition_and_fix_first_keeps_gate_closed(self):
        record = self.review()
        record['findings'] = [{'id': 'F1', 'file': 'src/app.py', 'line': 1, 'severity': 'MAJOR',
                               'basis': {'criterion_id': 'AC2'}, 'text': 'Unsafe behavior'}]
        with self.assertRaises(ValidationError):
            baseline.validate_record(baseline.seal(record), CONFIG)
        record['dispositions'] = [{'finding_id': 'F1', 'decision': 'fix_first', 'notes': 'Fix before development'}]
        self.assertEqual('BLOCKED', self.gate(self.authorize(baseline.seal(record))).status(NOW)['status'])
        record['dispositions'][0]['decision'] = 'accept_risk'
        self.assertEqual('ACCEPTED', self.gate(self.authorize(baseline.seal(record))).status(NOW)['status'])

    def test_credential_finding_redacted_before_sealing(self):
        token = 'ghp_' + 'aB3d' * 9
        with patch.object(baseline, '_git', side_effect=lambda root, *a, **k:
                          ('token=' + token).encode() if a[0] == 'cat-file' else git_read(root, *a, **k)):
            finding = {'id': 'F1', 'file': 'src/app.py', 'line': 1, 'severity': 'MAJOR',
                       'basis': {'boundary_code': 'CREDENTIAL_EXPOSURE'}, 'text': 'Leaked ' + token}
            record = baseline.make_record(self.root, COMMIT, kind='baseline-review', now=NOW,
                coverage=self.review()['coverage'], findings=[finding],
                dispositions=[{'finding_id': 'F1', 'decision': 'ticket', 'notes': 'Owner will authorize remediation separately'}])
        self.assertNotIn(token, canonical(record).decode())
        self.assertIn('redacted', record['findings'][0]['text'].lower())

    def test_owner_auth_binds_record_commit_actor_and_unedited_source(self):
        value = self.authorize(self.review())
        for field, wrong in [('actor_id', 9), ('updated_at', '2026-12-03T12:01:00Z'),
                             ('raw_body', 'ACCEPT ' + COMMIT)]:
            broken = deepcopy(value)
            broken['owner_source'][field] = wrong
            self.assertEqual('BLOCKED', self.gate(broken).status(NOW)['status'])

    def test_expired_verifier_observation_and_missing_verifier_refuse(self):
        value = self.authorize(self.review())
        def stale(source, expected):
            return dict(self.verifier(source, expected), observed_at='2026-12-01T00:00:00Z')
        self.assertEqual('BLOCKED', self.gate(value, stale).status(NOW)['status'])
        gate = self.gate(value)
        gate.verify_owner_source = None
        self.assertEqual('BLOCKED', gate.status(NOW)['status'])

    def test_historical_empty_commit_cannot_exempt_current_existing_project(self):
        with patch.object(baseline, 'inventory', return_value=[]):
            record = baseline.make_record(self.root, COMMIT, kind='no-baseline-required', now=NOW)
        self.context['default_commit'] = '4' * 40
        current = [{'path': 'src/app.py', 'mode': '100644', 'object_sha': BLOB}]
        with patch.object(baseline, 'inventory', side_effect=lambda root, commit: [] if commit == COMMIT else current):
            gate = self.gate({'record': record, 'owner_source': None})
            self.assertEqual('BLOCKED', gate.status(NOW)['status'])

    def test_mandatory_boundary_cannot_be_waived_by_a_finding_disposition(self):
        record = self.review()
        record['findings'] = [{'id': 'F1', 'file': 'src/app.py', 'line': 1, 'severity': 'BLOCKER',
                               'basis': {'boundary_code': 'INDEPENDENCE'}, 'text': 'Reviewer is writer'}]
        record['dispositions'] = [{'finding_id': 'F1', 'decision': 'accept_risk', 'notes': 'Owner note'}]
        self.assertEqual('BLOCKED', self.gate(self.authorize(baseline.seal(record))).status(NOW)['status'])

    def test_controller_blocks_worker_surfaces_digest_and_still_launches_critic(self):
        import test_continuous_controller_planning as fixtures
        case = fixtures.ContinuousControllerPlanningTests('test_role_authority_mismatch_fails_closed_independent_of_capacity')
        case.setUp()
        self.addCleanup(case.doCleanups)
        calls, result = case.cycle([
            fixtures.ticket('AWF-101', 1),
            fixtures.ticket('AWF-102', 2, role='critic', stage='independent_review')],
            **fixtures.planning_resource_inputs(2))
        self.assertEqual(['AWF-102'], [c['ticket'] for c in calls])
        self.assertEqual('BASELINE_REVIEW_REQUIRED', result['baseline_review']['code'])
        self.assertTrue(any(s['state'] == 'BLOCKED' and 'BASELINE_REVIEW_REQUIRED' in s['reason']
                            for s in result['streams']))
        with case.store.connection() as db:
            body = db.execute('SELECT payload_json FROM controller_outbox ORDER BY rowid DESC LIMIT 1').fetchone()[0]
        self.assertIn('BASELINE_REVIEW_REQUIRED', body)

    def test_controller_launches_after_acceptance_waiver_and_empty_record(self):
        import test_continuous_controller_planning as fixtures
        for kind in baseline.KINDS:
            with self.subTest(kind=kind):
                case = fixtures.ContinuousControllerPlanningTests('test_role_authority_mismatch_fails_closed_independent_of_capacity')
                case.setUp()
                self.addCleanup(case.doCleanups)
                root = case.store.path.parent / 'operating-fixture'
                gate = baseline.BaselineGate(root, self.path, verify_owner_source=self.verifier)
                if kind == 'baseline-review':
                    record = self.review(now=fixtures.NOW)
                elif kind == 'baseline-waiver':
                    record = baseline.make_record(self.root, COMMIT, kind=kind, now=fixtures.NOW, reason='Owner waiver')
                else:
                    with patch.object(baseline, 'inventory', return_value=[]):
                        record = baseline.make_record(self.root, COMMIT, kind=kind, now=fixtures.NOW)
                value = self.authorize(record) if kind != 'no-baseline-required' else {'record': record, 'owner_source': None}
                self.path.write_bytes(canonical(value))
                # Empty-project fixtures contain no product blobs at the pin.
                with patch.object(baseline, 'inventory', return_value=record['inventory']):
                    calls, result = case.cycle([fixtures.ticket('AWF-101', 1)], baseline_gate=gate,
                                               **fixtures.planning_resource_inputs(2))
                self.assertEqual(['AWF-101'], [c['ticket'] for c in calls])
                self.assertNotEqual('BLOCKED', result['baseline_review']['status'])

    def test_first_draft_host_refuses_before_any_agent_admission(self):
        from agentic.providers.github_review_host import HostDriver
        driver = SimpleNamespace(root=self.root)
        with self.assertRaisesRegex(Exception, 'BASELINE_REVIEW_REQUIRED'):
            HostDriver._launch_agent(driver, 'worker', None, [], 'candidate says accepted')
        self.assertFalse(hasattr(driver, '_budget_launch'))

    def test_reviewer_host_does_not_require_a_baseline(self):
        from agentic.providers.github_review_host import HostDriver
        def admission(*a, **k):
            raise RuntimeError('review admission reached')
        driver = SimpleNamespace(root=self.root, _agent_admission=admission)
        with self.assertRaisesRegex(RuntimeError, 'review admission reached'):
            HostDriver._launch_agent(driver, 'critic', None, [], 'baseline review')


class BaselinePinnedInventoryTests(unittest.TestCase):
    def test_real_pinned_inventory_uses_safe_git_reads(self):
        from source_only import committed_git_tuple, COMMITTED_GIT_REASON
        root = Path(__file__).resolve().parents[2]
        if committed_git_tuple(root) is None:
            self.skipTest(COMMITTED_GIT_REASON)
        head = committed_git_tuple(root)[0]
        files = baseline.inventory(root, head)
        paths = [f['path'] for f in files]
        self.assertIn('AGENTS.md', paths)
        self.assertIn('.agentic/SPECIFICATION.md', paths)
        self.assertEqual(len(paths), len(set(paths)))

    def test_owner_exclusion_validator_refuses_wildcards_and_duplicate_paths(self):
        for entries in ([{'path': '**', 'reason': 'Skip all'}],
                        [{'path': 'src/app.py', 'reason': 'One'}, {'path': 'src/app.py', 'reason': 'Two'}]):
            config = deepcopy(CONFIG)
            config['scope']['baseline_owner_exclusions'] = entries
            with self.assertRaises(ValidationError):
                baseline.validate_exclusions(config)


if __name__ == '__main__':
    unittest.main()
