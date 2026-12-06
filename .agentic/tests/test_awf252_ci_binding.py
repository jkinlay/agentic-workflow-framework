"""Second-look regressions: canonical CI binding and production admission."""
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic import ValidationError
from agentic import authorization
from agentic.canonical import canonical, load, sha256
from agentic.gates import expected_binding
from agentic.lifecycle import definition, review_round_transition, transition
from agentic.policy import policy_hash
from agentic.providers.github_review_host import HostDriver

NOW = '2026-09-09T12:00:00Z'


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.config = load(ROOT / '.agentic/examples/PROJECT_CONFIG.yaml')
        self.bundle = load(ROOT / '.agentic/examples/evidence-bundle.json')
        self.bundle['contract']['policy_hash'] = policy_hash(self.config, definition())
        self.binding = expected_binding(self.config, definition(), self.bundle)
        for record in [self.bundle['worker'], self.bundle['ci'], *self.bundle['runs']]:
            record['binding'] = deepcopy(self.binding)
        self.context = dict(config=self.config, bundle=self.bundle, now=NOW)

    def changed_round(self, field, value):
        candidate = dict(self.bundle['candidate'], **{field: value})
        other = expected_binding(self.config, definition(), dict(self.bundle, candidate=candidate))
        with self.assertRaisesRegex(ValidationError, 'CI'):
            review_round_transition(3, 1, expected_candidate_binding=other, ci_context=self.context)

    def test_changed_head_refuses_round(self):
        self.changed_round('head_sha', '1' * 40)

    def test_changed_tree_refuses_round(self):
        self.changed_round('head_tree_sha', '1' * 40)

    def test_changed_base_refuses_round(self):
        self.changed_round('target_base_sha', '1' * 40)

    def test_changed_repository_refuses_round(self):
        self.changed_round('repository_id', 9001)

    def test_changed_pr_refuses_round(self):
        self.changed_round('pr_number', 9001)

    def test_transition_checks_supplied_canonical_binding(self):
        candidate = dict(self.bundle['candidate'], head_tree_sha='1' * 40)
        other = expected_binding(self.config, definition(), dict(self.bundle, candidate=candidate))
        facts = dict(head_sha=candidate['head_sha'], candidate_binding=other,
                     ci_context=self.context, worker_result_valid=True,
                     validation_current=True, new_head_registered=True)
        with self.assertRaisesRegex(ValidationError, 'CI'):
            transition('AMENDING', 'AMENDMENT_COMPLETED', facts)

    def test_overcap_context_cannot_select_another_candidate(self):
        other = dict(self.bundle['candidate'], head_sha='1' * 40)
        context = dict(config=self.config, candidate=other, approvals=[], runs={},
                       trusted_posting_collectors={})
        with self.assertRaisesRegex(ValidationError, 'CI'):
            review_round_transition(3, 1, ci_context=self.context,
                                    overcap_approval_context=context)

    def batch(self, context=None, log=None):
        candidate = deepcopy(self.bundle['candidate'])
        generation = dict(generation_id='fixture', provider_identity={})
        record = dict(decision='AUTHORIZED', actor_id=101)
        with patch.object(authorization, 'verify_batch_authorization', return_value=record), \
                patch.object(authorization, '_authorization_owner_policy', return_value={}), \
                patch.object(authorization, '_retained_authorization_policy'), \
                patch('agentic.merge_train._registered_observation',
                      return_value=({'candidate': candidate, 'draft': False}, {}, {})):
            mutated = []
            kwargs = {} if context is None else dict(ci_context=context)
            result = authorization.batch_mark_ready(
                {'action': 'MARK_READY'}, 'fixture', generation, candidate, self.config,
                observer_id='fixture', observer_registry={}, now=NOW,
                log_record=log or (lambda record: None), mark_ready=mutated.append, **kwargs)
        return result, mutated

    def test_batch_cannot_mutate_without_ci(self):
        result, mutated = self.batch()
        self.assertEqual('REFUSED', result['decision'])
        self.assertEqual([], mutated)
        self.assertIn('CI', result['reason'])

    def test_batch_reuses_green_admission_and_refuses_every_non_green(self):
        result, mutated = self.batch(self.context)
        self.assertEqual('READY_FOR_CRITIC', result['status'])
        self.assertEqual(1, len(mutated))
        for conclusion in ('pending', 'queued', 'cancelled', 'skipped', 'failure'):
            with self.subTest(conclusion=conclusion):
                self.bundle['ci']['checks'][0]['conclusion'] = conclusion
                result, mutated = self.batch(self.context)
                self.assertEqual('REFUSED', result['decision'])
                self.assertEqual([], mutated)

    def test_batch_rechecks_after_logging_callback(self):
        def log(record):
            if record['decision'] == 'AUTHORIZED':
                self.bundle['ci']['checks'][0]['conclusion'] = 'pending'
        with self.assertRaisesRegex(ValidationError, 'CI'):
            self.batch(self.context, log)


class HostObservationTests(unittest.TestCase):
    setUp = BindingTests.setUp

    def host(self, directory):
        from test_review_loop import HostTests
        fixture = HostTests(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        driver = HostDriver(deepcopy(fixture.value), fixture.base / 'runtime')
        (driver.root / '.agentic').mkdir()
        (driver.root / '.agentic/PROJECT_CONFIG.yaml').write_bytes(canonical(self.config))
        candidate = self.bundle['candidate']
        current = dict(repository_id=candidate['repository_id'], pr=candidate['pr_number'],
                       head=candidate['head_sha'], base=candidate['target_base_sha'],
                       head_ref='codex/test', base_ref=candidate['target_base_branch'])
        check = self.bundle['ci']['checks'][0]
        check['check_id'] = '11'
        raw = canonical(self.context)
        path = driver.state / 'review-ci.json'
        path.write_bytes(raw)
        driver.c.update(repository=candidate['repository'], repository_id=candidate['repository_id'],
                        pr=candidate['pr_number'], review_ci_context_path=str(path),
                        review_ci_producers={role: [self.bundle[name]['producer_id']]
                                             for role, name in (('collector', 'ci'), ('worker', 'worker'))},
                        required_checks=[dict(
                            name=check['name'], app_id=check['app_id'],
                            workflow_path=check['workflow_path'], workflow_sha256=sha256(b'workflow\n'))])
        driver.snapshot = lambda: deepcopy(current)
        driver.git = lambda *args, **kwargs: b'workflow\n'
        live = dict(id=11, name=check['name'], app={'id': check['app_id']},
                    head_sha=current['head'], status='completed', conclusion='success',
                    completed_at=NOW, details_url=f'https://github.com/{candidate["repository"]}/actions/runs/10',
                    output={'text': canonical(dict(version=1,
                        tested_commit_sha=candidate['tested_merge_sha'],
                        tests_executed=check['tests_executed'])).decode('utf-8')})
        run = dict(head_sha=current['head'], path=check['workflow_path'],
                   repository={'id': candidate['repository_id']}, event='pull_request',
                   run_attempt=1)
        calls = []
        def api(suffix, **kwargs):
            calls.append(suffix)
            if suffix.startswith('commits/'):
                return dict(total_count=1, check_runs=[deepcopy(live)])
            if suffix == 'actions/runs/10':
                return deepcopy(run)
            if suffix == f'pulls/{current["pr"]}':
                return dict(merge_commit_sha=candidate['tested_merge_sha'])
            if suffix == f'git/commits/{current["head"]}':
                return dict(tree={'sha': candidate['head_tree_sha']})
            if suffix == f'git/commits/{candidate["tested_merge_sha"]}':
                return dict(tree={'sha': candidate['integration_tree_sha']},
                            parents=[{'sha': current['base']}, {'sha': current['head']}])
            raise AssertionError(suffix)
        driver.api = api
        return driver, current, live, calls

    def test_production_observes_green_with_existing_provider_fake(self):
        from agentic.ci_review import status
        with tempfile.TemporaryDirectory() as directory:
            driver, current, live, calls = self.host(directory)
            with patch('agentic.canonical.now_text', return_value=NOW):
                context = driver.observe_review_ci(current)
            self.assertEqual('PASS', status(context)['status'])
            self.assertTrue(any(call.startswith('commits/') for call in calls))
            self.assertIn('actions/runs/10', calls)
            self.assertEqual(self.binding, context['bundle']['ci']['binding'])

    def test_production_rejects_changed_live_check_and_truncated_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            driver, current, live, calls = self.host(directory)
            live['conclusion'] = 'failure'
            with patch('agentic.canonical.now_text', return_value=NOW):
                with self.assertRaisesRegex(ValidationError, 'CI'):
                    driver.observe_review_ci(current)
            driver.api = lambda *args, **kwargs: dict(total_count=101, check_runs=[])
            with self.assertRaisesRegex(ValidationError, 'CI'):
                driver.observe_review_ci(current)

    def test_production_missing_or_changed_retained_bytes_refuse(self):
        with tempfile.TemporaryDirectory() as directory:
            driver, current, _, _ = self.host(directory)
            Path(driver.c['review_ci_context_path']).write_bytes(b'{}')
            with self.assertRaisesRegex(ValidationError, 'CI'):
                driver.observe_review_ci(current)

    def test_direct_production_review_cannot_bypass_admission(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as directory:
            driver, current, _, _ = self.host(directory)
            self.bundle['ci']['checks'][0]['conclusion'] = 'pending'
            driver.observe_review_ci = lambda observed: self.context
            driver._ordinary_provenance_observation = lambda: dict(current)
            driver.validate_local_provenance = lambda *args, **kwargs: None
            driver.agent = Mock(side_effect=AssertionError('Critic launched before green CI'))
            with self.assertRaisesRegex(ValidationError, 'CI'):
                driver.review(current, [], 'd5c19b56-dd65-4b91-8d98-6bbf61e36eb8', ['src/a.py'])
            driver.agent.assert_not_called()


if __name__ == '__main__':
    unittest.main()
