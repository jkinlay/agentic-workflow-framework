"""Unavailable CI App identity waits without admitting or charging a review."""
from copy import deepcopy
import tempfile
import unittest

import source_only
from agentic import ValidationError
from agentic.providers.github_review_host import HostDriver
from agentic.review_loop import LoopStore, enroll, tick
from test_review_loop import FakeDriver


class IdentityDriver(FakeDriver):
    def __init__(self):
        super().__init__()
        self.identity_unavailable = True
        self.app = None
        self.collector = HostDriver.__new__(HostDriver)
        self.collector.c = {'required_checks': [{'name': 'test', 'app_id': 1}]}
        self.collector._provider_read = lambda *args, **kwargs: {
            'total_count': 1, 'check_runs': [
                {'name': 'test', 'head_sha': self.current['head'], 'app': self.app}]}

    def observe_review_ci(self, candidate):
        if self.identity_unavailable:
            self.collector._observe_ci_checks(candidate)
        return super().observe_review_ci(candidate)


class IdentityWaitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='awf-ci-identity-')
        self.addCleanup(self.temp.cleanup)
        self.config = dict(key='12:7', repository='fixture/project', config_hash='f'*64,
                           max_amendment_cycles=3, max_ci_wait_ticks=2, max_agent_runs=10)
        self.driver = IdentityDriver()
        self.store = LoopStore(self.temp.name)
        self.addCleanup(lambda: self.store.close())
        enroll(self.store, self.config, self.driver.snapshot())

    def step(self):
        return tick(self.store, self.config, self.driver)

    def assert_no_review(self, state):
        self.assertEqual((0, 0, [], None, None),
                         (state['cycles'], state['agent_runs'], state['history'],
                          state['inflight'], state['last_review']))
        self.assertEqual([], self.driver.calls)

    def test_null_app_waits_without_review_then_pauses_after_restart(self):
        state = self.step()
        self.assertEqual('WAIT_CI', state['phase'])
        self.assertIn('missing/null app identity', state['reason'])
        self.assertIsNone(state['ci_observation'])
        self.assertEqual(1, state['wait_ticks'])
        self.assert_no_review(state)
        self.store.close()
        self.store = LoopStore(self.temp.name)
        self.assertEqual(state, self.store.get(self.config['key']))
        state = self.step()
        self.assertEqual('PAUSED', state['phase'])
        self.assertIn('missing/null app identity', state['reason'])
        self.assertIsNone(state['ci_observation'])
        self.assert_no_review(state)

    def test_missing_or_noninteger_app_never_counts_as_green(self):
        for app in (None, {}, {'id': None}, {'id': '1'}, {'id': True}):
            with self.subTest(app=app):
                self.driver.app = app
                with self.assertRaisesRegex(ValidationError, 'missing/null app identity'):
                    self.driver.collector.ci(self.driver.snapshot())
                self.assertEqual([], self.driver.calls)

    def test_green_recovery_starts_first_review(self):
        self.assertEqual('WAIT_CI', self.step()['phase'])
        self.driver.identity_unavailable = False
        state = self.step()
        self.assertEqual('AMEND', state['phase'])
        self.assertEqual('PASS', state['ci_observation']['status'])
        self.assertEqual((1, 0), (state['agent_runs'], state['cycles']))
        self.assertEqual(1, len(self.driver.calls))

    def test_pending_recovery_still_cannot_start_review(self):
        self.assertEqual('WAIT_CI', self.step()['phase'])
        self.driver.identity_unavailable = False
        self.driver.check = 'WAIT'
        state = self.step()
        self.assertEqual('REVIEW', state['phase'])
        self.assertEqual('PENDING', state['ci_observation']['status'])
        self.assert_no_review(state)

    def test_other_collector_errors_pause_immediately(self):
        def invalid(candidate):
            raise ValidationError('Malformed collector fixture')
        self.driver.observe_review_ci = invalid
        state = self.step()
        self.assertEqual('PAUSED', state['phase'])
        self.assertIn('Malformed collector fixture', state['reason'])
        self.assert_no_review(state)


if __name__ == '__main__':
    unittest.main()
