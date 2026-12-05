# AWF-229 timeout investigation, slice 1

Baseline `819990fea643100543433f48bd1323a137196ddf`, Windows, Python 3.13.3:
neither original problem reproduced. Eight baseline module runs passed, no
skips. The historical 1,586-second run remains unexplained without its trace.
Git-dependent evidence is diagnostic because sandbox Git overrides are inherited.

## Reproduction

With the assigned interpreter as `PY`, `PIP_NO_INDEX=1`, fresh external
`AWF_STATE_HOME` and system-temp scratch, run twice per module per TEMP/TMP
form (long and verified genuine 8.3). One module runs at a time.

```text
PY -B -m unittest discover -s scripts/tests -t scripts/tests -p test_manifest_conflicts.py -v --durations 0
PY -B -m unittest discover -s .agentic/tests -t .agentic/tests -p test_external_resources_cli.py -v --durations 0
```

Measurement wraps `TextTestRunner(verbosity=2, durations=0)` in
`cProfile.Profile.runcall`, saving cumulative profiles and timestamping each
`Popen.communicate` in `finally`. Profiling overhead is included, discovery
excluded; per-test walls include setup/teardown. Alternatively profile unittest
with `PY -B -m cProfile -s cumulative -m unittest discover ...`.

## Attribution and fix

Manifest module totals, long twice then short twice: **29.244, 30.497;
32.171, 32.451s**. Its 187 serial subprocesses comprise 177 fixture Git calls,
six checkout Python calls and four driver calls. Communicate waits consume
25.261-27.880s; the full-checkout hygiene test takes 19.154-21.513s, including
13.600-15.087s in checkout Python. Slowest fixture Git call: 2.947s.
Fixture/release-generation work dominates; no Git hang was observed.

Three product Git launches were nevertheless unbounded. `manifest_merge_driver`
now uses `run_bounded`, sharing 20 seconds across merge/push, with cleanup
margin inside the existing 30-second caller deadline. Failure prevents push.
No timeout increased.

Injection exposed a Windows cleanup defect: zero active Job accounting can
precede signaled descendant handles. `safeio._WindowsJob.terminate` now holds
verified member handles, terminates only the owned Job and waits for observed
members/accounting within two seconds; observation/overflow failures refuse.

Six regressions fail against baseline (seven cases). Bounded Git alone still failed the
real descendant assertion; the cleanup fix passes it. Injection advances time
after descendant startup, verifying failure, reaped leader, closed pipes,
signaled descendant handle and no push.

External-resource totals: **9.127, 9.002; 8.932, 9.063s**. Four catalog
constructions consume 6.386-6.543s: 292 fresh snapshots cost 3.546-3.747s,
73 meta-validations cost 2.695-2.752s. The cache from `7d2760d7` already works.
Six CLI child waits total 2.434-2.586s; real PowerShell tests take roughly
one second each. No additional product optimization is justified.

## Baseline per-test seconds

L1/L2 = long; S1/S2 = short. Names omit `test_`.

### `test_manifest_conflicts`

| Test | L1 | L2 | S1 | S2 |
| --- | ---: | ---: | ---: | ---: |
| adjacent_disjoint_additions_merge_in_either_order | 1.696 | 1.549 | 1.416 | 1.961 |
| adjacent_disjoint_deletions_merge_in_either_order | 1.376 | 1.492 | 1.905 | 1.573 |
| adjacent_disjoint_modifications_merge_in_either_order | 1.384 | 1.626 | 1.475 | 1.523 |
| check_rejects_missing_stale_and_hand_edited_manifests | 0.041 | 0.031 | 0.037 | 0.026 |
| local_driver_keeps_same_file_conflict_out_of_manifests | 1.035 | 0.949 | 1.125 | 1.056 |
| manifest_check_sequence_leaves_no_bytecode_and_rejects_ignored_residue | 19.154 | 19.986 | 21.444 | 21.513 |
| merge_ref_leaves_up_to_date_pr_unchanged_without_identity | 0.510 | 0.735 | 0.528 | 0.603 |
| merge_ref_still_fails_on_non_manifest_conflict | 1.086 | 1.030 | 1.237 | 1.304 |
| merge_ref_uses_invocation_identity_when_pr_is_behind_main | 1.259 | 1.052 | 0.999 | 1.086 |
| production_sync_merges_and_pushes_without_repository_config | 1.688 | 2.032 | 1.993 | 1.795 |
| render_is_deterministic_conflict_free_and_migrates_old_advisory | 0.010 | 0.009 | 0.008 | 0.008 |
| workflow_disables_bytecode_for_every_python_step | 0.001 | 0.001 | 0.001 | 0.001 |
| workflow_dispatches_authorized_production_manifest_sync | 0.001 | 0.001 | 0.001 | 0.001 |
| workflow_scopes_matrix_concurrency_to_manifest_job | 0.001 | 0.001 | 0.001 | 0.001 |

### `test_external_resources_cli`

| Test | L1 | L2 | S1 | S2 |
| --- | ---: | ---: | ---: | ---: |
| awf101_resolver_preserves_non_windows_behavior | 0.000 | 0.000 | 0.000 | 0.000 |
| awf101_windows_resolver_refuses_unverified_relative_fallback | 0.002 | 0.002 | 0.002 | 0.002 |
| awf124_failed_start_emits_safe_diagnostics_to_stderr | 0.002 | 0.003 | 0.003 | 0.003 |
| awf131_h1_runner_receives_verified_absolute_powershell_with_empty_path | 0.002 | 0.002 | 0.003 | 0.002 |
| awf131_h2_timeout_is_not_classified_as_process_start_failure | 4.706 | 4.594 | 4.551 | 4.562 |
| awf131_h3_missing_child_variables_are_visible_in_diagnostics | 0.934 | 0.892 | 0.908 | 0.911 |
| awf131_success_and_failure_receipts_satisfy_contract | 0.915 | 0.927 | 0.938 | 0.934 |
| awf8_r5_admit_resolves_powershell_with_sanitized_path | 0.957 | 0.949 | 0.926 | 0.938 |
| awf92_windows_resolver_prefers_verified_system_directory | 0.002 | 0.002 | 0.002 | 0.002 |
| real_powershell_admits_temporary_read_only_resource | 0.931 | 1.030 | 0.945 | 1.084 |
| require_needs_host_pin_registry_and_private_mapping | 0.330 | 0.307 | 0.316 | 0.324 |
| validate_registry_and_bounded_scan | 0.344 | 0.292 | 0.336 | 0.299 |

## Targets and owner work

Proposed diagnostic targets: manifest <60s, checkout test <40s, fixture Git
<30s/call; external-resource module <30s, tests <10s. Baseline meets these;
they do not enlarge limits or establish historical causality.

NEEDS_OWNER: `scripts/tests/test_manifest_conflicts.py:44-59,285-346` owns
fixture deadlines/full-copy cost; consider a smaller faithful release fixture,
retaining assertions/deadlines. `.agentic/tests/test_external_resources_cli.py:193,263,266,293`
rebuilds catalogs; test-only reuse could avoid three reloads, preserving all
validations. Neither existing test changed.

Next slice: obtain historical command/trace; profile its
fixture/children on a host without Git overrides. Historical root causes
remain unconfirmed. Proposed review: Tier 3, closure FULL.
