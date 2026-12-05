"""Keep hosted dependency caches lock-bound and all pip consumers hash-checked."""
import ast
import hashlib
from pathlib import Path
import re
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
LOCK = '.agentic/requirements.lock'
# Raw LF job blocks from comparison main 819990fe, including comments/spacing.
BASELINE_JOB_SHA256 = {'checks': '6df8fb41f9f91810c5c93ba7c536a2636d1f34a0e2982af57a765b4267391d91',
 'installed-runtime-self-test': '19b44c7624b1e32567c6aa57d90d9121087548ba7a66111c5e18c351ffd1c2ed',
 'windows_runtime_paths': 'bba73b6bc8a9cadccd57f26fe20395298b648c8e9845767d649a5a6a7df4f0e7'}


def frozen_jobs():
    """Derive job references in digest-bearing tests; do not maintain an allowlist."""
    source = ROOT / 'scripts/tests/test_ci_windows_final_candidate.py'
    result = set()
    for function in ast.walk(ast.parse(source.read_text(encoding='utf-8'))):
        if not isinstance(function, ast.FunctionDef):
            continue
        if not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                   and node.func.id == 'digest' for node in ast.walk(function)):
            continue
        for node in ast.walk(function):
            if (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
                    and isinstance(node.value, ast.Subscript)
                    and ast.unparse(node.value) == "document['jobs']"):
                result.add(node.slice.value)
    return result



class PipCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = yaml.safe_load(
            (ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8'))['jobs']

    def test_every_setup_python_caches_the_checkout_lock(self):
        observed = 0
        frozen = frozen_jobs()
        self.assertTrue(frozen)
        for job_name, job in self.jobs.items():
            checkout = next((step for step in job['steps']
                             if step.get('uses', '').startswith('actions/checkout@')), {})
            prefix = checkout.get('with', {}).get('path', '')
            dependency = f'{prefix}/{LOCK}' if prefix else LOCK
            for step in job['steps']:
                if step.get('uses', '').startswith('actions/setup-python@'):
                    observed += 1
                    with self.subTest(job=job_name):
                        if job_name in frozen:
                            self.assertNotIn('cache', step['with'])
                            self.assertNotIn('cache-dependency-path', step['with'])
                        else:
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

    def test_frozen_jobs_are_byte_identical_to_comparison_main(self):
        raw = (ROOT / '.github/workflows/ci.yml').read_bytes()
        blocks = {match.group(1).decode(): match.group(0) for match in re.finditer(
            rb'^  ([\w-]+):\n.*?(?=^  [\w-]+:\n|\Z)', raw, re.M | re.S)}
        frozen = frozen_jobs()
        self.assertTrue(frozen)
        self.assertEqual(frozen, set(BASELINE_JOB_SHA256))
        for name in frozen:
            with self.subTest(job=name):
                self.assertEqual(BASELINE_JOB_SHA256[name],
                                 hashlib.sha256(blocks[name]).hexdigest())

    def test_frozen_wheelhouse_download_still_runs_without_cache(self):
        steps = self.jobs['installed-runtime-self-test']['steps']
        caches = [step for step in steps
                  if step.get('uses', '').startswith('actions/cache@')]
        self.assertEqual(0, len(caches))
        download = next(step for step in steps if 'pip download' in step.get('run', ''))
        self.assertNotIn('if', download)
        self.assertIn('--require-hashes', download['run'])

    def test_root_requirements_uses_the_cached_hash_locked_file(self):
        requirements = (ROOT / 'requirements.txt').read_text(encoding='utf-8')
        self.assertEqual(['-r ' + LOCK], [line.strip() for line in requirements.splitlines()
                                        if line.strip() and not line.startswith('#')])


if __name__ == '__main__':
    unittest.main()
