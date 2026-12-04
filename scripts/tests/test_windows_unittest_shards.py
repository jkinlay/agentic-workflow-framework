"""Synthetic acceptance tests for the Windows module shard runner."""
from __future__ import annotations

import ast
import hashlib
from collections import Counter
import importlib.util
import io
import json
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / 'run_windows_unittests.py'
SPEC = importlib.util.spec_from_file_location('windows_unittest_shards', SCRIPT)
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)

ROOTS = ('.agentic/tests', 'scripts/tests', 'global/awf/tests',
         'global/awf-portable/tests')
PASSING = '''import unittest
class Example(unittest.TestCase):
    def test_example(self):
        self.assertTrue(True)
'''


class ShardTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='awf shard fixtures ')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for suite in ROOTS:
            self.write(suite, 'test_awf.py', PASSING)

    def write(self, suite, name, source):
        path = self.root / suite / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding='utf-8', newline='\n')
        return path.relative_to(self.root).as_posix()

    def allocation(self):
        return runner.allocate(runner.inventory(self.root))

    def invoke(self, shard=1, *arguments):
        return subprocess.run(
            [sys.executable, '-B', str(SCRIPT), '--root', str(self.root),
             '--shard', str(shard), *arguments],
            cwd=self.root, capture_output=True, text=True, check=False,
        )

    def events(self, completed, event):
        records = []
        for line in completed.stdout.splitlines():
            if line.startswith('{'):
                record = json.loads(line)
                if record.get('event') == event:
                    records.append(record)
        return records

    def test_unit_shards_are_fourteen_and_cover_new_indices(self):
        self.assertEqual(tuple(range(14)), runner.SHARDS)
        for suite in ROOTS:
            for index in range(100):
                self.write(suite, f'test_fourteen_{index:03}.py', PASSING)
        for path in runner.HEAVY_MODULE_SHARDS:
            suite, name = path.rsplit('/', 1)
            self.write(suite, name, PASSING)
        allocation = self.allocation()
        for suite in ROOTS:
            self.assertTrue(all(allocation[suite][index] for index in (9, 10, 11)))
        self.assertTrue(all(any(allocation[suite][index] for suite in ROOTS)
                            for index in (12, 13)))
        runner.guard(self.root, allocation)

    def test_allocation_is_path_hashed_per_suite_and_order_independent(self):
        for suite in ROOTS:
            for name in ('test_z.py', 'test_B.py', 'test_a.py', 'test_c.py'):
                self.write(suite, name, PASSING)
        inventory = runner.inventory(self.root)
        reversed_inventory = {s: list(reversed(paths)) for s, paths in inventory.items()}
        allocation = runner.allocate(reversed_inventory)
        self.assertEqual(allocation, runner.allocate(inventory))
        for suite in ROOTS:
            paths = sorted(inventory[suite])
            for shard in runner.SHARDS:
                expected = [p for p in paths if int(hashlib.sha256(p.encode('utf-8')).hexdigest(), 16) % 12 == shard]
                self.assertEqual(expected, allocation[suite][shard])
        self.assertEqual([ROOTS[0] + '/test_awf.py'], allocation[ROOTS[0]][1])
        runner.guard(self.root, allocation)

    def test_adding_or_removing_paths_never_moves_existing_modules(self):
        for path in runner.HEAVY_MODULE_SHARDS:
            suite, name = path.rsplit('/', 1)
            self.write(suite, name, PASSING)
        before = self.allocation()
        added = []
        for suite in ROOTS:
            for name in ('test_000_added.py', 'nested/test_new.py', 'test_zzzz_added.py'):
                added.append(self.write(suite, name, PASSING))
        after = self.allocation()
        for suite in ROOTS:
            retained = {p for paths in before[suite].values() for p in paths}
            for shard in runner.SHARDS:
                self.assertEqual(before[suite][shard], [p for p in after[suite][shard] if p in retained])
        for path, shard in runner.HEAVY_MODULE_SHARDS.items():
            suite = path.rsplit('/', 1)[0]
            self.assertIn(path, before[suite][shard])
        runner.guard(self.root, after)
        for path in added:
            (self.root / path).unlink()
        self.assertEqual(before, self.allocation())

    def test_measured_november_allocation_preserves_whole_modules(self):
        # Fixed owners follow the hosted runs and 26 November O2 measurements.
        expected = {
            '.agentic/tests/test_awf238_migration_identity.py': 7,
            '.agentic/tests/test_awf238_same_version_identity.py': 9,
            '.agentic/tests/test_awf243_review_regressions.py': 8,
            '.agentic/tests/test_awf307_combined_visibility.py': 10,
            '.agentic/tests/test_awf307_excluded_refusal_proofs.py': 4,
            '.agentic/tests/test_awf307_jira_owner_policy.py': 10,
            '.agentic/tests/test_awf307_jira_whole_repository.py': 3,
            '.agentic/tests/test_awf307_queue_owner_policy.py': 2,
            '.agentic/tests/test_bootstrap_configuration.py': 0,
            '.agentic/tests/test_continuous_controller_planning.py': 3,
            '.agentic/tests/test_reporting_e10_regressions.py': 11,
            '.agentic/tests/test_reporting_e11_regressions.py': 3,
            '.agentic/tests/test_reporting_e16_regressions.py': 5,
            '.agentic/tests/test_reporting_e17_regressions.py': 6,
            '.agentic/tests/test_reporting_timing.py': 7,
            'scripts/tests/test_installed_adopter_configuration.py': 9,
        }
        for path, shard in expected.items():
            suite, name = path.rsplit("/", 1)
            self.write(suite, name, PASSING)
            self.assertEqual(shard, runner.HEAVY_MODULE_SHARDS.get(path), path)
        allocation = self.allocation()
        for path, shard in expected.items():
            suite = path.rsplit("/", 1)[0]
            expected_shards = ([9, 12] if path == 'scripts/tests/test_installed_adopter_configuration.py'
                               else [10, 13] if path == '.agentic/tests/test_awf307_jira_owner_policy.py'
                               else [shard])
            self.assertEqual(expected_shards, [index for index, paths in allocation[suite].items()
                                       if path in paths], path)
        path = 'scripts/tests/test_installed_adopter_configuration.py'
        self.assertEqual((9, 12), runner.WINDOWS_CASE_SPLITS[path][0])
        real = Path(__file__).resolve().parents[2] / path
        tree = ast.parse(real.read_text(encoding='utf-8'))
        names = [item.name for node in tree.body if isinstance(node, ast.ClassDef)
                 for item in node.body
                 if isinstance(item, ast.FunctionDef) and item.name.startswith('test')]
        fake = type('InstalledAdopterConfigurationTests', (unittest.TestCase,),
                    {name: (lambda self: None) for name in names})
        halves = []
        for shard in (9, 12):
            tests = unittest.defaultTestLoader.loadTestsFromTestCase(fake)
            halves.append([case._testMethodName for case in runner.split_cases(path, tests, shard)])
        self.assertEqual(['test_installed_tests_pass_with_non_default_adopter_configuration'], halves[0])
        self.assertEqual(['test_installed_tests_isolate_accepted_shared_owner_policy'], halves[1])
        self.assertEqual(set(), set(halves[0]) & set(halves[1]))
        self.assertCountEqual(names, halves[0] + halves[1])
        runner.guard(self.root, allocation)

    def real_split_cases(self, path):
        # Use isolated real discovery, as the runner does, to preserve inherited
        # cases and avoid collisions with this process's synthetic modules.
        completed = subprocess.run(
            [sys.executable, '-B', '-c', """
import importlib.util, json, sys
from pathlib import Path
from unittest import mock
root = Path.cwd()
spec = importlib.util.spec_from_file_location('runner', root / 'scripts/run_windows_unittests.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
path = sys.argv[1]
suite = path.rsplit('/', 1)[0]
records = {}
for shard in (None, *runner.WINDOWS_CASE_SPLITS[path][0]):
    loader = runner.SelectedLoader(root, [path], shard)
    with mock.patch.dict(runner.WINDOWS_CASE_SPLITS, clear=shard is None):
        tests = loader.discover(str(root / suite), top_level_dir=str(root / suite))
    records[str(shard)] = dict(
        names=[f'{type(case).__qualname__}.{case._testMethodName}'
               for case in runner.flatten(tests)],
        errors=loader.errors, discovered=loader.discovered,
        split_cases=loader.split_cases)
print(json.dumps(records))
""", path], cwd=SCRIPT.parents[1], capture_output=True, text=True, check=False)
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        records = json.loads(completed.stdout)
        for record in records.values():
            self.assertEqual([], record['errors'])
            self.assertEqual([path], record['discovered'])
        return records

    def test_real_jira_policy_halves_cover_every_test_exactly_once(self):
        path = '.agentic/tests/test_awf307_jira_owner_policy.py'
        records = self.real_split_cases(path)
        names = records['None']['names']
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(74, len(names))
        self.assertEqual(39, len({name.rsplit('.', 1)[1] for name in names}))
        shards, first_half = runner.WINDOWS_CASE_SPLITS[path]
        self.assertEqual((10, 13), shards)
        self.assertEqual(set(sorted(names)[:37]), first_half)
        halves = [records[str(shard)]['names'] for shard in shards]
        self.assertEqual([37, 37], [len(half) for half in halves])
        self.assertTrue(halves[0] and halves[1])
        self.assertEqual(set(), set(halves[0]) & set(halves[1]))
        self.assertCountEqual(names, halves[0] + halves[1])
        for shard, half in zip(shards, halves):
            self.assertEqual({path: len(half)}, records[str(shard)]['split_cases'])
        self.assertNotIn(path, runner.SPLIT_MODULES)

    def test_inherited_method_names_are_distinct_split_cases(self):
        class Base(unittest.TestCase):
            def test_shared(self):
                pass

        class Derived(Base):
            pass

        cases = [Base('test_shared'), Derived('test_shared')]
        names = [f'{type(case).__qualname__}.{case._testMethodName}' for case in cases]
        path = runner.JIRA_OWNER_POLICY
        with mock.patch.dict(runner.WINDOWS_CASE_SPLITS,
                             {path: ((10, 13), frozenset({names[0]}))}):
            halves = [list(runner.split_cases(path, unittest.TestSuite(cases), shard))
                      for shard in (10, 13)]
        self.assertEqual([[cases[0]], [cases[1]]], halves)
        self.assertCountEqual(cases, halves[0] + halves[1])

    def test_duplicate_qualified_split_identity_is_refused(self):
        class Example(unittest.TestCase):
            def test_same(self):
                pass

        cases = [Example('test_same'), Example('test_same')]
        for shard in (10, 13):
            with self.subTest(shard=shard), self.assertRaisesRegex(
                    ValueError, 'split test names are not unique'):
                runner.split_cases(runner.JIRA_OWNER_POLICY, unittest.TestSuite(cases), shard)

    def test_real_legacy_split_case_assignments_are_unchanged(self):
        for path in (runner.UPGRADE_MATRIX, runner.INSTALLED_ADOPTER_CONFIGURATION):
            with self.subTest(path=path):
                records = self.real_split_cases(path)
                shards, first_half = runner.WINDOWS_CASE_SPLITS[path]
                for shard in shards:
                    expected = [name for name in records['None']['names']
                                if (name.rsplit('.', 1)[1] in first_half) == (shard == shards[0])]
                    self.assertTrue(expected)
                    self.assertEqual(expected, records[str(shard)]['names'])
                    self.assertEqual({path: len(expected)}, records[str(shard)]['split_cases'])

    def test_production_jira_count_regression_keeps_measured_whole_module_pin(self):
        path = self.write(ROOTS[0], 'test_awf307_jira_production_counts.py', PASSING)
        self.assertEqual(1, runner.HEAVY_MODULE_SHARDS[path])
        allocation = self.allocation()
        self.assertEqual([1], [shard for shard, paths in allocation[ROOTS[0]].items() if path in paths])
        runner.guard(self.root, allocation)

    def test_measured_timeout_rebalance_preserves_whole_modules(self):
        expected = {
            '.agentic/tests/test_awf238_pre_f3.py': 9,
            '.agentic/tests/test_awf238_second_look.py': 1,
            '.agentic/tests/test_awf244_controller_wiring.py': 7,
            '.agentic/tests/test_reporting_e13_regressions.py': 1,
            'scripts/tests/test_ac42_e2e.py': 8,
        }
        for path in expected:
            suite, name = path.rsplit('/', 1)
            self.write(suite, name, PASSING)
        allocation = self.allocation()
        for path, shard in expected.items():
            with self.subTest(path=path):
                self.assertEqual(shard, runner.HEAVY_MODULE_SHARDS.get(path))
                suite = path.rsplit('/', 1)[0]
                self.assertEqual([shard], [index for index, paths in allocation[suite].items()
                                           if path in paths])
        runner.guard(self.root, allocation)

    def test_budget_pr_regressions_replace_removed_terminal_module_without_losing_guard(self):
        removed = ROOTS[0] + '/test_awf242_owner_admission.py'
        replacement = self.write(ROOTS[0], 'test_awf242_settings_pr.py', PASSING)
        self.assertNotIn(removed, runner.HEAVY_MODULE_SHARDS)
        self.assertEqual(1, runner.HEAVY_MODULE_SHARDS[replacement])
        allocation = self.allocation()
        self.assertIn(replacement, allocation[ROOTS[0]][1])
        runner.guard(self.root, allocation)
        allocation[ROOTS[0]][1].remove(replacement)
        with self.assertRaisesRegex(ValueError, 'missing'):
            runner.guard(self.root, allocation)

    def test_hash_is_stable_in_a_fresh_process_with_a_different_hash_seed(self):
        import os
        outputs = []
        for seed in ('1', '987654'):
            completed = subprocess.run([sys.executable, '-B', str(SCRIPT), '--root', str(self.root),
                                        '--shard', '1', '--list'], capture_output=True, text=True,
                                       env={**os.environ, 'PYTHONHASHSEED': seed})
            self.assertEqual(0, completed.returncode, completed.stderr)
            outputs.append(completed.stdout)
        self.assertEqual(outputs[0], outputs[1])

    def test_upgrade_matrix_is_split_into_shards_one_and_eight_only(self):
        split = self.write(ROOTS[0], 'test_upgrade_matrix.py', PASSING)
        self.assertEqual({split}, set(runner.SPLIT_MODULES))
        self.assertEqual((1, 8), runner.SPLIT_MODULES[split][0])
        for suite in ROOTS:
            for index in range(40):
                self.write(suite, f'test_split_{index:02}.py', PASSING)
        inventory = runner.inventory(self.root)
        allocation = runner.allocate(inventory)
        for suite in ROOTS:
            expected_split = [split] if suite == ROOTS[0] else []
            self.assertEqual(expected_split, [p for p in allocation[suite][1] if p == split])
            self.assertEqual(expected_split, [p for p in allocation[suite][8] if p == split])
            for shard in runner.SHARDS:
                self.assertEqual([p for p in sorted(inventory[suite]) if p != split
                                  and int(hashlib.sha256(p.encode('utf-8')).hexdigest(), 16) % 12 == shard],
                                 [p for p in allocation[suite][shard] if p != split])
            self.assertTrue(allocation[suite][6] and allocation[suite][7])
            counts = Counter(path for paths in allocation[suite].values() for path in paths)
            self.assertEqual(set(inventory[suite]), set(counts))
            for path in inventory[suite]:
                # No module other than the split one is selected more than once.
                self.assertEqual(2 if path == split else 1, counts[path], path)
        runner.guard(self.root, allocation)

    def test_guard_rejects_split_module_in_one_or_the_wrong_shard(self):
        split = self.write(ROOTS[0], 'test_upgrade_matrix.py', PASSING)
        allocation = self.allocation()
        allocation[ROOTS[0]][8].remove(split)
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            runner.guard(self.root, allocation)
        allocation[ROOTS[0]][3].append(split)
        with self.assertRaisesRegex(ValueError, 'misplaced'):
            runner.guard(self.root, allocation)
        allocation = self.allocation()
        allocation[ROOTS[0]][6].append(ROOTS[0] + '/test_awf.py')
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            runner.guard(self.root, allocation)

    def test_real_upgrade_matrix_halves_cover_every_test_exactly_once(self):
        real = Path(__file__).resolve().parents[2] / runner.UPGRADE_MATRIX
        tree = ast.parse(real.read_text(encoding='utf-8'))
        names = [item.name for node in tree.body if isinstance(node, ast.ClassDef)
                 for item in node.body
                 if isinstance(item, ast.FunctionDef) and item.name.startswith('test')]
        self.assertEqual(len(names), len(set(names)))
        shards, first_half = runner.SPLIT_MODULES[runner.UPGRADE_MATRIX]
        self.assertEqual((1, 8), shards)
        self.assertLessEqual(first_half, set(names))
        fake = type('UpgradeMatrixTests', (unittest.TestCase,),
                    {name: (lambda self: None) for name in names})
        halves = []
        for shard in shards:
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(fake)
            halves.append([case._testMethodName for case in
                           runner.split_cases(runner.UPGRADE_MATRIX, suite, shard)])
        self.assertTrue(halves[0] and halves[1])
        self.assertEqual(set(), set(halves[0]) & set(halves[1]))
        self.assertCountEqual(names, halves[0] + halves[1])
        self.assertEqual(first_half, set(halves[0]))

    def test_split_shards_run_disjoint_halves_end_to_end(self):
        (self.root / ROOTS[0] / 'test_awf.py').unlink()
        second = ['test_zz_second_a', 'test_zz_second_b']
        names = sorted(runner.UPGRADE_MATRIX_FIRST_HALF) + second
        source = 'import unittest\nclass UpgradeMatrixTests(unittest.TestCase):\n' + ''.join(
            f'    def {name}(self):\n        pass\n' for name in names)
        split = self.write(ROOTS[0], 'test_upgrade_matrix.py', source)
        ran = {}
        for shard in (1, 8):
            completed = self.invoke(shard)
            self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
            record = next(r for r in self.events(completed, 'suite_result') if r['suite'] == ROOTS[0])
            ran[shard] = sorted(re.findall(r'^(test_\w+) \(test_upgrade_matrix\.', completed.stderr, re.M))
            self.assertEqual([split], record['executed'])
            self.assertEqual(len(ran[shard]), record['tests_run'])
            self.assertEqual({split: len(ran[shard])}, record['split_cases'])
            listed, = self.events(self.invoke(shard, '--list'), 'selected')
            self.assertEqual({split: dict(shards=[1, 8], half=(1, 8).index(shard))}, listed['split'])
        self.assertEqual(sorted(runner.UPGRADE_MATRIX_FIRST_HALF), ran[1])
        self.assertEqual(second, ran[8])
        self.assertCountEqual(names, ran[1] + ran[8])

    def test_split_module_fails_closed_on_missing_name_or_import_error(self):
        self.write(ROOTS[0], 'test_upgrade_matrix.py', PASSING)
        completed = self.invoke(1)
        self.assertNotEqual(0, completed.returncode)
        self.assertIn('split names not discovered', completed.stdout + completed.stderr)
        self.write(ROOTS[0], 'test_upgrade_matrix.py', 'raise ImportError("fixture import")\n')
        for shard in (1, 8):
            completed = self.invoke(shard)
            self.assertNotEqual(0, completed.returncode)
            self.assertIn('fixture import', completed.stdout + completed.stderr)

    def test_inventory_is_dynamic_and_uses_canonical_relative_paths(self):
        self.write(ROOTS[0], 'support.py', 'raise RuntimeError("not a test")\n')
        self.write(ROOTS[0], 'package/__init__.py', '')
        added = self.write(ROOTS[0], 'package/test_new.py', PASSING)
        inventory = runner.inventory(self.root)
        self.assertIn(added, inventory[ROOTS[0]])
        self.assertEqual(2, len(inventory[ROOTS[0]]))
        allocation = runner.allocate(inventory)
        self.assertEqual(1, sum(added in paths for paths in allocation[ROOTS[0]].values()))
        self.assertTrue(all('\\' not in path for paths in inventory.values() for path in paths))
        runner.guard(self.root, allocation)

    def test_guard_rejects_missing_module(self):
        allocation = self.allocation()
        allocation[ROOTS[0]][1].clear()
        with self.assertRaisesRegex(ValueError, 'missing'):
            runner.guard(self.root, allocation)

    def test_guard_rejects_duplicate_within_and_between_shards(self):
        for shard in (7, 1):
            with self.subTest(shard=shard):
                allocation = self.allocation()
                allocation[ROOTS[0]][shard].append(ROOTS[0] + '/test_awf.py')
                with self.assertRaisesRegex(ValueError, 'duplicate'):
                    runner.guard(self.root, allocation)

    def test_guard_rejects_unknown_and_wrong_suite_paths(self):
        for unknown in (ROOTS[0] + '/test_unknown.py', ROOTS[1] + '/test_awf.py'):
            allocation = self.allocation()
            allocation[ROOTS[0]][1].append(unknown)
            with self.assertRaisesRegex(ValueError, 'unknown'):
                runner.guard(self.root, allocation)

    def test_guard_rejects_invalid_or_absent_shard_indices(self):
        for invalid in (-1, 14, '0', True):
            allocation = self.allocation()
            allocation[ROOTS[0]] = {key: value for key, value in allocation[ROOTS[0]].items() if key != invalid}
            allocation[ROOTS[0]][invalid] = []
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'shard'):
                runner.guard(self.root, allocation)
        allocation = self.allocation()
        del allocation[ROOTS[0]][2]
        with self.assertRaisesRegex(ValueError, 'shard'):
            runner.guard(self.root, allocation)

    def test_guard_rejects_missing_or_unknown_suite_allocations(self):
        allocation = self.allocation()
        del allocation[ROOTS[0]]
        with self.assertRaisesRegex(ValueError, 'suite'):
            runner.guard(self.root, allocation)
        allocation['other/tests'] = {shard: [] for shard in runner.SHARDS}
        with self.assertRaisesRegex(ValueError, 'suite'):
            runner.guard(self.root, allocation)

    def test_inventory_rejects_missing_or_empty_suite_root(self):
        missing_root = self.root / 'missing roots'
        missing_root.mkdir()
        with self.assertRaisesRegex(ValueError, 'missing suite root'):
            runner.inventory(missing_root)
        (missing_root / ROOTS[0]).mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, 'no test modules'):
            runner.inventory(missing_root)

    def test_guard_enumerates_again_instead_of_trusting_allocator(self):
        allocation = self.allocation()
        self.write(ROOTS[0], 'test_added.py', PASSING)
        with self.assertRaisesRegex(ValueError, 'missing'):
            runner.guard(self.root, allocation)

    def test_allocator_rejects_duplicate_inventory(self):
        inventory = runner.inventory(self.root)
        inventory[ROOTS[0]].append(inventory[ROOTS[0]][0])
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            runner.allocate(inventory)

    def test_execution_reconciliation_rejects_missing_duplicate_and_unknown(self):
        selected = [ROOTS[0] + '/test_awf.py']
        runner.reconcile(selected, selected)
        for executed in ([], selected * 2, ['unknown.py']):
            with self.subTest(executed=executed), self.assertRaisesRegex(ValueError, 'execution'):
                runner.reconcile(selected, executed)

    def test_list_checks_all_shards_without_importing_or_spawning(self):
        for suite in ROOTS:
            self.write(suite, 'test_awf.py', 'raise RuntimeError("must not import")\n')
        for shard in runner.SHARDS:
            with self.subTest(shard=shard), mock.patch.object(runner.subprocess, 'run') as child:
                with mock.patch('sys.stdout', new_callable=io.StringIO) as output:
                    self.assertEqual(0, runner.main(['--root', str(self.root), '--shard', str(shard), '--list']))
                child.assert_not_called()
                record = json.loads(output.getvalue())
                self.assertEqual('selected', record['event'])
                self.assertEqual(shard, record['shard'])
                self.assertEqual(self.allocation(), runner.allocate(runner.inventory(self.root)))

    def test_all_cli_shards_cover_each_module_once(self):
        for suite in ROOTS:
            self.write(suite, 'test_second.py', PASSING)
        selected = []
        for shard in runner.SHARDS:
            completed = self.invoke(shard, '--list')
            self.assertEqual(0, completed.returncode, completed.stderr)
            record, = self.events(completed, 'selected')
            selected.extend(path for paths in record['modules'].values() for path in paths)
        expected = [p for paths in runner.inventory(self.root).values() for p in paths]
        self.assertCountEqual(expected, selected)
        self.assertEqual(len(selected), len(set(selected)))

    def test_invalid_cli_shard_fails(self):
        for shard in (-1, 14):
            completed = self.invoke(shard, '--list')
            self.assertNotEqual(0, completed.returncode)
            self.assertIn('invalid choice', completed.stderr)

    def test_separate_interpreters_preserve_colliding_imports_and_repo_cwd(self):
        (self.root / 'project_helper.py').write_text('VALUE = "repository root"\n', encoding='utf-8')
        for index, suite in enumerate(ROOTS):
            self.write(suite, 'helper.py', f'VALUE = {index}\n')
            self.write(suite, 'test_awf.py',
                       'import unittest, helper, project_helper\nfrom pathlib import Path\n'
                       'class Example(unittest.TestCase):\n'
                       '    def test_example(self):\n'
                       f'        self.assertEqual({index}, helper.VALUE)\n'
                       '        self.assertEqual("repository root", project_helper.VALUE)\n'
                       f'        self.assertEqual(Path({str(self.root)!r}).resolve(), Path.cwd().resolve())\n')
        records = []
        for shard in (1, 4, 2, 5):
            completed = self.invoke(shard)
            self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
            self.assertEqual('selected', json.loads(completed.stdout.splitlines()[0])['event'])
            observed = self.events(completed, 'suite_result')
            self.assertEqual(list(ROOTS), [r['suite'] for r in observed])
            records.extend(r for r in observed if r['executed'])
            modules = self.events(completed, 'module_result')
            self.assertCountEqual([p for r in observed for p in r['executed']],
                                  [m['path'] for m in modules])
            self.assertTrue(all(m['tests_run'] == 1 and m['seconds'] >= 0 for m in modules))
        self.assertEqual(list(ROOTS), [r['suite'] for r in records])
        for record in records:
            self.assertEqual([record['suite'] + '/test_awf.py'], record['executed'])
            self.assertEqual(1, record['tests_run'])

    def test_module_hooks_and_fixtures_use_standard_discovery(self):
        self.write(ROOTS[0], 'test_awf.py', '''import unittest
READY = False
def setUpModule():
    global READY
    READY = True
def tearDownModule():
    assert READY
class HookCase(unittest.TestCase):
    def check_hook(self):
        self.assertTrue(READY)
def load_tests(loader, tests, pattern):
    assert pattern == 'test*.py'
    return unittest.TestSuite([HookCase('check_hook')])
''')
        completed = self.invoke()
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertIn('check_hook', completed.stderr)

    def test_nested_packages_are_discovered(self):
        self.write(ROOTS[0], 'package/__init__.py', '')
        nested = self.write(ROOTS[0], 'package/test_nested.py', PASSING)
        shard = next(i for i, paths in self.allocation()[ROOTS[0]].items() if nested in paths)
        completed = self.invoke(shard)
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertIn('package.test_nested', completed.stderr)

    def test_unselected_modules_are_not_imported(self):
        self.write(ROOTS[0], 'test_z.py', 'raise RuntimeError("unselected")\n')
        completed = self.invoke()
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertNotIn('unselected', completed.stderr)

    def test_other_selected_modules_continue_after_failure(self):
        self.write(ROOTS[0], 'test_a.py', PASSING.replace('assertTrue(True)', 'fail("first module failed")'))
        self.write(ROOTS[0], 'test_b.py', PASSING)
        for name in ('test_c.py', 'test_d.py', 'test_e.py'):
            self.write(ROOTS[0], name, PASSING)
        self.write(ROOTS[0], 'test_z.py', PASSING.replace('self.assertTrue(True)', 'print("later module ran")'))
        completed = self.invoke(11)
        self.assertNotEqual(0, completed.returncode)
        self.assertIn('first module failed', completed.stderr)
        self.assertIn('later module ran', completed.stdout)

    def test_genuine_empty_shard_does_not_fail_or_import_modules(self):
        completed = self.invoke(0)
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertEqual(4, len(self.events(completed, 'suite_result')))
        self.assertTrue(all(r['executed'] == [] and r['tests_run'] == 0
                            for r in self.events(completed, 'suite_result')))

    def test_failure_import_error_hook_error_and_empty_discovery_stay_failures(self):
        cases = (
            ('assertion', PASSING.replace('assertTrue(True)', 'fail("fixture failure")'), 'fixture failure'),
            ('import', 'raise ImportError("fixture import")\n', 'fixture import'),
            ('hook', PASSING + '\ndef load_tests(*args):\n    raise RuntimeError("fixture hook")\n', 'fixture hook'),
            ('empty', 'VALUE = 1\n', 'empty discovery'),
            ('omitted', PASSING, 'execution'),
        )
        for name, source, message in cases:
            with self.subTest(case=name):
                target = 'orphan/test_awf.py' if name == 'omitted' else 'test_awf.py'
                root = ROOTS[0]
                # The orphan module is selected but not importable by discovery.
                selected = self.write(root, target, source)
                shard = next(i for i, paths in self.allocation()[root].items() if selected in paths)
                completed = self.invoke(shard)
                self.assertNotEqual(0, completed.returncode, completed.stdout + completed.stderr)
                self.assertIn(message, completed.stdout + completed.stderr)
                self.assertTrue(any(r['suite'] == ROOTS[-1] for r in self.events(completed, 'suite_result')))

    def test_explicit_unittest_skip_remains_visible(self):
        self.write(ROOTS[0], 'test_awf.py', 'import unittest\nraise unittest.SkipTest("explicit fixture skip")\n')
        completed = self.invoke()
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertIn('explicit fixture skip', completed.stderr)

    def test_module_fixture_skip_remains_visible(self):
        self.write(ROOTS[0], 'test_awf.py', PASSING +
                   '\ndef setUpModule():\n    raise unittest.SkipTest("fixture setup skip")\n')
        completed = self.invoke()
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertIn('fixture setup skip', completed.stderr)

    def test_suite_with_cases_that_does_not_execute_them_fails(self):
        self.write(ROOTS[0], 'test_awf.py', PASSING + '''
class HollowSuite(unittest.TestSuite):
    def run(self, result, debug=False):
        return result
def load_tests(loader, tests, pattern):
    return HollowSuite([Example('test_example')])
''')
        completed = self.invoke()
        self.assertNotEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertIn('empty execution', completed.stderr)

    def test_nonzero_child_exit_is_propagated_and_later_suites_continue(self):
        self.write(ROOTS[0], 'test_awf.py', 'import os\nos._exit(7)\n')
        completed = self.invoke()
        self.assertEqual(7, completed.returncode, completed.stdout + completed.stderr)
        self.assertIn('missing suite_result', completed.stderr)
        self.assertEqual(3, len(self.events(completed, 'suite_result')))

    def test_zero_child_exit_without_execution_evidence_fails(self):
        self.write(ROOTS[0], 'test_awf.py', 'import os\nos._exit(0)\n')
        completed = self.invoke()
        self.assertNotEqual(0, completed.returncode)
        self.assertIn('missing suite_result', completed.stderr)

    def test_parent_rejects_omitted_execution_record_and_child_launch_error(self):
        def fake_child(command, **kwargs):
            suite = command[command.index('--_suite') + 1]
            record = dict(event='suite_result', suite=suite, executed=[], discovered=[],
                          tests_run=1, successful=True)
            return subprocess.CompletedProcess(command, 0, json.dumps(record) + '\n', '')
        for effect in (fake_child, OSError('fixture launch error')):
            with self.subTest(effect=effect), mock.patch.object(runner.subprocess, 'run', side_effect=effect) as child:
                with mock.patch('sys.stdout', new_callable=io.StringIO), mock.patch('sys.stderr', new_callable=io.StringIO):
                    self.assertNotEqual(0, runner.main(['--root', str(self.root), '--shard', '1']))
                self.assertEqual(4, child.call_count)

    def test_allowlisted_empty_helper_is_selected_and_zero_count_is_recorded(self):
        # Keep the unrelated portable fixture off the helper's new shard.
        (self.root / ROOTS[3] / 'test_awf.py').unlink()
        self.write(ROOTS[3], 'test_isolated_fixture.py', PASSING)
        for name in ('test_awf36_automation_fixtures.py', 'test_reporting_fixtures.py'):
            with self.subTest(helper=name):
                helper = self.write(ROOTS[0], name, 'VALUE = 1\n')
                allocation = self.allocation()
                shard = next(index for index, paths in allocation[ROOTS[0]].items() if helper in paths)
                completed = self.invoke(shard)
                self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
                record = next(r for r in self.events(completed, 'suite_result') if r['suite'] == ROOTS[0])
                self.assertEqual([helper], record['discovered'])
                self.assertEqual([helper], record['executed'])
                self.assertEqual(0, record['tests_run'])
                self.assertEqual({helper: 0}, record.get('zero_test_modules'))
                module, = self.events(completed, 'module_result')
                self.assertEqual(helper, module['path'])
                self.assertEqual(0, module['tests_run'])
                (self.root / helper).unlink()

    def test_non_allowlisted_empty_module_still_raises(self):
        for suite, name in ((ROOTS[0], 'test_awf.py'),
                            (ROOTS[1], 'test_awf36_automation_fixtures.py'),
                            (ROOTS[0], 'nested/test_awf36_automation_fixtures.py'),
                            (ROOTS[1], 'test_reporting_fixtures.py'),
                            (ROOTS[0], 'nested/test_reporting_fixtures.py')):
            with self.subTest(suite=suite, name=name):
                path = self.write(suite, name, 'VALUE = 1\n')
                loader = runner.SelectedLoader(self.root, [path])
                with mock.patch.object(unittest.TestLoader, '_find_test_path',
                                       return_value=(unittest.TestSuite(), False)):
                    with self.assertRaisesRegex(ValueError, 'empty discovery for selected module'):
                        loader._find_test_path(str(self.root / path), 'test*.py')

    def test_allowlisted_helpers_cannot_hide_nonempty_failing_tests(self):
        for name in ('test_awf36_automation_fixtures.py', 'test_reporting_fixtures.py'):
            with self.subTest(helper=name):
                helper = self.write(ROOTS[0], name, PASSING.replace('assertTrue(True)',
                                    'fail("nonempty helper failure")'))
                shard = next(i for i, paths in self.allocation()[ROOTS[0]].items() if helper in paths)
                completed = self.invoke(shard)
                self.assertNotEqual(0, completed.returncode)
                self.assertIn('nonempty helper failure', completed.stderr)
                (self.root / helper).unlink()

    def test_helper_is_imported_before_consumer_suite_is_loaded(self):
        helper = self.write(ROOTS[0], 'test_awf36_automation_fixtures.py',
                            'import test_awf36_controller_automation as consumer\nconsumer.READY = True\n')
        consumer = self.write(ROOTS[0], 'test_awf36_controller_automation.py',
                              PASSING.replace('self.assertTrue(True)', 'self.assertTrue(READY)') +
                              '\nREADY = False\ndef load_tests(loader, tests, pattern):\n'
                              '    if not READY:\n        raise AssertionError("helper was not imported first")\n'
                              '    return tests\n')
        allocation = self.allocation()
        shard = next(index for index, paths in allocation[ROOTS[0]].items() if consumer in paths)
        self.assertNotIn(helper, allocation[ROOTS[0]][shard])
        completed = self.invoke(shard)
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        record = next(r for r in self.events(completed, 'suite_result') if r['suite'] == ROOTS[0])
        self.assertEqual([consumer], record['executed'])
        self.assertEqual(1, record['tests_run'])
        self.assertEqual({}, record.get('zero_test_modules'))

    def test_consumer_without_helper_uses_normal_discovery(self):
        consumer = self.write(ROOTS[0], 'test_awf36_controller_automation.py', PASSING)
        allocation = self.allocation()
        shard = next(index for index, paths in allocation[ROOTS[0]].items() if consumer in paths)
        completed = self.invoke(shard)
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        record = next(r for r in self.events(completed, 'suite_result') if r['suite'] == ROOTS[0])
        self.assertEqual([consumer], record['executed'])
        self.assertEqual(1, record['tests_run'])

    def test_allowlisted_helper_with_hollow_nonempty_suite_still_fails(self):
        helper = self.write(ROOTS[0], 'test_awf36_automation_fixtures.py', PASSING + '''
class HollowSuite(unittest.TestSuite):
    def run(self, result, debug=False):
        return result
def load_tests(loader, tests, pattern):
    return HollowSuite([Example('test_example')])
''')
        allocation = self.allocation()
        shard = next(index for index, paths in allocation[ROOTS[0]].items() if helper in paths)
        completed = self.invoke(shard)
        self.assertNotEqual(0, completed.returncode)
        self.assertIn('empty execution', completed.stderr)

    def test_installed_self_test_is_excluded_and_accounted_for_by_guard(self):
        excluded = self.write(ROOTS[1], 'test_installed_self_test.py', 'raise AssertionError("must not import")\n')
        self.assertIn(excluded, runner.inventory(self.root)[ROOTS[1]])
        allocation = self.allocation()
        selected = [path for paths in allocation[ROOTS[1]].values() for path in paths]
        self.assertNotIn(excluded, selected)
        runner.guard(self.root, allocation)
        allocation[ROOTS[1]][0].append(excluded)
        with self.assertRaisesRegex(ValueError, 'unknown'):
            runner.guard(self.root, allocation)

    def test_all_shards_cover_inventory_minus_recorded_exclusion_exactly_once(self):
        excluded = self.write(ROOTS[1], 'test_installed_self_test.py', 'raise AssertionError("must not import")\n')
        for suite in ROOTS:
            for index in range(13):
                self.write(suite, f'test_extra_{index:02}.py', PASSING)
        selected = []
        for shard in runner.SHARDS:
            completed = self.invoke(shard, '--list')
            self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
            record, = self.events(completed, 'selected')
            self.assertEqual([excluded], record.get('excluded'))
            selected.extend(path for paths in record['modules'].values() for path in paths)
        expected = [path for paths in runner.inventory(self.root).values() for path in paths if path != excluded]
        self.assertCountEqual(expected, selected)
        self.assertEqual(len(selected), len(set(selected)))


if __name__ == '__main__':
    unittest.main()
