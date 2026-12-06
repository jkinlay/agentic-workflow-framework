"""Provider-authenticated merge/counts and enrollment-bound CI producers."""
import json
import unittest
from unittest.mock import patch

import test_awf252_ci_binding as fixtures
from agentic import ValidationError
from agentic.canonical import canonical
from agentic.ci_review import status


class ProviderEvidenceTests(unittest.TestCase):
    setUp = fixtures.BindingTests.setUp

    def host(self):
        driver, current, live, calls = fixtures.HostObservationTests.host(self, None)
        driver.c['review_ci_producers'] = {
            role: [self.bundle[name]['producer_id']]
            for role, name in (('collector', 'ci'), ('worker', 'worker'))}
        live['output'] = {'text': json.dumps(dict(
            version=1, tested_commit_sha=self.bundle['candidate']['tested_merge_sha'],
            tests_executed=self.bundle['ci']['checks'][0]['tests_executed']))}
        return driver, current, live, calls

    def observe(self, driver, current):
        with patch('agentic.canonical.now_text', return_value=fixtures.NOW):
            return driver.observe_review_ci(current)

    def write(self, driver):
        from pathlib import Path
        Path(driver.c['review_ci_context_path']).write_bytes(canonical(self.context))

    def test_authenticated_green_is_accepted(self):
        driver, current, _, _ = self.host()
        self.assertEqual('PASS', status(self.observe(driver, current))['status'])

    def test_same_head_foreign_or_stale_base_is_refused(self):
        for base in ('7' * 40, '8' * 40):
            with self.subTest(base=base):
                driver, current, live, _ = self.host()
                report = json.loads(live['output']['text'])
                report['tested_commit_sha'] = '6' * 40
                live['output']['text'] = json.dumps(report)
                api = driver.api
                def foreign(suffix, **kwargs):
                    if suffix == 'git/commits/' + '6' * 40:
                        return dict(tree={'sha': self.bundle['candidate']['integration_tree_sha']},
                                    parents=[{'sha': base}, {'sha': current['head']}])
                    return api(suffix, **kwargs)
                driver.api = foreign
                with self.assertRaisesRegex(ValidationError, 'CI_BINDING'):
                    self.observe(driver, current)

    def test_provider_tested_tree_or_parent_order_mismatch_is_refused(self):
        for change in ('tree', 'parents'):
            with self.subTest(change=change):
                driver, current, _, _ = self.host()
                api = driver.api
                def malformed(suffix, **kwargs):
                    result = api(suffix, **kwargs)
                    if suffix == 'git/commits/' + self.bundle['candidate']['tested_merge_sha']:
                        if change == 'tree':
                            result['tree']['sha'] = '7' * 40
                        else:
                            result['parents'].reverse()
                    return result
                driver.api = malformed
                with self.assertRaisesRegex(ValidationError, 'CI_BINDING'):
                    self.observe(driver, current)

    def test_missing_provider_report_cannot_use_context_claims(self):
        driver, current, live, _ = self.host()
        live.pop('output')
        with self.assertRaisesRegex(ValidationError, 'CI_BINDING'):
            self.observe(driver, current)

    def test_report_must_be_closed_well_typed_and_unambiguous(self):
        for report in ('{}', '{"version":1,"version":1}', 'not json',
                       json.dumps(dict(version=1, tested_commit_sha='6' * 40, tests_executed=True)),
                       json.dumps(dict(version=1, tested_commit_sha='6' * 40, tests_executed=-1))):
            with self.subTest(report=report):
                driver, current, live, _ = self.host()
                live['output']['text'] = report
                with self.assertRaisesRegex(ValidationError, 'CI_BINDING'):
                    self.observe(driver, current)

    def test_unregistered_matching_record_and_run_producer_is_refused(self):
        for role, name in (('collector', 'ci'), ('worker', 'worker')):
            with self.subTest(role=role):
                driver, current, _, _ = self.host()
                record = self.bundle[name]
                record['producer_id'] = 'unregistered-' + role
                for run in self.bundle['runs']:
                    if run['run_id'] == record['run_id']:
                        run['producer_id'] = record['producer_id']
                self.write(driver)
                with self.assertRaisesRegex(ValidationError, 'UNREGISTERED_PRODUCER'):
                    self.observe(driver, current)

    def test_missing_registry_cannot_self_register_from_context(self):
        driver, current, _, _ = self.host()
        driver.c.pop('review_ci_producers')
        with self.assertRaisesRegex(ValidationError, 'UNREGISTERED_PRODUCER'):
            self.observe(driver, current)

    def test_jointly_inflated_local_and_hosted_counts_are_refused(self):
        driver, current, _, _ = self.host()
        self.bundle['ci']['checks'][0]['tests_executed'] += 1000
        for entry in self.bundle['worker']['validation']:
            entry['tests_executed'] += 1000
            entry['tests_discovered'] += 1000
        self.write(driver)
        with self.assertRaisesRegex(ValidationError, 'CI_COUNTS'):
            self.observe(driver, current)

    def test_provider_count_mismatch_is_refused(self):
        driver, current, live, _ = self.host()
        report = json.loads(live['output']['text'])
        report['tests_executed'] += 1
        live['output']['text'] = json.dumps(report)
        with self.assertRaisesRegex(ValidationError, 'CI_COUNTS'):
            self.observe(driver, current)


if __name__ == '__main__':
    unittest.main()
