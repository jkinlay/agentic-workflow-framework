#!/usr/bin/env python3
"""Run one of fourteen deterministic Windows unittest shards.

From the repository root: python -B scripts/run_windows_unittests.py --shard 0
Add --list to guard all allocations and print this shard without importing tests.
Paths are repository-relative POSIX strings. Measured heavy modules have fixed
owners in HEAVY_MODULE_SHARDS; every other module uses the unsigned big-endian
SHA-256 of its UTF-8 path modulo twelve. New measured owners use shards 12 and 13;
adding a path cannot move existing paths.
Each shard's paths are sorted by Unicode code point. Modules in WINDOWS_CASE_SPLITS
are the only exceptions to whole-module
sharding: each is selected in both of its shards, and each shard runs a fixed,
disjoint half of its test cases (the named first half, or everything else).
Each suite uses a fresh interpreter, the repository cwd and its Linux CI
discovery top-level contract. Selection is logged before any child is launched;
discovery and completed module-suite records must match it exactly.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest


SUITES = ('.agentic/tests', 'scripts/tests', 'global/awf/tests',
          'global/awf-portable/tests')
EXPLICIT_TOP = frozenset(SUITES[:2])
SHARDS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13)
# Preserve the existing hash allocation; extra shards have measured fixed owners.
HASH_SHARD_COUNT = 12
# test_upgrade_matrix exceeded the Windows job budget on Python 3.13.
# Split it by test method: shard 1 runs UPGRADE_MATRIX_FIRST_HALF and shard 8 runs the rest
# (about 943 s and 922 s of the 1865 s measured on 3.13 locally;
# Windows 3.12 CI measured 1042 s and 1185 s). Keep the existing halves.
UPGRADE_MATRIX = '.agentic/tests/test_upgrade_matrix.py'
UPGRADE_MATRIX_FIRST_HALF = frozenset({
    'test_complete_ledger_schema_rejects_changed_column_and_missing_index',
    'test_direct_and_chained_real_fixture_upgrades_are_byte_identical',
    'test_fixture_blobs_are_stored_byte_exactly_by_git',
    'test_fixture_storage_is_exact_deduplicated_and_under_ten_mb',
    'test_full_contract_validation_archives_exact_key_critic_counterexample',
    'test_legacy_identification_ignores_installation_level_identifiers',
    'test_materializer_uses_owner_values_comments_and_both_line_endings',
    'test_other_refusals_and_dry_run_use_real_fixture_and_write_nothing',
    'test_real_fixture_modified_managed_file_reports_both_hashes_and_changes_nothing',
    'test_schema_invalid_operating_refuses_before_any_write',
    'test_shipped_194_routing_ledger_migrates_exact_schema_and_preserves_rows',
    'test_shipped_table_matches_every_real_fixture',
    'test_state_compatibility_is_listed_for_every_adjacent_step',
})
SPLIT_MODULES = {UPGRADE_MATRIX: ((1, 8), UPGRADE_MATRIX_FIRST_HALF)}
# On e02126b0, hosted Windows shard 9 took 55/60+/60+ minutes on
# Python 3.11/3.12/3.13; 3.12 and 3.13 hit the unchanged 60-minute limit.
# Shards 0-11 took, in the same Python-version order (minutes):
# 0 33/38/31, 1 19/19/19, 2 39/39/40, 3 34/42/29, 4 57/36/56,
# 5 35/43/34, 6 43/35/35, 7 34/35/26, 8 18/18/14, 9 55/60+/60+,
# 10 53/42/52, 11 28/35/30. Owner decision, 30 November: split 9 and 8.
# Keep the original adopter-configuration case on 9; run the new O3 shared-owner
# isolation case on 8. This changes no other measured module or upgrade half.
INSTALLED_ADOPTER_CONFIGURATION = 'scripts/tests/test_installed_adopter_configuration.py'
# Keep Windows unit-case splits separate from SPLIT_MODULES: the installed
# self-test planner consumes that shared table with its own nine-shard policy.
# Owner decision, 4 December: split Jira owner-policy methods across two shards
# and relocate an existing shard-8 split portion. No per-case elapsed times were
# recorded: name the first 37 sorted class-qualified cases; the complement
# contains the other 37, including tests inherited by distinct classes.
# Move only the O3 adopter half from 8 to 12; upgrade halves remain on 1 and 8.
JIRA_OWNER_POLICY = '.agentic/tests/test_awf307_jira_owner_policy.py'
JIRA_OWNER_POLICY_FIRST_HALF = frozenset({
    'JiraBatchClosurePolicyTests.test_a_contract_and_keyword_both_required',
    'JiraBatchClosurePolicyTests.test_adapter_without_controller_context_keeps_refusal',
    'JiraBatchClosurePolicyTests.test_ambiguous_multiple_worktrees_cannot_choose_policy',
    'JiraBatchClosurePolicyTests.test_b_complete_latest_actor_and_provider_time_required',
    'JiraBatchClosurePolicyTests.test_both_opt_outs_coexist_without_rootless_global_lift',
    'JiraBatchClosurePolicyTests.test_both_opt_outs_preserve_instrumented_non_done_history',
    'JiraBatchClosurePolicyTests.test_c_readable_complete_identity_bound_journal_required',
    'JiraBatchClosurePolicyTests.test_callback_cannot_substitute_the_shared_closure_provider',
    'JiraBatchClosurePolicyTests.test_d_attempted_or_unknown_batch_intent_keeps_hold',
    'JiraBatchClosurePolicyTests.test_d_batch_held_before_write_does_not_block_owner_closure',
    'JiraBatchClosurePolicyTests.test_different_controller_account_refuses',
    'JiraBatchClosurePolicyTests.test_drift_refuses',
    'JiraBatchClosurePolicyTests.test_e_inflight_ordinary_claim_keeps_ticket_held',
    'JiraBatchClosurePolicyTests.test_e_live_issue_writer_cannot_be_reconciled',
    'JiraBatchClosurePolicyTests.test_empty_history_refuses_shared_actor_but_preserves_distinct_owner',
    'JiraBatchClosurePolicyTests.test_epics_never_transition_under_opt_out',
    'JiraBatchClosurePolicyTests.test_explicit_host_root_supports_multiple_worktrees',
    'JiraBatchClosurePolicyTests.test_feature_ref_cannot_enable_exception',
    'JiraBatchClosurePolicyTests.test_missing_operation_history_stays_held',
    'JiraBatchClosurePolicyTests.test_null_preserves_distinct_owner_closure',
    'JiraBatchClosurePolicyTests.test_null_preserves_same_actor_refusal_message',
    'JiraBatchClosurePolicyTests.test_policy_drift_after_adapter_read_refuses_before_retention',
    'JiraBatchClosurePolicyTests.test_recovery_abandoned_intent_never_counts_as_owner_closure',
    'JiraBatchClosurePolicyTests.test_recovery_never_counts_an_attempted_or_unknown_done',
    'JiraBatchClosurePolicyTests.test_retained_adapter_reobserves_same_complete_history',
    'JiraBatchClosurePolicyTests.test_returned_annotation_cannot_mutate_the_accepted_policy_pin',
    'JiraBatchClosurePolicyTests.test_supplied_working_feature_policy_never_enables',
    'JiraBatchClosurePolicyTests.test_unenrolled_host_policy_root_refuses',
    'JiraBatchClosurePolicyTests.test_working_file_cannot_enable_default_policy_exception',
    'JiraConfigurationTests.test_exact_account_warns_without_authority',
    'JiraConfigurationTests.test_invalid_accounts_refuse',
    'JiraConfigurationTests.test_null_and_absent_keep_reports',
    'JiraControllerPolicyTests.test_a_contract_and_keyword_both_required',
    'JiraControllerPolicyTests.test_adapter_without_controller_context_keeps_refusal',
    'JiraControllerPolicyTests.test_ambiguous_multiple_worktrees_cannot_choose_policy',
    'JiraControllerPolicyTests.test_b_complete_latest_actor_and_provider_time_required',
    'JiraControllerPolicyTests.test_both_opt_outs_coexist_without_rootless_global_lift',
})
WINDOWS_CASE_SPLITS = {
    **SPLIT_MODULES,
    JIRA_OWNER_POLICY: ((10, 13), JIRA_OWNER_POLICY_FIRST_HALF),
    INSTALLED_ADOPTER_CONFIGURATION: ((9, 12), frozenset({
        'test_installed_tests_pass_with_non_default_adopter_configuration',
    })),
}
# AWF-327: measured rebalance from PR 322 run 47143119495 (3 December).
# For each original shard, scale hosted 3.11 module_result seconds to the
# slowest supplied job duration or its full logged elapsed time (rounded up
# to seconds), including job overhead.
# Shards 5/6 have no hosted events: use their relative Windows module times
# from the same candidate's full local run, scaled to 2908/3605 hosted seconds.
# Local runs were loaded: use other local timings only as relative crosschecks.
# The supplied main comparison log contains selection only, no elapsed events.
# Ignore PR-only modules for assignment, reserving their measured 32.32 minutes
# on their unchanged hash owners for roughly 174 incoming tests.
# Before, slowest-version estimated minutes for shards 0-11 (base modules):
# 38.50, 49.68, 44.97, 49.79, 53.54, 45.64, 44.58, 43.22, 58.82, 49.81, 56.14, 49.02.
# Total 583.67 minutes cannot fit 12*45. Thirteen leaves only 1.33 minutes,
# insufficient for the incoming tests; fourteen preserves their headroom.
# After, estimated base minutes for shards 0-13:
# 44.77, 34.42, 43.61, 43.65, 44.54, 41.23, 28.72, 44.73, 44.29, 42.17, 43.29, 41.30, 44.35, 42.65.
# Including the incoming reserve (not assigned on this base):
# 44.77, 43.85, 43.91, 43.65, 44.54, 44.06, 44.23, 44.73, 44.29, 43.85, 43.52, 43.65, 44.35, 42.65.
# Maximum falls from 58.82 to 44.77 minutes (rounded upward); total headroom
# below 45 minutes is 46.34 minutes, 14.02 after the incoming reserve.
# Estimates require fresh hosted confirmation: cancelled shard 6 is censored,
# load/version effects vary, and the Jira split is balanced by case count.
# Keep the unchanged 60-minute timeout and installed nine-shard planner.
HEAVY_MODULE_SHARDS = {
    '.agentic/tests/test_adoption_status.py': 5,
    '.agentic/tests/test_awf117_provenance_gate.py': 6,
    '.agentic/tests/test_awf238_legacy_receipt.py': 10,
    '.agentic/tests/test_awf238_migration_identity.py': 7,
    '.agentic/tests/test_awf238_owner_boundary.py': 2,
    '.agentic/tests/test_awf238_pre_f3.py': 9,
    '.agentic/tests/test_awf238_pre_review.py': 11,
    '.agentic/tests/test_awf238_retained_adoption.py': 5,
    '.agentic/tests/test_awf238_same_version_identity.py': 9,
    '.agentic/tests/test_awf238_second_look.py': 1,
    '.agentic/tests/test_awf238_third_look.py': 5,
    '.agentic/tests/test_awf242_pre_a10.py': 0,
    '.agentic/tests/test_awf242_pre_a4.py': 0,
    '.agentic/tests/test_awf242_pre_a7.py': 0,
    '.agentic/tests/test_awf242_pre_a9.py': 7,
    '.agentic/tests/test_awf242_refresh_review.py': 6,
    '.agentic/tests/test_awf242_settings_pr.py': 1,
    '.agentic/tests/test_awf242_settings_second_look.py': 2,
    '.agentic/tests/test_awf243_operator_recovery.py': 11,
    '.agentic/tests/test_awf243_review_regressions.py': 8,
    '.agentic/tests/test_awf244_controller_wiring.py': 7,
    '.agentic/tests/test_awf244_policy_rules.py': 11,
    '.agentic/tests/test_awf244_recovery.py': 11,
    '.agentic/tests/test_awf244_settings_pr.py': 13,
    '.agentic/tests/test_awf244_window_regressions.py': 11,
    '.agentic/tests/test_awf307_authorization_owner_policy.py': 10,
    '.agentic/tests/test_awf307_combined_visibility.py': 10,
    '.agentic/tests/test_awf307_controller_owner_policy.py': 3,
    '.agentic/tests/test_awf307_excluded_refusal_proofs.py': 4,
    '.agentic/tests/test_awf307_gates_owner_policy.py': 6,
    '.agentic/tests/test_awf307_jira_owner_policy.py': 10,
    '.agentic/tests/test_awf307_jira_production_counts.py': 1,
    '.agentic/tests/test_awf307_jira_whole_repository.py': 3,
    '.agentic/tests/test_awf307_o1c_regressions.py': 8,
    '.agentic/tests/test_awf307_queue_owner_policy.py': 2,
    '.agentic/tests/test_awf307_review_completion_owner_policy.py': 7,
    '.agentic/tests/test_awf307_sync2_regressions.py': 1,
    '.agentic/tests/test_bootstrap_configuration.py': 0,
    '.agentic/tests/test_continuous_controller_planning.py': 3,
    '.agentic/tests/test_controller_switches_195.py': 9,
    '.agentic/tests/test_five_slot_acceleration.py': 7,
    '.agentic/tests/test_heavy_validation.py': 8,
    '.agentic/tests/test_host_process.py': 6,
    '.agentic/tests/test_integration_queue.py': 4,
    '.agentic/tests/test_module_import_isolation.py': 12,
    '.agentic/tests/test_provenance.py': 11,
    '.agentic/tests/test_provision_runtime.py': 0,
    '.agentic/tests/test_publication.py': 6,
    '.agentic/tests/test_reference_controller_adapter_install.py': 0,
    '.agentic/tests/test_reporting_boundary.py': 2,
    '.agentic/tests/test_reporting_e10_regressions.py': 11,
    '.agentic/tests/test_reporting_e11_regressions.py': 3,
    '.agentic/tests/test_reporting_e12_regressions.py': 7,
    '.agentic/tests/test_reporting_e13_regressions.py': 1,
    '.agentic/tests/test_reporting_e16_regressions.py': 5,
    '.agentic/tests/test_reporting_e17_regressions.py': 6,
    '.agentic/tests/test_reporting_e3_regressions.py': 1,
    '.agentic/tests/test_reporting_e4_regressions.py': 7,
    '.agentic/tests/test_reporting_e6_regressions.py': 9,
    '.agentic/tests/test_reporting_e7_regressions.py': 3,
    '.agentic/tests/test_reporting_e9_regressions.py': 1,
    '.agentic/tests/test_reporting_owner_admission.py': 2,
    '.agentic/tests/test_reporting_policy_review.py': 11,
    '.agentic/tests/test_reporting_settings_pr.py': 5,
    '.agentic/tests/test_reporting_timing.py': 7,
    '.agentic/tests/test_reporting_wiring.py': 10,
    '.agentic/tests/test_review_first_draft194.py': 0,
    '.agentic/tests/test_review_policy.py': 3,
    '.agentic/tests/test_upgrade_195.py': 1,
    '.agentic/tests/test_upgrade_195_preservation.py': 0,
    '.agentic/tests/test_upgrade_195_recovery.py': 4,
    '.agentic/tests/test_upgrade_196_budgeting.py': 0,
    '.agentic/tests/test_upgrade_journal.py': 11,
    '.agentic/tests/test_windows_diagnostics.py': 0,
    'scripts/tests/test_ac42_e2e.py': 8,
    'scripts/tests/test_adoptable_source.py': 8,
    'scripts/tests/test_fresh_bootstrap.py': 4,
    'scripts/tests/test_installed_adopter_configuration.py': 9,
    'scripts/tests/test_publish_release.py': 2,
    'scripts/tests/test_self_test_review.py': 9,
    'scripts/tests/test_upgrade_197_qualification.py': 3,
}
ZERO_TEST_MODULES = frozenset({
    '.agentic/tests/test_awf36_automation_fixtures.py',
    # The stacked reporting suite's network/owner fixture helper has no cases.
    '.agentic/tests/test_reporting_fixtures.py',
})
# The installed-runtime acceptance suite has its own CI job and budget.
EXCLUDED_MODULES = frozenset({'scripts/tests/test_installed_self_test.py'})
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".agentic/lib"))

from agentic.child_process import child_env  # noqa: E402
from agentic import self_test_shards  # noqa: E402


def inventory(root):
    """Enumerate all test_*.py files, independently of unittest discovery."""
    root = Path(root).resolve()
    modules = {}
    for suite in SUITES:
        start = root / suite
        if not start.is_dir():
            raise ValueError(f'missing suite root: {suite}')
        paths = []
        def walk_error(error):
            raise error
        for directory, _, names in os.walk(start, onerror=walk_error):
            for name in names:
                if name.startswith('test_') and name.endswith('.py'):
                    paths.append((Path(directory) / name).relative_to(root).as_posix())
        if not paths:
            raise ValueError(f'no test modules in suite root: {suite}')
        modules[suite] = sorted(paths)
    return modules


def allocate(modules):
    """Assign fixed heavy owners, otherwise a stable hash of the whole path."""
    allocation = {}
    for suite, paths in modules.items():
        if len(paths) != len(set(paths)):
            raise ValueError(f'duplicate inventory paths: {suite}')
        ordered = sorted(path for path in paths if path not in EXCLUDED_MODULES)
        shards = {shard: [] for shard in SHARDS}
        for path in ordered:
            if path in WINDOWS_CASE_SPLITS:
                for shard in WINDOWS_CASE_SPLITS[path][0]:
                    shards[shard].append(path)
            else:
                shard = HEAVY_MODULE_SHARDS.get(path)
                if shard is None:
                    shard = int.from_bytes(hashlib.sha256(path.encode('utf-8')).digest(), 'big') % HASH_SHARD_COUNT
                shards[shard].append(path)
        allocation[suite] = {shard: sorted(paths) for shard, paths in shards.items()}
    return allocation


def guard(root, allocation):
    """Re-enumerate disk and reject incomplete, duplicate or invalid ownership."""
    expected = inventory(root)
    if set(allocation) != set(SUITES):
        raise ValueError('suite allocations do not match suite roots')
    for suite in SUITES:
        shards = allocation[suite]
        if (set(shards) != set(SHARDS)
                or any(type(index) is not int for index in shards)):
            raise ValueError(f'invalid shard indices: {suite}')
        counts = Counter(path for paths in shards.values() for path in paths)
        duplicate = sorted(path for path, count in counts.items() if count != copies(path))
        misplaced = sorted(path for path in WINDOWS_CASE_SPLITS if path in counts
                           and {index for index, paths in shards.items() if path in paths}
                           != set(WINDOWS_CASE_SPLITS[path][0]))
        included = set(expected[suite]) - EXCLUDED_MODULES
        unknown = sorted(set(counts) - included)
        missing = sorted(included - set(counts))
        if duplicate or unknown or missing or misplaced:
            raise ValueError(f'{suite}: duplicate={duplicate}, unknown={unknown}, '
                             f'missing={missing}, misplaced={misplaced}')


def copies(path):
    """A split module is selected once in each of its shards; others once."""
    return len(WINDOWS_CASE_SPLITS[path][0]) if path in WINDOWS_CASE_SPLITS else 1


def flatten(tests):
    for test in tests:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


def split_cases(path, tests, shard):
    """Return this shard's fixed, disjoint half of a split module's cases."""
    shards, first_half = WINDOWS_CASE_SPLITS[path]
    cases = sorted(flatten(tests), key=lambda case: case.id())
    if any(type(case).__module__ == 'unittest.loader' for case in cases):
        # Import errors and module-level skips stay visible in both shards.
        return tests
    names = [f'{type(case).__qualname__}.{case._testMethodName}' for case in cases]
    if len(names) != len(set(names)):
        raise ValueError(f'{path}: split test names are not unique')
    # Legacy upgrade/adopter selectors stay method-only so the installed
    # planner and their shard assignments remain unchanged. Resolve them to
    # qualified identities before partitioning; Jira selectors are qualified.
    methods = [case._testMethodName for case in cases]
    qualified_first_half = {name for name, method in zip(names, methods)
                            if name in first_half or method in first_half}
    absent = sorted(first_half - set(names) - set(methods))
    if absent:
        raise ValueError(f'{path}: split names not discovered: {absent}')
    if not set(names) - qualified_first_half:
        raise ValueError(f'{path}: split second half is empty')
    first = shards.index(shard) == 0
    return unittest.TestSuite([case for case, name in zip(cases, names)
                               if (name in qualified_first_half) == first])


def reconcile(selected, executed):
    """Require exactly one execution record for each selected module."""
    if Counter(selected) != Counter(executed) or len(executed) != len(set(executed)):
        raise ValueError(f'execution mismatch: selected={selected}, recorded={executed}')


class RecordedSuite(unittest.TestSuite):
    """Record a module only after its discovered suite has returned."""

    def __init__(self, tests, path, executed):
        super().__init__([tests])
        self.path = path
        self.executed = executed
        self.allowed_empty = path in ZERO_TEST_MODULES and tests.countTestCases() == 0

    def run(self, result, debug=False):
        started = time.monotonic()
        before = (result.testsRun, len(result.errors), len(result.skipped))
        result = super().run(result, debug)
        after = (result.testsRun, len(result.errors), len(result.skipped))
        if before == after and not self.allowed_empty:
            raise ValueError(f'empty execution for selected module: {self.path}')
        self.executed.append(self.path)
        # Parent output is buffered per suite. Carry elapsed time in the record
        # so hosted log timestamps need not be mistaken for module timings.
        print(json.dumps(dict(event='module_result', path=self.path,
                              tests_run=after[0] - before[0],
                              seconds=round(time.monotonic() - started, 3))), flush=True)
        return result


class SelectedLoader(unittest.TestLoader):
    """Filter discovery paths, retaining unittest imports, hooks and fixtures."""

    def __init__(self, root, selected, shard=None):
        super().__init__()
        self.root = root
        self.selected = set(selected)
        self.shard = shard
        self.split_cases = {}
        self.discovered = []
        self.executed = []
        self.zero_test_modules = {}

    def _match_path(self, path, full_path, pattern):
        # TestLoader explicitly provides this seam for alternate matching.
        relative = Path(full_path).relative_to(self.root).as_posix()
        return super()._match_path(path, full_path, pattern) and relative in self.selected

    def _find_test_path(self, full_path, pattern):
        relative = Path(full_path).relative_to(self.root).as_posix()
        if relative in self.selected:
            self_test_shards.load_fixture_prerequisites(self.root, relative)
        # Wrap the suite returned by real discovery, including its import-error
        # or explicit SkipTest cases. Do not guess dotted module names.
        tests, recurse = super()._find_test_path(full_path, pattern)
        if relative in self.selected and tests is not None:
            if tests.countTestCases() == 0:
                if relative not in ZERO_TEST_MODULES:
                    raise ValueError(f'empty discovery for selected module: {relative}')
                self.zero_test_modules[relative] = 0
            if relative in WINDOWS_CASE_SPLITS:
                if self.shard not in WINDOWS_CASE_SPLITS[relative][0]:
                    raise ValueError(f'split module outside its shards: {relative}')
                tests = split_cases(relative, tests, self.shard)
                self.split_cases[relative] = tests.countTestCases()
            self.discovered.append(relative)
            tests = RecordedSuite(tests, relative, self.executed)
        return tests, recurse


def run_suite(root, suite, selected, shard=None):
    """Child entry point: use the suite's existing discovery start/top level."""
    # Match `python -m unittest` from the repository root rather than exposing
    # this script's directory as an extra import location in the child.
    sys.path[0] = str(root)
    loader = SelectedLoader(root, selected, shard)
    if selected:
        kwargs = {'top_level_dir': str(root / suite)} if suite in EXPLICIT_TOP else {}
        tests = loader.discover(str(root / suite), **kwargs)
        result = unittest.TextTestRunner(verbosity=2).run(tests)
        successful = result.wasSuccessful() and not loader.errors
        tests_run = result.testsRun
    else:
        # An empty slice is intentional, unlike a selected module loading zero tests.
        successful, tests_run = True, 0
    reconcile(selected, loader.discovered)
    reconcile(selected, loader.executed)
    print(json.dumps(dict(event='suite_result', suite=suite,
                          discovered=loader.discovered, executed=loader.executed,
                          zero_test_modules=loader.zero_test_modules,
                          split_cases=loader.split_cases,
                          tests_run=tests_run, successful=successful)), flush=True)
    return 0 if successful else 1


def run_shard(root, shard, allocation):
    """Run every suite even after failures, retaining the first nonzero exit."""
    status = 0
    for suite in SUITES:
        selected = allocation[suite][shard]
        command = [sys.executable, '-B', str(Path(__file__).resolve()),
                   '--root', str(root), '--shard', str(shard), '--_suite', suite]
        try:
            child = subprocess.run(command, cwd=root, capture_output=True, text=True,
                                   check=False, env=child_env())
        except OSError as error:
            print(f'{suite}: child launch failed: {error}', file=sys.stderr)
            status = status or 1
            continue
        print(child.stdout, end='', flush=True)
        print(child.stderr, end='', file=sys.stderr, flush=True)
        status = status or child.returncode
        try:
            records = []
            for line in child.stdout.splitlines():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get('event') == 'suite_result':
                    records.append(record)
            if len(records) != 1:
                raise ValueError('missing suite_result or duplicate suite_result records')
            record = records[0]
            if record['suite'] != suite:
                raise ValueError('suite_result has the wrong suite')
            reconcile(selected, record['discovered'])
            reconcile(selected, record['executed'])
            if record['successful'] is not True:
                status = status or 1
        except (KeyError, TypeError, ValueError) as error:
            print(f'{suite}: {error}', file=sys.stderr)
            status = status or 1
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT, help='repository root')
    parser.add_argument('--shard', type=int, choices=SHARDS, required=True)
    parser.add_argument('--list', action='store_true', help='guard and list only; no suite execution')
    parser.add_argument('--_suite', choices=SUITES, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        allocation = allocate(inventory(root))
        guard(root, allocation)
        if args._suite:
            return run_suite(root, args._suite, allocation[args._suite][args.shard], args.shard)
        print(json.dumps(dict(event='selected', shard=args.shard,
                              excluded=sorted(EXCLUDED_MODULES),
                              split={path: dict(shards=list(WINDOWS_CASE_SPLITS[path][0]),
                                                half=WINDOWS_CASE_SPLITS[path][0].index(args.shard))
                                     for suite in SUITES for path in allocation[suite][args.shard]
                                     if path in WINDOWS_CASE_SPLITS},
                              modules={suite: allocation[suite][args.shard] for suite in SUITES})),
              flush=True)
        if args.list:
            return 0
        return run_shard(root, args.shard, allocation)
    except (OSError, ValueError, ImportError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
