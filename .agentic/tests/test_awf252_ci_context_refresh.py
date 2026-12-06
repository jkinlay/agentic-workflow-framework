"""Per-round CI refresh preserves frozen enrollment and rejects invalid context."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_awf252_ci_binding as fixtures
from agentic import ValidationError
from agentic.canonical import canonical
from agentic.ci_review import status
from agentic.gates import expected_binding
from agentic.lifecycle import definition


class ContextRefreshTests(unittest.TestCase):
    setUp = fixtures.BindingTests.setUp
    host = fixtures.HostObservationTests.host

    def configured(self):
        driver, current, live, calls = self.host(None)
        return driver, current, live, calls

    def write_context(self, driver):
        Path(driver.c['review_ci_context_path']).write_bytes(canonical(self.context))

    def observe(self, driver, current):
        with patch('agentic.canonical.now_text', return_value=fixtures.NOW):
            return driver.observe_review_ci(current)

    def rebind(self):
        binding = expected_binding(self.config, definition(), self.bundle)
        for record in [self.bundle['worker'], self.bundle['ci'], *self.bundle['runs']]:
            record['binding'] = deepcopy(binding)

    def test_path_only_enrollment_accepts_fresh_green(self):
        driver, current, _, _ = self.configured()
        self.assertEqual('PASS', status(self.observe(driver, current))['status'])

    def test_new_head_refresh_keeps_configuration_byte_identical(self):
        driver, current, live, _ = self.configured()
        frozen = canonical(driver.c)
        self.observe(driver, current)
        current['head'] = '8' * 40
        with self.assertRaisesRegex(ValidationError, 'CI_CONTEXT_REFUSED'):
            self.observe(driver, current)
        candidate = self.bundle['candidate']
        candidate.update(head_sha=current['head'], tested_merge_sha='9' * 40)
        self.bundle['ci']['checks'][0]['tested_commit_sha'] = candidate['tested_merge_sha']
        self.rebind()
        live['head_sha'] = current['head']
        live['output']['text'] = canonical(dict(version=1,
            tested_commit_sha=candidate['tested_merge_sha'],
            tests_executed=self.bundle['ci']['checks'][0]['tests_executed'])).decode('utf-8')
        api = driver.api
        def next_round(suffix, **kwargs):
            result = api(suffix, **kwargs)
            if suffix == 'actions/runs/10':
                result['head_sha'] = current['head']
            return result
        driver.api = next_round
        self.write_context(driver)
        self.assertEqual('PASS', status(self.observe(driver, current))['status'])
        self.assertEqual(frozen, canonical(driver.c))

    def test_foreign_head_is_coded_refusal(self):
        driver, current, _, _ = self.configured()
        self.bundle['candidate']['head_sha'] = '8' * 40
        self.rebind()
        self.write_context(driver)
        with self.assertRaisesRegex(ValidationError, 'CI_CONTEXT_REFUSED'):
            self.observe(driver, current)

    def test_stale_producer_is_coded_refusal(self):
        driver, current, _, _ = self.configured()
        self.bundle['ci']['created_at'] = '2026-09-08T12:00:00Z'
        self.write_context(driver)
        with self.assertRaisesRegex(ValidationError, 'CI_CONTEXT_REFUSED'):
            self.observe(driver, current)

    def test_stale_and_future_check_completion_are_coded_refusals(self):
        driver, current, live, _ = self.configured()
        for when in ('2026-09-08T12:00:00Z', '2026-09-10T12:00:00Z'):
            with self.subTest(when=when):
                self.bundle['ci']['checks'][0]['completed_at'] = live['completed_at'] = when
                self.write_context(driver)
                with self.assertRaisesRegex(ValidationError, 'CI_CONTEXT_REFUSED'):
                    self.observe(driver, current)

    def test_tampered_check_app_and_tested_merge_are_coded_refusals(self):
        driver, current, _, _ = self.configured()
        check = self.bundle['ci']['checks'][0]
        for field, value in (('app_id', 99999), ('tested_commit_sha', '8' * 40),
                             ('tested_tree_sha', '9' * 40), ('attempt', 2),
                             ('check_id', '99'), ('tests_executed', check['tests_executed'] + 1)):
            with self.subTest(field=field):
                before = deepcopy(check)
                check[field] = value
                self.write_context(driver)
                with self.assertRaisesRegex(ValidationError, 'CI_CONTEXT_REFUSED'):
                    self.observe(driver, current)
                check.clear()
                check.update(before)

    def test_foreign_synthetic_merge_is_coded_refusal(self):
        driver, current, _, _ = self.configured()
        api = driver.api
        def changed_merge(suffix, **kwargs):
            result = api(suffix, **kwargs)
            if suffix.startswith('pulls/'):
                result['merge_commit_sha'] = '8' * 40
            return result
        driver.api = changed_merge
        with self.assertRaisesRegex(ValidationError, 'CI_CONTEXT_REFUSED'):
            self.observe(driver, current)

    def test_live_wrong_app_cannot_use_retained_green(self):
        driver, current, live, _ = self.configured()
        live['app']['id'] += 1
        with self.assertRaisesRegex(ValidationError, 'CI_CONTEXT_REFUSED'):
            self.observe(driver, current)

    def test_context_change_during_provider_observation_refuses(self):
        driver, current, _, _ = self.configured()
        api = driver.api
        def changed_bytes(suffix, **kwargs):
            result = api(suffix, **kwargs)
            if suffix.startswith('commits/'):
                Path(driver.c['review_ci_context_path']).write_bytes(b'{}')
            return result
        driver.api = changed_bytes
        with self.assertRaisesRegex(ValidationError, 'CI_CONTEXT_REFUSED'):
            self.observe(driver, current)

    def test_missing_context_is_coded_refusal(self):
        driver, current, _, _ = self.configured()
        driver.c['review_ci_context_path'] = str(driver.state / 'missing.json')
        with self.assertRaisesRegex(ValidationError, 'CI_CONTEXT_UNAVAILABLE|CI_CONTEXT_REFUSED'):
            self.observe(driver, current)

    def test_malformed_bytes_are_coded_refusal(self):
        driver, current, _, _ = self.configured()
        Path(driver.c['review_ci_context_path']).write_bytes(b'{}')
        with self.assertRaisesRegex(ValidationError, 'CI_CONTEXT_REFUSED'):
            self.observe(driver, current)


if __name__ == '__main__':
    unittest.main()
