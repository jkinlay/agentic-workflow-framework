# Review tiers, cap dispositions and closeout

1.9.6. Code and [lifecycle](23-TICKET-LIFECYCLE.md) govern.

## Risk tiers

Contracts justify `risk_tier` 1-3; uncertainty: Tier 2. Tier 1 requires eligible, unprotected paths and no true `risk_flags`; gate recomputes. Changes require owner-signed `tier-reassignment`, re-issued contract and rebound records.

Tier 1: one critic; findings advise. Tier 2: three rounds, then ticket P2s and route P1s to the owner. Tier 3: governance, release, merge/qualification and CI; three-round cap, candidate-bound owner review. Boundaries always block.

`critic_artifact_binding` binds run/head/round/recomputed `result.json` digest; receipts retain artifact/completion bytes. Provider comments end with one canonical `Critic run: <UUID>` matching the round, including history; missing/invalid carriers refuse. Changed diffs require re-review. Tier 2 over-cap requires authenticated owner disposition. Tier 3 round N requires preceding PR comment from posting actor's trusted owner:

`AWF-OVERCAP-APPROVAL: round N of cap M, approver <owner>, ruling <time>`

Wrong-round, malformed, untrusted or late records fail. Verdict/observation bind verdict/digest, repository/PR, immutable comment ID/URL, exact bodies, anchor and run/time. GitHub collector re-reads both; registry pins implementation/release/repository/receipt. Configured IDs only narrow; candidate data cannot register. Mismatches: `NOT_READY`.

Over-cap Tier 3 lists all PR comments, re-fetches approvals by immutable ID; receipts bind live repository/PR/head/base, exact comment and critic-run start. Other/stale heads or missing approval block.

## Findings and dispositions

BLOCKER/MAJOR requires `{criterion_id}` or `{boundary_code}`: `PROTECTED_PATH`, `SCOPE_ESCAPE`, `CREDENTIAL_EXPOSURE`, `UNSAFE_PATH`, `UNREGISTERED_PRODUCER`, `CI_BINDING`, `INDEPENDENCE`; missing bases fail. Serious successors at same path/basis name `supersedes_finding_id`. Out-of-closure defects: MINOR successor-ticket proposals, never rounds.

`finding-disposition`: `ACCEPT_RISK`/`NOT_A_DEFECT` makes non-boundary findings non-blocking for exact `head_sha`, copied into `residual_risks`; `REQUIRE_FIX` keeps open; `HEAD_CHANGED` voids.

`authorization.verify_owner_record` requires exact `AWF1.2 DISPOSE`, trusted actor, one unedited comment/record, verifier independent of worker/critic. Cap signatures: `cycles/extensions:ids/successor` (`-` absent; URL-encoded for `RESCOPE`); tier/closure: `head=-`.

Every lane-review critic run requires AWF-native `review-verdict` and `critic_artifact_binding`; auxiliary analyses are not rounds. `disposition-request` verifies head/bytes, creates unique `authorization_request_id`, renders exact `AWF1.2 DISPOSE`. Only unedited `merge_gate.trusted_owner_ids` comments support close/extend/merge; earlier injected tests grant no dispositions (1.9.5, #154). `cap-plan` requires that verdict and matching project, ticket, policy and candidate.

## Accounts

Publication/collection bot/App credentials stay in host secrets, never worktrees or records. Unless opted out, configured bots stay outside `trusted_owner_ids`; ambiguity refuses. Owner credentials remain human-held; automation never uses or impersonates owner accounts. Opt-outs default null: [GitHub](SHARED-OWNER-PATHS.md), [accepted-policy Jira requirements](SHARED-JIRA-OWNER-POLICY.md). Prefer separate accounts.

## Closure and caps

`closure_standard.kind`: `FULL` or attributed `DECLARED_LIMITATIONS`, frozen under `contract_hash`; changes: `REQUIREMENTS_CHANGED`. Worker and critic record `closure.result`; both require `MET`.

`execution.max_amendment_cycles` (3) bounds cycles; evidence-only amendments consume none. At `REVIEW_CAP_REACHED`, record one owner-signed `review-cap-disposition`:

- `MERGE_WITH_NOTES` -> FINAL_REVIEW: listed open non-boundary findings enter `residual_risks` and authorization text.
- `PARK` -> BLOCKED: `reason_code: REVIEW_CAP_PARKED`, `resume_state: CHANGES_REQUESTED`.
- `RESCOPE` -> SUPERSEDED: record successor.
- `EXTEND_ONE_CYCLE` -> CHANGES_REQUESTED: Tier 2 increments `cap_extensions`; refuse at `execution.max_cap_extensions` (default 2, maximum 3). Tier 3 requires canonical pre-round approval above.

`workflow.py cap-plan` translates/refuses; the host pauses at `REVIEW_CAP_REACHED` until `--disposition`. `MERGE_WITH_NOTES` authenticates the exact terminal verdict/digest and artifact. Otherwise terminal artifact requires `APPROVE`/`PASS`; only this cap path permits `REQUEST_CHANGES`. Gate records ordered verified bindings.

## Jira

Controller alone writes: WORKER_STARTED=`in_progress`; PR_READY=`in_review`; owner changes=`in_progress`; JIRA_RECONCILED=`done` after the path's verified terminal. Closing comment names PR, reviewed head and merge commit, document revision or acceptance decision. BLOCK/PARK never write. `jira.owner_closure_keywords` requires `owner-closure`. `jira.lifecycle_writes` only disables mappings. Read back every write; mismatch/unknown stops that ticket's writes, never reissue. `controller.auto_transition_jira: true` skips per-write prompts.

## Delivery closeout

Revision-4 contracts require one `delivery_path` beside tier/closure; missing or mixed paths refuse. Revision-3 absence remains `software_change`, unchanged. Split mixed work into ordered linked tickets.

`software_change`: implement, CI, PR review, observed merge. `validate-closeout` resolves recorded Git objects/digests, never reads the worktree; absent objects fail.

`design_procedure`: draft, agreement by contract-named `responsible_reviewers`, publication. Verified agreement/publication bind exact AWF-321 document revision; edits void agreement. Closure requires fresh current-revision observation.

`operational_acceptance`: readiness, authorised human execution, retained observations, resolved defects, acceptance. Verify AWF-321 acceptance-decision and human-run record against contract build/environment/scenario and evidence. Agents never execute live, paid or production actions. AWF-323 adapter gating remains unbuilt; only human-run acceptance closes this slice.

Injected read-only readers call `references.require_verified`; unavailable/stale references refuse. Final gate verifies each terminal; `JIRA_RECONCILED` requires `closeout_valid`; `verifies_history` requires `fetch-depth: 0` and the long-path step.

## Evidence and resources

`digest` renders state/gates/findings/validation/reviewer/authority; `--prose`: 80-word cap. Hash-bound `evidence_comment`s never transition.

Validation records discovered/executed tests, fixed-code skips and unevaluable files; undeclared skips/unevaluable files fail. `local_ci_parity` maps checks to commands unless a regression-tested platform distinction applies.

Shipped `validation.required_ci_checks: []`: adoption warns, `ci_gate: NOT_CONFIGURED`. Projects/upstream configure applicable aggregates `ci-required` and `manifest-required`; strict rulesets render checks/App IDs. Configured checks require fresh synthetic-merge-bound success; missing/failed/stale/other-head evidence refuses readiness. Owners apply rules separately; adoption needs no rules.

Named slots follow contract->dispatch->lease; missing/overlapping capacity fails dispatch/provenance. `POST_MERGE_FINDING`: `corrects` successor, merged state unchanged.

Preflight PASS/WARN/SKIP/N_A: paths, lint, longpaths, policy, symlinks, line endings, LFS; warnings never block.
