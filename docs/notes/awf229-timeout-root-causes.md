# AWF-229 timeout root causes, slices 1-3

Comparison `819990fea643100543433f48bd1323a137196ddf`, Python 3.13.3,
Windows: neither historical failure reproduces. Git evidence is diagnostic:
sandbox Git overrides are inherited. Risk Tier 3; closure FULL.

## Reproduction and attribution

Use the assigned interpreter as `PY`, `PIP_NO_INDEX=1`, fresh external
`AWF_STATE_HOME`, system-temp scratch and both long/genuine 8.3 TEMP/TMP forms:

```text
PY -B -m unittest discover -s scripts/tests -t scripts/tests -p test_manifest_conflicts.py -v --durations 0
PY -B -m unittest discover -s .agentic/tests -t .agentic/tests -p test_external_resources_cli.py -v --durations 0
PY -B -m unittest discover -s scripts/tests -t scripts/tests -p test_awf229_manifest_timeout.py -v
```

Slice-1 profiling used cProfile around TextTestRunner and timestamped child
communicate calls. Manifest totals: **29.244,30.497;32.171,32.451s** (long;short).
187 launches: 177 Git, six checkout Python, four drivers. Child waits:
25.261-27.880s; checkout test:19.154-21.513s; slowest Git:2.947s.
External-resource totals:**9.127,9.002;8.932,9.063s**. Four catalog constructions:
6.386-6.543s (292 snapshots:3.546-3.747s; 73 meta-validations:2.695-2.752s).
Six CLI waits:2.434-2.586s. Baseline per-test measurements follow.

## What changed historically

Confirmed from Git history through comparison main:

- `0ebfa225` introduced external-resource tests/catalog loading; `959bf91c`
  added timeout/start diagnostics and real PowerShell coverage. `a339b3da`
  subsequently increased one probe/caller timeout; this is historical evidence,
  not this repair. Limits remain unchanged here.
- `7d2760d7` replaced repeated schema meta-validation with byte-keyed caching.
  `7fa681c1` replaced default 64-MiB read requests with size-hinted chunks.
  Both affect every catalog load, including the four in this module.
- Replaying those exact two former branches against today's 73-schema catalog
  (four constructions, one process) took **3.085s** current, **3.490s** old reads,
  **5.726s** uncached checks, **6.332s** both. This confirms redundant validation
  and oversized reads as avoidable costs, not a reproduction of 1,586s.
- `9fbff649` introduced three unbounded product Git launches; `83d0cfbb` added
  invocation identity and the full-checkout fixture. `ad24d247` amended that
  fixture. Neither bounded the product launches; comparison main retains them.

A retained November 6 Python 3.13/shard 3 run identifies `541d8d07`.
From that head to comparison main, both target tests and the merge driver are
byte-identical; caching already existed. `7fa681c1` is the later read-cost fix.
That log reports **378 suite tests in 940.583s**, without module durations;
it does not establish the ticket's 1,586-second measurement.

Most likely: the external-resource historical extreme reflects a host/child
stall amplified by repeated catalog work; the Git timeout reflects serial
full-checkout/child work under contention, with unbounded nested Git preventing
controlled recovery. The persistent code costs and missing bounds are confirmed;
this attribution of the particular historical runs is inferred. The exact
heads/traces for the cited extreme and Git timeout remain unavailable; the
retained run is a comparison, not attribution of those measurements.

## Evidence needed to confirm incident inferences

External-resource extreme: exact source head, original command/environment,
module/test timings, child start/wait/exit trace and catalog profile accounting
for 1,586 seconds and distinguishing stalls from repeated work.

Git timeout: exact head, command/environment, per-test/Git timings, process-tree
trace and timeout/cleanup outcome demonstrating whether checkout work,
contention or nested Git exhausted the deadline. Comparison runs confirm
neither incident.

## Repair and interruption contract

The driver shares an absolute monotonic twenty-second deadline: three seconds
reserved for inspection, with two cleanup seconds inside the remaining budget.
Launch, execution and cleanup all debit it. OS process creation is not
preemptible; late completion fails closed. No timeout or cap increased.

Windows Jobs register a completion queue before attachment. Termination precedes
queue draining; stale empty events cannot skip late births. Birth counts must
match lifetime accounting; missing notifications refuse cleanup. Retained handles
must signal, including real descendants born during termination. The previous
4096-handle observation bound remains.

Interrupted Git always fails and prevents push. Read-only inspection reports
index/worktree status, residual locks/merge files and manifest parse/pair state, naming failed inspection phases.
Inspection I/O and parsing run in an owned child under the same deadline.
Cleanup failure directly terminates the leader, bounds subsequent waits and
surfaces the original error. Unavailable observations say UNVERIFIED;
no reset, abort or success is attempted.
A real Git merge killed inside its driver leaves an index lock and malformed
manifest: the regression detects both. Slow-launch/cleanup and late-child
regressions fail on slice 1 and pass with the repair.

AWF-272 `e041cebf` independently replaces polling with child waits. Retain that
loop using this slice's `run_deadline`; preserve shared cleanup/inspection bounds.
Combined validation must include both new regression modules and process guards.

## Baseline per-test seconds

L1/L2 = long; S1/S2 = short. Names omit `test_`.

### `test_manifest_conflicts`

|Test|L1|L2|S1|S2|
|---|---:|---:|---:|---:|
|adjacent_disjoint_additions_merge_in_either_order|1.696|1.549|1.416|1.961|
|adjacent_disjoint_deletions_merge_in_either_order|1.376|1.492|1.905|1.573|
|adjacent_disjoint_modifications_merge_in_either_order|1.384|1.626|1.475|1.523|
|check_rejects_missing_stale_and_hand_edited_manifests|0.041|0.031|0.037|0.026|
|local_driver_keeps_same_file_conflict_out_of_manifests|1.035|0.949|1.125|1.056|
|manifest_check_sequence_leaves_no_bytecode_and_rejects_ignored_residue|19.154|19.986|21.444|21.513|
|merge_ref_leaves_up_to_date_pr_unchanged_without_identity|0.510|0.735|0.528|0.603|
|merge_ref_still_fails_on_non_manifest_conflict|1.086|1.030|1.237|1.304|
|merge_ref_uses_invocation_identity_when_pr_is_behind_main|1.259|1.052|0.999|1.086|
|production_sync_merges_and_pushes_without_repository_config|1.688|2.032|1.993|1.795|
|render_is_deterministic_conflict_free_and_migrates_old_advisory|0.010|0.009|0.008|0.008|
|workflow_disables_bytecode_for_every_python_step|0.001|0.001|0.001|0.001|
|workflow_dispatches_authorized_production_manifest_sync|0.001|0.001|0.001|0.001|
|workflow_scopes_matrix_concurrency_to_manifest_job|0.001|0.001|0.001|0.001|

### `test_external_resources_cli`

|Test|L1|L2|S1|S2|
|---|---:|---:|---:|---:|
|awf101_resolver_preserves_non_windows_behavior|0.000|0.000|0.000|0.000|
|awf101_windows_resolver_refuses_unverified_relative_fallback|0.002|0.002|0.002|0.002|
|awf124_failed_start_emits_safe_diagnostics_to_stderr|0.002|0.003|0.003|0.003|
|awf131_h1_runner_receives_verified_absolute_powershell_with_empty_path|0.002|0.002|0.003|0.002|
|awf131_h2_timeout_is_not_classified_as_process_start_failure|4.706|4.594|4.551|4.562|
|awf131_h3_missing_child_variables_are_visible_in_diagnostics|0.934|0.892|0.908|0.911|
|awf131_success_and_failure_receipts_satisfy_contract|0.915|0.927|0.938|0.934|
|awf8_r5_admit_resolves_powershell_with_sanitized_path|0.957|0.949|0.926|0.938|
|awf92_windows_resolver_prefers_verified_system_directory|0.002|0.002|0.002|0.002|
|real_powershell_admits_temporary_read_only_resource|0.931|1.030|0.945|1.084|
|require_needs_host_pin_registry_and_private_mapping|0.330|0.307|0.316|0.324|
|validate_registry_and_bounded_scan|0.344|0.292|0.336|0.299|

## Targets and owner work

Unchanged diagnostic targets: manifest module <60s, checkout test <40s,
fixture Git <30s/call; external-resource module <30s, tests <10s.

Optional NEEDS_OWNER: `scripts/tests/test_manifest_conflicts.py:44-59,285-346`
(smaller faithful checkout fixture); `.agentic/tests/test_external_resources_cli.py:193,263,266,293`
(catalog reuse retaining validations). No existing-main test changed.
Next: combine AWF-272, independent current-tree review and trusted-host qualification;
retain historical traces if available.
