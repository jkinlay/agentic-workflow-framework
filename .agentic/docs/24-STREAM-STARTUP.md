# Native coordination runbook

Version 1.9.6. Delegation-host guidance; planner neither launches agents nor authenticates writers.

[specification](../SPECIFICATION.md), [ticket lifecycle](23-TICKET-LIFECYCLE.md) and [operating configuration](29-OPERATING-CONFIGURATION.md). Fresh default: twelve workers, one shared independent critic/adversarial handler, controller: fourteen slots. Review barrier awaits every frozen reviewer. Configured ceilings never prove availability.

## Plan and dispatch

Deliver actual authoritative inputs via the [worker brief](../templates/worker-brief.md): complete criteria/plan revision/digest/accessible attachments/assigned paths/dependency source/network permissions; quote owner decisions with original scope. Validate every offered fix against every criterion. Attach locally on one host; transfer/share across hosts, never claiming unobserved transfers.

Finish/cross-check measurements before dependent planning; estimate elapsed delivery after design including CI/review, calibrating history. Search retained backlog before successors. Prefer structured documentation assertions over exact prose.

Inspect scope/inventory/owners/path conflicts; use provisional local IDs before Jira. Planner supports A-L. `effective_ceiling` is the minimum of the lane cap (legacy default six), protected `execution.max_parallel_tickets`, and `execution.host_broker.max_workers` when its broker is enabled. Disabled broker limits do not bind. Governance-path/source identifies limits, separately from observed slots. Root `OPERATING_CONFIG.yaml` selects active count: initially twelve for fresh projects. Refuse invalid counts/excess streams.

Read reviewed `execution.native_streams.enabled`, `dispatch_policy`, both parallel-ticket limits/`max_spawn_depth`, alongside observed capacity. Never infer omitted settings from examples.

Run `.agentic/scripts/plan_streams.py` over verified inventory for project-owned `STREAMS.md`/`STREAMS.json`, then inspect dependency/conflict boundaries. Synthetic fixtures demonstrate only.

Plans never commit host-local absolute paths: configuration provenance remains repository-relative or `<external-project-configuration>`. Absolute worktrees require explicit `--redact-ownership-worktrees`: verify original `--expected-input-sha256`, substitute deterministic SHA-256 placeholders, record affected tickets in `path_redaction`; preserve original pin/reject changed worktrees. Migrate pinned legacy plans with that option/current `--expected-plan-sha256`; compare-and-swap requires matching worktree/agent/stream identities. Otherwise preserve unpublished. Never hand-edit plans.

Assign bounded, non-overlapping work through supported host tools. Implementing coordinators are writers; reviewers/queued proposals are not. Record agent IDs/assignments, reuse owners/count occupied slots.

Before dispatch, require every stream capability through `agentic.activation.require_capabilities`; ACTIVE is insufficient, and any required `UNAVAILABLE`, `UNOBSERVED` or `NOT_APPLICABLE` value refuses the stream. Production also requires the [publication readiness observer](37-PUBLICATION-READINESS.md); missing authentication, remote access, branch/rule eligibility, push or draft-PR permission names a blocker. K14/L6 cover external resources and K13 Jira identity. Never infer unobserved rows.

Follow [routing](27-MODEL-ROUTING.md): reserve, host-launch, settle observations. Missing launch/usage/enforcement capability is limitation, never success.

Direct chat may change operating count within ceiling via `operating set`, without governance PR. Echo/apply/show; recommendations need acceptance. Reductions drain surplus streams without new dispatches and preserve active/paused owners. Protected-cap changes still require governance review. Never silently raise them. Missing repository rules do not block local [adoption](20-NEW-PROJECT-SETUP.md).

## Reconcile

Before hand-back, writers check whitespace/generated-output/publication-hygiene. Publishers return every content defect including whitespace; refuse undeclared paths/tested-tree mismatches. Preserve accepted scope-change procedures.

On COMPLETE, reconcile ownership/candidate identity. The publisher pushes the scoped branch and opens a draft against `github.base_branch`; observe `branch_pushed` and `pr_exists`. Validation/requirements and green CI never permit mark-ready alone. Require an explicit owner/manager authorization record for PR/head: a pre-issued request/expiry plus authenticated immutable provider observation binding accepted configuration and trusted time. Log authorization before mutation; otherwise retain refusal and draft. Only authorized mutation/observed `draft_cleared` permits observed-PR-head review; worktree review is not READY_FOR_CRITIC. Owner-ready needs critic, applicable specialists, final gate and human merge authorization. Amend the same PR, register its head and re-review.

Publication also requires the [history-aware scan](31-PUBLICATION-SAFETY.md) over the exact base/head and rendered PR body before first push or PR creation. Amendments rescan the complete range; scan provider comments before posting. A tip-only diff or `git diff --check` cannot establish publication safety.

Routine publication classification requires accepted repository/default/numeric-ID/ref bindings and fresh matching live APPLIED rules evidence. It grants no execution authority and bypasses no platform, scope, protected-ref, secret or adapter prerequisite. Reuse granted authorization; report the remaining action and owner. Never turn BLOCKED/FAILED into invented completion or a PR.

Controller alone mirrors Jira: WORKER_STARTED to In Progress, PR_READY to In Review, owner changes to In Progress, observed merge to Done. Planning writes nothing; never transition Epics. Read before/after writes. Mismatch/unknown stops ticket writes; retain observed actor/time or unknown, report suspected external automation without retry. Continue unaffected streams. Disabled Jira forbids writes.

New reviewers default to selected `--codeowner` (`@maintainer` unless overridden); retain existing identities. Verify access/independence/eligible non-author review; handles/CODEOWNERS enforce none.

Use supported completion events/bounded polling. Later scheduling needs user request/scheduler. Enrolled PR loop: one active tick, never racing same-branch native writers.

While scoped backlog remains, follow the [continuous controller contract](34-CONTINUOUS-CONTROLLER.md). Every configured stream is visibly `WORKING`, `PAUSED_INPUT`, `BLOCKED` or `COMPLETE`; completion triggers immediate refill decisions; pauses/blockers affect only their streams. Freeze the complete independent reviewer set through the [review barrier](33-REVIEW-COMPLETION-BARRIER.md). Never aggregate while a required result is missing or unacceptable.

Native status supplies observation, never cryptographic attestation. Deployment-grade writer records require separate trusted adapter.

## Timing evidence

Inject clocks/waits through module-owned seams, never global standard-library patches. List failure modes/failing counterfactual per mode. Scheduling contracts specify maximum attempt gaps per class/platform/durable state. Validate deterministic tests on Windows/Linux; real deadlines separately under calibrated, isolated contention. Harsher experimental loads stay informational unless accepted as requirements.
