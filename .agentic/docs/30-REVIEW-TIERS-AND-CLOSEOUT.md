# Review tiers, cap dispositions and closeout

1.9.6. Code and [lifecycle](23-TICKET-LIFECYCLE.md) govern.

## Risk tiers

Contracts declare justified `risk_tier` 1-3; uncertain means Tier 2. Tier 1 requires eligible, unprotected paths and no true `risk_flags`. The gate recomputes it. Changes require signed `tier-reassignment`, re-issued contract, rebound records.

Tier 1 uses one critic; findings advise. Tier 2 has three rounds, then tickets P2s and routes P1s to the owner. Tier 3 covers governance, release, merge/qualification and CI, is capped at three, and requires candidate-bound owner review. Boundaries always block.

`critic_artifact_binding` binds run/head/round/recomputed digest; receipts retain artifact/completion bytes. Provider comments end with one canonical `Critic run: <UUID>` matching that round, including history. Invalid carriers refuse. Changed diffs require re-review. Tier 2 over-cap needs authenticated owner disposition. Tier 3 round N needs this preceding PR comment from the posting actor's trusted owner:

`AWF-OVERCAP-APPROVAL: round N of cap M, approver <owner>, ruling <time>`

Wrong-round/malformed/untrusted/late records fail. Verdict/observation bind verdict/digest, repository/PR, immutable comment ID/URL, exact bodies, anchor and run/time. The GitHub collector re-reads both under a registry pinned to implementation, release, repository and receipt. Configured IDs only narrow it; candidate data cannot register. Mismatches are `NOT_READY`.

Over-cap Tier 3 collection lists comments, re-fetches immutable approvals, and binds live repository/PR/head/base/comment/run-start. Stale/missing approvals block.

## Bases, lineage and dispositions

BLOCKER/MAJOR findings carry `{criterion_id}` or `{boundary_code}` from `PROTECTED_PATH`, `SCOPE_ESCAPE`, `CREDENTIAL_EXPOSURE`, `UNSAFE_PATH`, `UNREGISTERED_PRODUCER`, `CI_BINDING`, `INDEPENDENCE`; missing bases fail. A serious successor at the same path/basis names `supersedes_finding_id`. Out-of-closure defects are MINOR successor-ticket proposals, not rounds.

`finding-disposition` `ACCEPT_RISK` or `NOT_A_DEFECT` makes a non-boundary finding non-blocking for the exact `head_sha` and copies it into `residual_risks`; `REQUIRE_FIX` keeps it open; `HEAD_CHANGED` voids it.

`authorization.verify_owner_record` requires exact `AWF1.2 DISPOSE`, a trusted actor, one unedited comment per record, and a verifier independent of worker/critic. Cap dispositions sign `cycles/extensions:ids/successor` (`-` when absent; URL-encoded for `RESCOPE`); tier/closure records sign `head=-`.

Critic rounds require `review-verdict` and `critic_artifact_binding`; auxiliary analyses are not rounds. `disposition-request` verifies head/bytes, creates a unique `authorization_request_id` and renders exact `AWF1.2 DISPOSE`. Only unedited `merge_gate.trusted_owner_ids` comments support close/extend/merge. `cap-plan` requires that verdict and matching project, ticket, policy and candidate.

## Automation account separation

Publication/collection credentials stay in the host secret store. Unless opted out, bots remain outside `trusted_owner_ids`; ambiguity refuses. Owner credentials stay human-held; automation never impersonates owners.

Opt-outs default null: [GitHub](SHARED-OWNER-PATHS.md), [Jira](SHARED-JIRA-OWNER-POLICY.md). Prefer separate accounts.

## Closure standard

`closure_standard.kind` is `FULL` or attributed `DECLARED_LIMITATIONS`, frozen under `contract_hash`; changes are `REQUIREMENTS_CHANGED`. Worker and critic record `closure.result`; both must be `MET`.

## The amendment cap

`execution.max_amendment_cycles` (3) bounds cycles; evidence-only amendments consume none. At cap, require owner-signed `review-cap-disposition`:

| Decision | Transition | Effect |
| --- | --- | --- |
| `MERGE_WITH_NOTES` | → FINAL_REVIEW | Listed open non-boundary findings become notes in `residual_risks` and the authorization text. |
| `PARK` | → BLOCKED | `reason_code: REVIEW_CAP_PARKED`, `resume_state: CHANGES_REQUESTED`. |
| `RESCOPE` | → SUPERSEDED | Successor recorded. |
| `EXTEND_ONE_CYCLE` | → CHANGES_REQUESTED | Tier 2: increments `cap_extensions`; refused at `execution.max_cap_extensions` (default 2, maximum 3). Tier 3 uses the canonical pre-round approval above. |

`cap-plan` translates/refuses; pause at `REVIEW_CAP_REACHED` until `--disposition`.

`MERGE_WITH_NOTES` authenticates the exact terminal verdict/digest and artifact.
Otherwise the terminal artifact must be `APPROVE`/`PASS`; only this cap path may
carry its `REQUEST_CHANGES`. The gate records its ordered verified bindings.

## Jira lifecycle mirroring

Only the controller writes: WORKER_STARTED=`in_progress`; PR_READY=`in_review`; owner changes=`in_progress`; JIRA_RECONCILED=`done` after the path's verified terminal. BLOCK/PARK never write. Owner-closure keywords require `owner-closure`. `jira.lifecycle_writes` only disables mappings. Read back writes; mismatch/unknown stops without retry. `controller.auto_transition_jira` skips per-write prompts.

## Delivery closeout

New revision-4 contracts require one `delivery_path` beside tier/closure; missing or mixed paths refuse. Legacy revision-3 absence means `software_change`, unchanged. Split mixed work into ordered linked tickets.

`software_change`: implement, CI, PR review, observed merge. Git closeout resolves recorded objects/digests without reading the worktree.

`design_procedure`: draft, agreement by contract-named `responsible_reviewers`, publication. Verified agreement/publication records bind the exact AWF-321 document revision; later edits void agreement. Closure requires a fresh current-revision observation.

`operational_acceptance`: readiness, authorised human execution, retained observations, resolved defects, acceptance. Verify the AWF-321 acceptance-decision and human-run record against contract build/environment/scenario and evidence. Agents never execute live, paid or production actions. AWF-323 adapter gating is unbuilt; only human-run acceptance closes this slice.

Injected read-only readers call `references.require_verified`; unavailable/stale references refuse. The final gate verifies each terminal; Jira's closing comment names it. `JIRA_RECONCILED` requires valid closeout. `verifies_history` requires `fetch-depth: 0` and the long-path step.

## Digests, skips, parity, resources, preflight

`digest` renders state/gates/findings/validation/reviewer/authority; `--prose` caps text at 80 words. Hash-bound `evidence_comment`s never transition.

Validation records discovered/executed tests and fixed-code skips; undeclared skips/unevaluable files fail. CI parity requires mapped commands or regression-tested platform distinctions.

Host resources have named slots copied contract→dispatch→lease; missing or
overlapping capacity fails dispatch/provenance. `POST_MERGE_FINDING` opens a
`corrects` successor without changing merged state.

Preflight warnings do not block.
