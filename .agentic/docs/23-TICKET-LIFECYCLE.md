# Ticket lifecycle

This renders [workflow.yaml](../workflow.yaml); [lifecycle.py](../lib/agentic/lifecycle.py) is authoritative. AWF states have no side effects; Jira mirrors below.


## Routine work

Revision-4 contracts declare one `delivery_path`, risk tier and closure standard at intake; missing/mixed paths refuse. Legacy revision-3 contracts without a path remain `software_change`, unchanged. Split mixed work into ordered linked tickets.

| Path | Verified terminal event |
| --- | --- |
| `software_change` | Implement, CI, PR review, observed merge; table below unchanged. |
| `design_procedure` | Published approved document revision; contract names `responsible_reviewers`, whose retained agreements bind that revision. Later edits void agreement. |
| `operational_acceptance` | Verified acceptance-decision bound to build, environment, scenario revision and evidence after readiness, human execution, observations and defect resolution. |

Non-software closeout verifies AWF-321 references through read-only readers. Document closure requires a fresh current-revision observation. Only verified human runs close path 3; no adapter exists. Agents never run live, paid or production actions; future execution requires adapter gating.

Software COMPLETE publishes a scanned draft PR. Git-blocked workers return `commit_route: PUBLISHER`, `tested_tree`, `changes`, `ignored_untracked`; publisher makes no edits and requires matching `HEAD^{tree}`. Mark-ready needs an explicit owner/manager authorization record, pre-issued request/expiry and authenticated immutable provider observation binding configuration/time; log before mutation. Otherwise retain draft/refusal. Fresh APPLIED rules, scope, permissions and adapter prerequisites still apply. Owner-ready never authorizes merge.

| From | Event → To | Required evidence |
| --- | --- | --- |
| BACKLOG | TICKET_READY → READY | Valid configuration/scope/ownership/dependencies/contract. |
| READY | DISPATCH_ACCEPTED → DISPATCHED | Permitted dispatch, lease/ownership, budget. |
| DISPATCHED | WORKER_STARTED → IN_PROGRESS | Registered run and verified worktree. |
| IN_PROGRESS | WORKER_COMPLETED → PR_DRAFT | Valid result, `branch_pushed`, `pr_exists`. |
| PR_DRAFT | PR_READY → READY_FOR_CRITIC | Validation/requirements, logged explicit owner/manager authorization for PR/head, observed `draft_cleared`; else logged refusal, unchanged draft. |
| READY_FOR_CRITIC | CRITIC_REJECTED → CHANGES_REQUESTED | Current review. |
| CHANGES_REQUESTED | AMENDMENT_ACCEPTED → AMENDING | Permitted dispatch, current lease/ownership, reserved budget, cycles available. |
| CHANGES_REQUESTED | CAP_REACHED → REVIEW_CAP_REACHED | Cycles exhausted; open findings presented to the owner. |
| REVIEW_CAP_REACHED | CAP_MERGE_WITH_NOTES / CAP_PARK / CAP_RESCOPE / CAP_EXTEND_ONE_CYCLE | Owner-signed [disposition](30-REVIEW-TIERS-AND-CLOSEOUT.md); EXTEND_ONE_CYCLE is Tier 2 only, and Tier 3 is hard-capped at three rounds. |
| AMENDING | AMENDMENT_COMPLETED → READY_FOR_CRITIC | Valid result, current validation and registered new head. |
| READY_FOR_CRITIC | CRITIC_APPROVED_SPECIALISTS → SPECIALIST_REVIEW | Current critic and required specialists. |
| READY_FOR_CRITIC | CRITIC_APPROVED_FINAL → FINAL_REVIEW | Current critic; specialists unnecessary. |
| SPECIALIST_REVIEW | SPECIALIST_REJECTED → CHANGES_REQUESTED | Current review. |
| SPECIALIST_REVIEW | SPECIALISTS_APPROVED → FINAL_REVIEW | Current specialists and critic. |
| FINAL_REVIEW | FINAL_GATE_PASSED → READY_FOR_OWNER_AUTHORIZATION | Current gate/requirements; validated atomic all-reviewer completion admission. |
| READY_FOR_OWNER_AUTHORIZATION | OWNER_AUTHORIZED → OWNER_AUTHORIZED | Verified authorization, unused request, current gate. |
| OWNER_AUTHORIZED | MERGE_STARTED → MERGING | Certified executor, atomic candidate protocol, consumed permit, current gate. |
| MERGING | MERGE_OBSERVED → MERGED | Merge and matched candidate. |
| MERGE_UNKNOWN | MERGE_OBSERVED → MERGED | Merge and matched candidate. |
| MERGE_UNKNOWN | NO_MERGE_CONFIRMED → FINAL_REVIEW | No merge, current state, revoked permit. |
| MERGED | JIRA_UNAVAILABLE → MERGED_PENDING_JIRA | Confirmed merge. |
| MERGED | OWNER_CLOSURE_REQUIRED → MERGED_PENDING_OWNER_CLOSURE | Confirmed merge; contract `owner_closure_required`. |
| MERGED | JIRA_RECONCILED → DONE | Merge, valid closeout, Jira Done, refreshed dependencies, no required owner closure. |
| MERGED_PENDING_JIRA | JIRA_RECONCILED → DONE | Same evidence; never repeat blindly. |
| MERGED_PENDING_OWNER_CLOSURE | JIRA_RECONCILED → DONE | Same plus verified owner closure. |
| FAILED | RECOVERABLE_FAILURE → BLOCKED | Recoverable failure and recorded blocker. |
| REOPENED | REOPEN_DISPOSITION → CANCELLED | Owner disposition and recorded successor. |

`FINAL_GATE_PASSED` rehashes every round's artifact/completion/verdict/provider bytes. Inconsistency fails. Terminal artifacts pass unless authenticated `MERGE_WITH_NOTES` binds that exact artifact/verdict. Production posting requires runtime-registered collectors; configuration cannot register them.

## Jira boundary

Only the controller writes Jira: WORKER_STARTED=`in_progress`; PR_READY=`in_review`; owner changes=`in_progress`; JIRA_RECONCILED=`done` after that path's verified terminal, named in the closing comment (PR/head/merge, published document revision, or human-run acceptance decision). BLOCK/PARK never write; owner-closure tickets wait. Never transition Epics. `jira.lifecycle_writes` can disable mappings. Already-target is a no-op; disabled Jira forbids writes.

Read back every write. A mismatch or unknown stops that ticket's writes: report suspected external automation and never reissue. Comments are `digest_sha256`-bound `evidence_comment`s, never transitions. The shipped adapter performs no Jira writes.

## Control and recovery

Unspecified events reject. Requirements/policy/CI changes block; candidate changes invalidate review. Failed CI, reopened threads, dismissed reviews and owner changes request amendments. Revocation invalidates authorization. Terminal invalidations only audit. POST_MERGE_FINDING records a `corrects` successor.

BLOCK/FAIL retain evidence. RECOVER requires resolved blockers, current state, resume guards and revoked permits. Cancellation/closure/supersession requires owner/source disposition and revoked tasks. During MERGING/MERGE_UNKNOWN, reconcile uncertainty before retry. Manual merges require matched candidate/authorization; confirmed reverts reopen work. See [coordination](24-STREAM-STARTUP.md) and [recovery](22-AUTOMATED-REVIEW-LOOP.md).
