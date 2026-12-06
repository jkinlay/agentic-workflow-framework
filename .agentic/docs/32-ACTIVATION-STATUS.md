# Activation status and capabilities

Version 1.9.6. Read-only `workflow.py status` creates no directories/locks. `checks`: `code`, `stage`, `state`, `evidence`, `remedy`, `observed_at`.

`provision-runtime --wheelhouse ABS_PATH` preserves receipts: REUSED/REPLACED(reason)/REFUSED without executing existing bytes. Only activation-path/prompt lines normalize. `RUNTIME_ACTIVATION_*` refuses missing/unexpected staging text; safe writes install final paths. Stale paths require replacement.

1.9.7 retains `.agentic/.venv.unused-stage-<uuid>` (fresh verification stage) per no-change REUSED run, including repeats; the first run after moving a project reports REPLACED and retains `.agentic/.venv.backup-<uuid>` (previous runtime). Neither is used; both warn. Pathname recursive deletion is refused pending AWF-258. Once satisfied that the selected runtime works, safely remove either with its printed PowerShell/POSIX command; never commit either.

POSIX reuse permits matching top-level `lib64 -> lib` aliases without following.
File/directory modes must match; group/world-writable existing entries prevent reuse.
Windows skips modes. Outside activation, bare staging names refuse relocation regardless of separators.

Check states: `PASS`, `INVALID`, `MISMATCH`, `UNAVAILABLE`, `UNOBSERVED`, `NOT_APPLICABLE`. Later unavailability never lowers established states. Text lists every blocker before one `Next command`; JSON follows [activation-status](../schemas/activation-status.schema.json).

Every GitHub REST request uses centrally defined API version `2022-11-28`, supported through March 2028 per [REST API version documentation](https://docs.github.com/en/rest/about-the-rest-api/api-versions). The trusted `gh` child projects each adoption-PR file page through a controller-owned expression to exactly `filename`, `status`, immutable blob `sha` before stdout verifier byte accounting; other fields, including patches, are neither accepted nor recorded. Complete pagination permits five 100-entry requests: unique filenames, typed rows, partial fifth page (maximum 499 files). Missing pages, full fifth pages, malformed output or missing exact added/modified receipt fail closed.

Merge identity requires REST/GraphQL agreement on numeric/immutable repository IDs, PR number/immutable ID, base ref, head ref/SHA/repository, merged state/time. Missing corresponding facts: `UNOBSERVED`; conflicts: `MISMATCH`. Null/absent REST merge SHA permits complete GraphQL merge-commit fallback; both absent: `UNOBSERVED`. Observations record GraphQL or REST+GraphQL identity source and REST API version.

Status exit codes are:

| Code | Meaning |
| --- | --- |
| 0 | Ordinary status established at least INSTALLED, or `--require-active` established ACTIVE. |
| 2 | Installation/status input is invalid or no project state can be established. |
| 4 | `status --require-active` observed a state other than ACTIVE. |

`ACTIVE` remains the accepted installation/adoption state; it is not a claim that every operating capability is ready. The `capabilities` matrix reports `local_work`, `external_data_read`, `branch_publication`, `pr_creation`, `independent_review`, `jira_read`, `jira_write` and `merge_execution`. Rows use `AVAILABLE`, `UNAVAILABLE`, `UNOBSERVED` or `NOT_APPLICABLE`, with evidence and observation time.

Publication and PR readiness are completed by L3, external data by K14/L6, and immutable Jira identity by K13. Until those observers provide evidence, status says `UNOBSERVED`. Dispatch code calls `agentic.activation.require_capabilities(matrix, required)` and refuses any requirement that is not explicitly `AVAILABLE`.

Accepted-checkout verification compares the remote accepted tree with local `HEAD` and index Git object IDs and separately requires clean paths. Git attribute conversion is diagnostic, not a mismatch. Missing paths, dirty paths, index mismatch and remote-tree mismatch remain distinct. Immutable installed AWF members continue to receive manifest byte verification.

Operating reads use two pinned snapshots with before/after identity comparison. A journal reports a pending transaction; differing snapshots report `CONCURRENT_CHANGE`. Filesystem access failures report `ACCESS_UNAVAILABLE` with a safe logical path and OS error code. Mutating operating commands continue to hold the exclusive writer lock.

## Opt-in project report

The release 1.9.5 slice adds explicit on-demand reporting:

```text
python -B .agentic/scripts/workflow.py status --report --report-input INPUT.json --report-store STATE.db --json
```

Use an existing controller-owned `STATE.db` outside worktrees. Start from the generated [input form](../templates/status-report-input.yaml), fill/extract `record`, and validate against [status-report-input](../schemas/status-report-input.schema.json). Supply a UUID `record_id`, RFC3339 `created_at`, immutable provider observations and the exact project/repository/Jira/release binding. The release digest hashes project ID, expected workflow version, Jira enablement and scope selector; it introduces no configuration field.

JSON adds `status_report`; its `report` values validate against [status-report](../schemas/status-report.schema.json). Text appends independently labelled values. Both retain the legacy status exit, including report failure. Without `--report`, output is unchanged.

Reports cover outstanding tickets, tier/cap groups, safe/recommended/effective lanes and owner decision, model/effort declarations and sources, train state/cadence, and reproducible P50/P80 completion with basis/confidence. Exact configured Done and `Cancelled` labels normalize to terminal states; other spellings remain outstanding.

Source mode is `SUPPLIED_RECORDS_ONLY`: AWF-48 assignment, AWF-50 plan/override and AWF-115 graph verifiers run before projection. This does not observe current Jira/plans or recompute lanes. Inventory/train authentication and owner-source reauthentication require trusted host callbacks, unavailable through this file-only CLI; their dependent values remain coded `UNKNOWN`. Model declarations do not establish execution-effective proposals; missing dispatch context stays `UNKNOWN`.

Identity rejection, missing observations or disabled Jira appends an immutable UNKNOWN report with code and reason. All six metrics remain UNKNOWN; release binding reflects configuration only. Records retain original snapshots, hash, projection, values, timestamp and trigger. Identical retries retain sequence; changed content under the same UUID rejects. Replay verifies restricted values. Missing CLI input/store arguments remain NOT_RUN; persistence failures are FAILED. No database is created, source mutated or capability granted. Automatic activation remains deferred to a future release.
