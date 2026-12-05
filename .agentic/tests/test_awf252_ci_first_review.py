"""CI-first admission uses the final gate's exact-candidate CI evaluation."""
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic import ValidationError
from agentic.canonical import load
from agentic.lifecycle import definition, transition, review_round_transition
from agentic.policy import policy_hash
from agentic.gates import expected_binding
from agentic.store import Store

NOW = '2026-09-09T12:00:00Z'


class CIFirstReviewTests(unittest.TestCase):
    def setUp(self):
        self.config = load(ROOT / '.agentic/examples/PROJECT_CONFIG.yaml')
        self.bundle = load(ROOT / '.agentic/examples/evidence-bundle.json')
        self.bundle['contract']['policy_hash'] = policy_hash(self.config, definition())
        binding = expected_binding(self.config, definition(), self.bundle)
        for name in ('worker', 'ci'):
            self.bundle[name]['binding'] = deepcopy(binding)
        for run in self.bundle['runs']:
            run['binding'] = deepcopy(binding)
        self.context = dict(config=self.config, bundle=self.bundle, now=NOW)
        self.facts = dict(worker_result_valid=True, validation_current=True,
                          new_head_registered=True, ci_context=self.context,
                          head_sha=self.bundle['candidate']['head_sha'])

    def status(self):
        from agentic.ci_review import status
        return status(self.context)

    def test_no_boolean_or_absent_evidence_bypasses_admission(self):
        facts = {k: v for k, v in self.facts.items() if k != 'ci_context'}
        facts['ci_green'] = True
        with self.assertRaisesRegex(ValidationError, 'CI'):
            transition('AMENDING', 'AMENDMENT_COMPLETED', facts)

    def test_every_non_success_required_check_refuses_both_review_entries(self):
        for conclusion in ('pending', 'queued', 'cancelled', 'skipped', 'failure', 'neutral'):
            with self.subTest(conclusion=conclusion):
                self.bundle['ci']['checks'][0]['conclusion'] = conclusion
                with self.assertRaisesRegex(ValidationError, 'CI'):
                    transition('AMENDING', 'AMENDMENT_COMPLETED', self.facts)
                facts = dict(self.facts, validation_current=True, requirements_current=True,
                             ready_authorization_current=True, draft_cleared=True)
                with patch('agentic.lifecycle._require_ready_authorization'):
                    with self.assertRaisesRegex(ValidationError, 'CI'):
                        transition('PR_DRAFT', 'PR_READY', facts)

    def test_green_with_parity_admits(self):
        self.assertEqual('PASS', self.status()['status'])
        self.assertEqual('READY_FOR_CRITIC', transition('AMENDING', 'AMENDMENT_COMPLETED', self.facts))

    def test_test_count_parity_and_minimum_remain_mandatory(self):
        self.bundle['ci']['checks'][0]['tests_executed'] += 1
        self.assertNotEqual('PASS', self.status()['status'])
        with self.assertRaisesRegex(ValidationError, 'CI'):
            transition('AMENDING', 'AMENDMENT_COMPLETED', self.facts)

    def test_required_aggregate_and_missing_check_are_not_optional(self):
        required = deepcopy(self.config['validation']['required_ci_checks'][0])
        required['name'] = 'ci-required'
        self.config['validation']['required_ci_checks'].append(required)
        self.rebind()
        result = self.status()
        self.assertEqual(1, result['pending'])
        self.assertNotEqual('PASS', result['status'])

    def rebind(self):
        self.bundle['contract']['policy_hash'] = policy_hash(self.config, definition())
        binding = expected_binding(self.config, definition(), self.bundle)
        for item in [self.bundle['worker'], self.bundle['ci'], *self.bundle['runs']]:
            item['binding'] = deepcopy(binding)

    def test_head_change_voids_green_and_cannot_shortcut_to_review(self):
        self.bundle['candidate']['head_sha'] = 'e' * 40
        with self.assertRaisesRegex(ValidationError, 'CI'):
            transition('AMENDING', 'AMENDMENT_COMPLETED', self.facts)
        facts = dict(external_event_recorded=True, prior_evidence_invalidated=True)
        self.assertEqual('PR_DRAFT', transition('READY_FOR_CRITIC', 'HEAD_CHANGED', facts))

    def test_wrong_commit_tree_app_pin_and_old_evidence_refuse(self):
        original = deepcopy(self.bundle['ci']['checks'][0])
        for field, value in (('tested_commit_sha', 'e' * 40), ('tested_tree_sha', 'f' * 40),
                             ('app_id', 99999), ('workflow_sha', 'e' * 40),
                             ('completed_at', '2026-09-08T12:00:00Z')):
            with self.subTest(field=field):
                self.bundle['ci']['checks'][0] = dict(original, **{field: value})
                self.assertNotEqual('PASS', self.status()['status'])

    def test_unregistered_collector_and_incomplete_retrieval_refuse(self):
        self.bundle['ci']['retrieval_complete'] = False
        self.assertNotEqual('PASS', self.status()['status'])
        self.bundle['ci']['retrieval_complete'] = True
        self.bundle['ci']['producer_id'] = 'unregistered'
        with self.assertRaisesRegex(ValidationError, 'CI'):
            self.status()

    def test_status_has_exact_head_and_honest_counts(self):
        self.bundle['ci']['checks'][0]['conclusion'] = 'queued'
        result = self.status()
        self.assertEqual(self.bundle['candidate']['head_sha'], result['head_sha'])
        self.assertEqual(('PENDING', 0, 0, 1),
                         (result['status'], result['passed'], result['failed'], result['pending']))

    def test_no_round_admitted_before_green(self):
        self.bundle['ci']['checks'][0]['conclusion'] = 'pending'
        with self.assertRaisesRegex(ValidationError, 'CI'):
            review_round_transition(3, 1, ci_context=self.context)
        self.assertEqual([], self.bundle.get('started_rounds', []))

    def test_restart_retains_observation_and_head_invalidation(self):
        self.bundle['ci']['checks'][0]['conclusion'] = 'pending'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'controller.sqlite3'
            store = Store(path, self.config['project']['id'])
            store.record_ci_observation(self.bundle['snapshot']['issue_id'], self.context)
            reopened = Store(path, self.config['project']['id'])
            self.assertEqual(self.status(), reopened.ci_status(self.bundle['snapshot']['issue_id'], self.context))
            changed = deepcopy(self.context)
            changed['bundle']['candidate']['head_sha'] = 'e' * 40
            self.assertEqual('UNOBSERVED', reopened.ci_status(self.bundle['snapshot']['issue_id'], changed)['status'])

    def test_digest_uses_required_counts_and_rejects_stale_gate_label(self):
        from agentic.digest import render
        self.bundle['ci']['checks'][0]['conclusion'] = 'pending'
        state = dict(ticket='AWF-252', awf_state='PR_DRAFT', head_sha=self.facts['head_sha'])
        text = render(state, ci_context=self.context)
        self.assertIn('passed=0 failed=0 pending=1', text)
        self.assertIn('PENDING', text)
        self.assertNotIn('CI: PASS', text)

    def test_loop_does_not_charge_or_launch_before_green(self):
        from agentic.review_loop import LoopStore, enroll, tick
        candidate = self.bundle['candidate']
        current = dict(repository_id=candidate['repository_id'], pr=candidate['pr_number'],
                       head=candidate['head_sha'], base=candidate['target_base_sha'],
                       head_ref='codex/ci-first', base_ref=candidate['target_base_branch'])
        config = dict(key='fixture:252', repository='fixture/project', config_hash='f' * 64,
                      max_amendment_cycles=3, max_ci_wait_ticks=20, max_agent_runs=12)
        context = self.context
        class Driver:
            def snapshot(self):
                return deepcopy(current)
            def observe_review_ci(self, observed):
                self_observed = deepcopy(context)
                return self_observed
            def files(self, observed):
                return ['src/example.py']
            def review(self, *args):
                raise AssertionError('A review must not launch before green CI')
        with tempfile.TemporaryDirectory() as directory:
            store = LoopStore(directory)
            try:
                enroll(store, config, current)
                for conclusion in ('pending', 'queued', 'failure', 'cancelled', 'skipped'):
                    with self.subTest(conclusion=conclusion):
                        self.bundle['ci']['checks'][0]['conclusion'] = conclusion
                        state = tick(store, config, Driver())
                        self.assertEqual('REVIEW', state['phase'])
                        self.assertEqual((0, 0, []), (state['cycles'], state['agent_runs'], state['history']))
                        self.assertNotEqual('PASS', state['ci_observation']['status'])
                store.close()
                store = LoopStore(directory)
                retained = store.get(config['key'])
                self.assertEqual('FAILED', retained['ci_observation']['status'])
                self.assertEqual(0, retained['agent_runs'])
            finally:
                store.close()

    def test_green_aggregate_and_round_admission(self):
        required = deepcopy(self.config['validation']['required_ci_checks'][0])
        check = deepcopy(self.bundle['ci']['checks'][0])
        required['name'] = check['name'] = 'ci-required'
        self.config['validation']['required_ci_checks'].append(required)
        self.bundle['ci']['checks'].append(check)
        self.rebind()
        self.assertEqual(('PASS', 2, 0, 0), tuple(self.status()[k] for k in ('status', 'passed', 'failed', 'pending')))
        self.assertEqual(1, review_round_transition(3, 1, ci_context=self.context)['round'])

    def test_post_review_pending_replaces_old_green_status(self):
        from agentic.review_loop import LoopStore, enroll, tick
        candidate = self.bundle['candidate']
        current = dict(repository_id=candidate['repository_id'], pr=candidate['pr_number'],
                       head=candidate['head_sha'], base=candidate['target_base_sha'],
                       head_ref='codex/ci-first', base_ref=candidate['target_base_branch'])
        config = dict(key='fixture:252', repository='fixture/project', config_hash='f' * 64,
                      max_amendment_cycles=3, max_ci_wait_ticks=20, max_agent_runs=12)
        context = self.context
        class Driver:
            def snapshot(self):
                return deepcopy(current)
            def observe_review_ci(self, observed):
                return deepcopy(context)
        with tempfile.TemporaryDirectory() as directory:
            store = LoopStore(directory)
            try:
                state = enroll(store, config, current)
                state.update(phase='READY_FOR_FINAL_GATE', ci_observation=self.status())
                store.save(state)
                self.bundle['ci']['checks'][0]['conclusion'] = 'queued'
                state = tick(store, config, Driver())
                self.assertEqual('WAIT_CI', state['phase'])
                self.assertEqual(('PENDING', 0, 0, 1), tuple(state['ci_observation'][k]
                                 for k in ('status', 'passed', 'failed', 'pending')))
                self.assertEqual(0, state['agent_runs'])
            finally:
                store.close()

    def test_digest_cannot_display_a_gate_for_another_head(self):
        from agentic.digest import render
        state = dict(ticket='AWF-252', awf_state='PR_DRAFT', head_sha='f' * 40)
        gate = dict(candidate=deepcopy(self.bundle['candidate']),
                    gates={'required_ci': {'result': 'PASS'}},
                    conclusion='READY_FOR_OWNER_AUTHORIZATION')
        body = render(state, gate=gate)
        self.assertNotIn('READY_FOR_OWNER_AUTHORIZATION', body)
        self.assertIn('Gate: no gate yet', body)

    def test_empty_required_checks_never_enable_review(self):
        self.config['validation']['required_ci_checks'] = []
        self.rebind()
        self.assertNotEqual('PASS', self.status()['status'])


if __name__ == '__main__':
    unittest.main()
