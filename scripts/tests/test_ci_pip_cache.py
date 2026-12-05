"""Keep hosted dependency caches lock-bound and all pip consumers hash-checked."""
from pathlib import Path
import re
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
LOCK = '.agentic/requirements.lock'


class PipCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = yaml.safe_load(
            (ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8'))['jobs']

    def test_every_setup_python_caches_the_checkout_lock(self):
        observed = 0
        for job_name, job in self.jobs.items():
            checkout = next((step for step in job['steps']
                             if step.get('uses', '').startswith('actions/checkout@')), {})
            prefix = checkout.get('with', {}).get('path', '')
            dependency = f'{prefix}/{LOCK}' if prefix else LOCK
            for step in job['steps']:
                if step.get('uses', '').startswith('actions/setup-python@'):
                    observed += 1
                    with self.subTest(job=job_name):
                        self.assertEqual('pip', step['with'].get('cache'))
                        self.assertEqual(dependency, step['with'].get('cache-dependency-path'))
                        self.assertTrue(step['with']['python-version'])
        self.assertGreater(observed, 0)

    def test_every_pip_install_and_download_requires_hashes(self):
        observed = 0
        for job_name, job in self.jobs.items():
            for step in job['steps']:
                for command in step.get('run', '').splitlines():
                    if re.search(r'\bpip\s+(?:install|download)\b', command):
                        observed += 1
                        with self.subTest(job=job_name, command=command):
                            self.assertIn('--require-hashes', command.split())
        self.assertGreater(observed, 0)

    def test_separate_wheelhouse_cache_is_exact_and_download_still_runs(self):
        steps = self.jobs['installed-runtime-self-test']['steps']
        caches = [step for step in steps
                  if step.get('uses', '').startswith('actions/cache@')]
        self.assertEqual(1, len(caches))
        cache = caches[0]
        self.assertEqual('actions/cache@v4', cache['uses'])
        self.assertEqual('${{ env.AWF_WORK_DIR }}\\wheelhouse', cache['with']['path'])
        self.assertEqual(
            "${{ runner.os }}-wheelhouse-${{ matrix.python-version }}-${{ hashFiles('.agentic/requirements.lock') }}",
            cache['with']['key'])
        self.assertNotIn('restore-keys', cache['with'])
        download = next(step for step in steps if 'pip download' in step.get('run', ''))
        self.assertLess(steps.index(cache), steps.index(download))
        self.assertNotIn('if', download)
        self.assertIn('--require-hashes', download['run'])

    def test_root_requirements_uses_the_cached_hash_locked_file(self):
        requirements = (ROOT / 'requirements.txt').read_text(encoding='utf-8')
        self.assertEqual(['-r ' + LOCK], [line.strip() for line in requirements.splitlines()
                                        if line.strip() and not line.startswith('#')])


if __name__ == '__main__':
    unittest.main()
