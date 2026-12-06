# Review tiers, cap dispositions and closeout

1.9.6. Code and [lifecycle](23-TICKET-LIFECYCLE.md) govern.

## Risk tiers

Contracts justify `risk_tier` 1-3; uncertainty: Tier 2. Tier 1: eligible/unprotected paths, no true `risk_flags`; gate recomputes. Changes require owner-signed `tier-reassignment`, re-issued contract/rebound records.

Tier 1: one critic/advisory findings. Tier 2: three rounds, then ticket P2s/route P1s to owner. Tier 3: governance/release/merge/qualification/CI, three-round cap, candidate-bound owner review. Boundaries always block.

Each `critic_artifact_binding` binds run/head/round/recomputed `result.json` digest; receipts retain artifact/completion bytes. Provider comments end with one canonical `Critic run: <UUID>` matching round/history. Missing/invalid carriers refuse; changed diffs require re-review. Tier 2 over-cap needs authenticated owner disposition. Tier 3 round N needs this preceding PR comment from the posting actor's trusted owner:

`AWF-OVERCAP-APPROVAL: round N of cap M, approver <owner>, ruling <time>`

Wrong-round/malformed/untrusted/late records fail. Verdict/observation bind verdict/digest/repository/PR/immutable comment ID/URL/exact bodies/anchor/run/time. GitHub collector re-reads both under registry pinned to implementation/release/repository/receipt. Configured IDs only narrow; candidate data cannot register. Mismatches: `NOT_READY`.

Above-cap Tier 3: list all PR comments, re-fetch approvals by immutable ID; bind receipts to live repository/PR/head/base/exact comment/critic-run start. Other/stale heads/absent approval close gate.

## Bases, lineage and dispositions

Class-wide findings require scoped call-site inventories/one disposition per site, independent audit of every safety exception, guards tested against every claimed call form. Measure every affected shard/target environment before allowlists; inventory membership proves no safety property. Escalate outside scope.

Auxiliary reviews report all supported findings together; inspect every invariant fixes touch. Safety concerns become based findings, never deferred notes. After two auxiliary cycles, report convergence/remaining findings to owner before another cycle. Preserve reviewed routes/independence/formal-round accounting/boundaries. Measure budget-consuming costs realistically before severity assignment.

BLOCKER/MAJOR findings carry `{criterion_id}` or `{boundary_code}` from `PROTECTED_PATH`, `SCOPE_ESCAPE`, `CREDENTIAL_EXPOSURE`, `UNSAFE_PATH`, `UNREGISTERED_PRODUCER`, `CI_BINDING`, `INDEPENDENCE`; missing bases fail. Serious successors at same path/basis name `supersedes_finding_id`. Out-of-closure defects: MINOR successor-ticket proposals, never rounds.

`finding-disposition` `ACCEPT_RISK` or `NOT_A_DEFECT` makes non-boundary findings non-blocking for exact `head_sha`, copying to `residual_risks`; `REQUIRE_FIX` keeps it open; `HEAD_CHANGED` voids it.

`authorization.verify_owner_record` requires exact `AWF1.2 DISPOSE`, trusted actor, one unedited comment/record, worker/critic-independent verifier. Cap dispositions sign `cycles/extensions:ids/successor` (`-` when absent; URL-encoded for `RESCOPE`); tier/closure records sign `head=-`.

Every lane critic run needs AWF-native `review-verdict`/`critic_artifact_binding`; auxiliary analyses are not rounds. `disposition-request` verifies head/bytes, creates unique `authorization_request_id`, renders exact `AWF1.2 DISPOSE`. Only unedited `merge_gate.trusted_owner_ids` comments support close/extend/merge. `cap-plan` requires verdict/matching project/ticket/policy/candidate.

`merge_gate.trusted_owner_ids` (1.9.5, #154): earlier injected tests grant no dispositions.

## Automation account separation

Publication/collection bot/App credentials stay host-secret, never worktrees/records. Unset setting: configured bot absent from `trusted_owner_ids`; ambiguity refuses. Owner credentials stay human-held; automation never uses/impersonates owner account.

Opt-outs default null: [GitHub](SHARED-OWNER-PATHS.md), [accepted-policy Jira requirements](SHARED-JIRA-OWNER-POLICY.md). Prefer separate accounts.

## Closure standard

`closure_standard.kind` is `FULL` or attributed `DECLARED_LIMITATIONS`, frozen under `contract_hash`; changes are `REQUIREMENTS_CHANGED`. Worker/critic `closure.result` must both be `MET`.

## The amendment cap

`execution.max_amendment_cycles` (3) bounds cycles; evidence-only amendments consume none. At `REVIEW_CAP_REACHED`: one owner-signed `review-cap-disposition`:

| Decision | Transition | Effect |
| --- | --- | --- |
| `MERGE_WITH_NOTES` | → FINAL_REVIEW | Listed open non-boundary findings become notes in `residual_risks` and the authorization text. |
| `PARK` | → BLOCKED | `reason_code: REVIEW_CAP_PARKED`, `resume_state: CHANGES_REQUESTED`. |
| `RESCOPE` | → SUPERSEDED | Successor recorded. |
| `EXTEND_ONE_CYCLE` | → CHANGES_REQUESTED | Tier 2: increments `cap_extensions`; refused at `execution.max_cap_extensions` (default 2, maximum 3). Tier 3 uses the canonical pre-round approval above. |

`workflow.py cap-plan` translates/refuses; host pauses at `REVIEW_CAP_REACHED`, resumes only with `--disposition`.

`MERGE_WITH_NOTES` authenticates exact terminal verdict/digest/artifact.
Otherwise terminal artifact must be `APPROVE`/`PASS`; only this cap path carries
its `REQUEST_CHANGES`. Gate records ordered verified bindings.

## Jira lifecycle mirroring

Controller alone writes. `WORKER_STARTED` → `in_progress`; `PR_READY` → `in_review`; owner changes → `in_progress`; `JIRA_RECONCILED` → `done` with PR/reviewed head/merge commit. BLOCK/PARK never write. Tickets matching `jira.owner_closure_keywords` wait for an `owner-closure` record. `jira.lifecycle_writes` only disables mappings. Read back every write; mismatch/unknown stops ticket writes, never reissue. `controller.auto_transition_jira: true` skips per-write prompts.

## Closeout and history

`validate-closeout` resolves recorded Git objects and digests; absent objects fail; worktree stays unread. `JIRA_RECONCILED` needs `closeout_valid`; `verifies_history` needs `fetch-depth: 0` and the long-path step.

## Digests, skips, parity, resources, preflight

Derive affected tests from runner's complete suite inventory plus mandatory repository guards/documentation checks; targeted tests never replace required full validation. Before formal review cover required OS/interpreter cells; run changed install/upgrade/recovery procedures natively per supported OS family, including accepted adopter qualification targets without identities. Record each step executable-as-written/needing-inference; gaps remain unverified.

`digest` renders state/gates/findings/validation/reviewer/authority; `--prose` caps text at 80 words. Hash-bound `evidence_comment`s never transition.

Validation records discovered/executed tests/fixed-code skips/unevaluable files; undeclared skips/unevaluable files fail. `local_ci_parity` maps checks to commands unless a regression-tested platform distinction applies.

Shipped `validation.required_ci_checks: []`: adoption warns, `ci_gate: NOT_CONFIGURED`. Projects/upstream configure applicable `ci-required`/`manifest-required` aggregates; strict rulesets render checks/App IDs. Configured checks require fresh synthetic-merge-bound success; missing/failed/stale/other-head evidence refuses readiness. Owners apply rules separately; adoption needs none.

Named slots: contract→dispatch→lease; missing/overlapping capacity fails. `POST_MERGE_FINDING` opens a `corrects` successor, preserving merged state.

Preflight PASS/WARN/SKIP/N_A: paths/lint/longpaths/policy/symlinks/line endings/LFS; warnings never block.
