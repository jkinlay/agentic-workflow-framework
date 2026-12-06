"""Review argument parity for the optional source component pool (AWF-271)."""
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import uuid
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / '.agentic/lib')]
from agentic.safeio import run_bounded
import release_self_test
from release_shard_pool import component_pool


class PoolReviewArgumentTests(unittest.TestCase):
    def work(self):
        home = Path(tempfile.gettempdir()) / ('awf271-review-' + uuid.uuid4().hex[:8])
        home.mkdir()
        return home

    def invoke(self, home, name, *arguments):
        report = home / (name + '.json')
        done = run_bounded([sys.executable, '-B', str(ROOT / '.agentic/scripts/self_test.py'),
                            '--release', '--report', str(report), *arguments],
                           cwd=ROOT, timeout=60)
        self.assertEqual(1, done.returncode, done.stderr)
        value = json.loads(report.read_bytes())
        self.assertEqual('FAILED', value['status'])
        self.assertIs(False, value['release_qualified'])
        return value

    def test_no_review_arguments_matches_sequential_refusal(self):
        self.assert_missing_reviews((), 'Current review requires an independently approved manifest SHA-256')

    def test_manifest_without_reviews_matches_sequential_refusal(self):
        digest = hashlib.sha256((ROOT / 'MANIFEST.json').read_bytes()).hexdigest()
        self.assert_missing_reviews(('--expected-manifest-sha256', digest),
                                    'Current release review evidence and its SHA-256 are required')

    def assert_missing_reviews(self, arguments, message):
        home = self.work()
        sequential = self.invoke(home, 'sequential', *arguments)
        self.assertEqual('ValidationError: ' + message, sequential['error'])
        for jobs in (1, 2):
            with self.subTest(jobs=jobs):
                pooled = self.invoke(home, 'pooled-' + str(jobs),
                                     '--self-test-jobs', str(jobs), *arguments)
                self.assertEqual('pins: ' + sequential['error'], pooled['error'])
                self.assertEqual([], pooled['shard_reports'])
                self.assertEqual(0, pooled['tests']['run'])

    def test_present_review_arguments_pass_through_unchanged(self):
        for scope in (None, Path('coverage.json')):
            with self.subTest(scope=scope):
                args = SimpleNamespace(report=Path('report.json'), self_test_jobs=2,
                    expected_manifest_sha256='a' * 64, reviews=Path('reviews.json'),
                    expected_reviews_sha256='b' * 64, review_required_paths=scope,
                    expected_review_required_paths_sha256='c' * 64 if scope else None)
                expected = ['--expected-manifest-sha256', args.expected_manifest_sha256,
                            '--reviews', str(args.reviews),
                            '--expected-reviews-sha256', args.expected_reviews_sha256]
                if scope is not None:
                    expected += ['--review-required-paths', str(scope),
                                 '--expected-review-required-paths-sha256',
                                 args.expected_review_required_paths_sha256]
                with mock.patch.object(release_self_test, 'run_self_test', return_value={}) as run, \
                        redirect_stdout(io.StringIO()):
                    self.assertEqual(0, component_pool(ROOT, args))
                run.assert_called_once_with(ROOT, args.report, timeout=600, jobs=2,
                                             review_args=expected, component_only=True)


if __name__ == '__main__':
    unittest.main()
