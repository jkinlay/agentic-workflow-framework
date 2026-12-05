# Review tiers, cap dispositions and closeout

1.9.6. Code and [lifecycle](23-TICKET-LIFECYCLE.md) govern.

## Risk tiers

Contracts justify `risk_tier` 1-3; uncertainty: Tier 2. Tier 1 requires eligible, unprotected paths and no true `risk_flags`. The gate recomputes it. Changes require owner-signed `tier-reassignment`, re-issued contract and rebound records.

Tier 1 uses one critic; findings advise. Tier 2 has three rounds, then tickets P2s and routes P1s to the owner. Tier 3 covers governance, release, merge/qualification and CI, is capped at three, and requires candidate-bound owner review. Boundaries always block.

Each `critic_artifact_binding` binds run/head/round and recomputed `result.json` digest; receipts retain artifact/completion bytes. Provider comments end with one canonical `Critic run: <UUID>` matching that round, including history. Missing/invalid carriers refuse. Changed diffs require re-review. Tier 2 over-cap needs authenticated owner disposition. Tier 3 round N needs this preceding PR comment from the posting actor's trusted owner:

`AWF-OVERCAP-APPROVAL: round N of cap M, approver <owner>, ruling <time>`

Wrong-round, malformed, untrusted or late records fail. Verdict/observation bind verdict/digest, repository/PR, immutable comment ID/URL, exact bodies, anchor and run/time. The GitHub collector re-reads both under a registry pinned to implementation, release, repository and receipt. Configured IDs only narrow it; candidate data cannot register. Mismatches are `NOT_READY`.

Above-cap Tier 3 collection lists all PR comments, re-fetches approvals by immutable ID and binds receipts to live repository/PR/head/base, exact comment and critic-run start. Other/stale heads or absent approval keep the gate closed.

## Bases, lineage and dispositions

BLOCKER/MAJOR findings carry `{criterion_id}` or `{boundary_code}` from `PROTECTED_PATH`, `SCOPE_ESCAPE`, `CREDENTIAL_EXPOSURE`, `UNSAFE_PATH`, `UNREGISTERED_PRODUCER`, `CI_BINDING`, `INDEPENDENCE`; missing bases fail. A serious successor at the same path/basis names `supersedes_finding_id`. Out-of-closure defects are MINOR successor-ticket proposals, not rounds.

`finding-disposition` `ACCEPT_RISK` or `NOT_A_DEFECT` makes a non-boundary finding non-blocking for the exact `head_sha` and copies it into `residual_risks`; `REQUIRE_FIX` keeps it open; `HEAD_CHANGED` voids it.

`authorization.verify_owner_record` requires exact `AWF1.2 DISPOSE`, a trusted actor, one unedited comment per record, and a verifier independent of worker/critic. Cap dispositions sign `cycles/extensions:ids/successor` (`-` when absent; URL-encoded for `RESCOPE`); tier/closure records sign `head=-`.

Every lane review critic run needs an AWF-native `review-verdict` and `critic_artifact_binding`; auxiliary critic analyses are not rounds. `disposition-request` verifies head/bytes, creates a unique `authorization_request_id` and renders exact `AWF1.2 DISPOSE`. Only unedited comments from `merge_gate.trusted_owner_ids` supports close/extend/merge. `cap-plan` requires that verdict and matching project, ticket, policy and candidate.

`merge_gate.trusted_owner_ids` (1.9.5, #154): earlier injected tests grant no dispositions.

## Automation account separation

Publication/collection bot/App credentials stay in host secrets, never worktrees/records. With the setting unset, the configured bot must be absent from `trusted_owner_ids`; ambiguity refuses. Owner credentials stay human-held; automation never uses or impersonates the owner account.

Opt-outs default null: [GitHub](SHARED-OWNER-PATHS.md), [accepted-policy Jira requirements](SHARED-JIRA-OWNER-POLICY.md). Prefer separate accounts.

## Closure standard

`closure_standard.kind` is `FULL` or attributed `DECLARED_LIMITATIONS`, frozen under `contract_hash`; changes are `REQUIREMENTS_CHANGED`. Worker and critic record `closure.result`; both must be `MET`.

## The amendment cap

`execution.max_amendment_cycles` (3) bounds cycles; evidence-only amendments consume none. At `REVIEW_CAP_REACHED`, record one owner-signed `review-cap-disposition`:

| Decision | Transition | Effect |
| --- | --- | --- |
| `MERGE_WITH_NOTES` | → FINAL_REVIEW | Listed open non-boundary findings become notes in `residual_risks` and the authorization text. |
| `PARK` | → BLOCKED | `reason_code: REVIEW_CAP_PARKED`, `resume_state: CHANGES_REQUESTED`. |
| `RESCOPE` | → SUPERSEDED | Successor recorded. |
| `EXTEND_ONE_CYCLE` | → CHANGES_REQUESTED | Tier 2: increments `cap_extensions`; refused at `execution.max_cap_extensions` (default 2, maximum 3). Tier 3 uses the canonical pre-round approval above. |

`workflow.py cap-plan` translates or refuses; the host pauses at `REVIEW_CAP_REACHED` and resumes only with `--disposition`.

`MERGE_WITH_NOTES` authenticates the exact terminal verdict/digest and artifact.
Otherwise the terminal artifact must be `APPROVE`/`PASS`; only this cap path may
carry its `REQUEST_CHANGES`. The gate records its ordered verified bindings.

## Jira lifecycle mirroring

Only the controller writes. `WORKER_STARTED` → `in_progress`; `PR_READY` → `in_review`; owner changes → `in_progress`; `JIRA_RECONCILED` → `done` with PR, reviewed head and merge commit. BLOCK/PARK never write. Tickets matching `jira.owner_closure_keywords` wait for an `owner-closure` record. `jira.lifecycle_writes` only disables mappings. Read back every write; mismatch or unknown stops that ticket's writes and is never reissued. `controller.auto_transition_jira: true` skips per-write prompts.

## Closeout and history

`validate-closeout` resolves recorded objects/digests; absence fails; worktree unread. Git 2.40.0+ required; failed probes refuse equality. `JIRA_RECONCILED` needs `closeout_valid`; `verifies_history` needs `fetch-depth: 0` and the long-path step.

## Digests, skips, parity, resources, preflight

`digest` renders state/gates/findings/validation/reviewer/authority; `--prose` caps text at 80 words. Hash-bound `evidence_comment`s never transition.

Validation records discovered/executed tests, fixed-code skips and unevaluable files; undeclared skips/unevaluable files fail. `local_ci_parity` maps checks to commands unless a regression-tested platform distinction applies.

Shipped `validation.required_ci_checks: []`: adoption warns, `ci_gate: NOT_CONFIGURED`. Projects/upstream configure applicable aggregates `ci-required` and `manifest-required`; strict rulesets render their checks/App IDs. Configured checks require fresh synthetic-merge-bound success; missing/failed/stale/other-head evidence refuses readiness. Owners apply rules separately; adoption needs no rules.

Named slots follow contract→dispatch→lease; missing/overlapping capacity fails. `POST_MERGE_FINDING` opens a `corrects` successor, preserving merged state.

Preflight PASS/WARN/SKIP/N_A: paths, lint, longpaths, policy, symlinks, line endings, LFS; warnings never block.
