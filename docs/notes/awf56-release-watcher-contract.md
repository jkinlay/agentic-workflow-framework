# AWF-56 release watcher contract

## Scope and reuse

Deferred to 1.9.7 on 31 October 2026: DEFER / COMPLETE CONTRACT.
Slice 1: model-free, default-OFF design; no implementation. Risk tier: 3 (release governance); closure: FULL for this contract.
Reuse runbooks 22 recovery, 34 controller ownership, 36 candidate tuples, 42 queue generations, and templates `controller-event.json` / `controller-status-digest.yaml`. Classes below are presentation rules, never lifecycle states. No model launches, dispatch, verdict edits, ticket transitions, merges or releases.

## Trusted read-only observations

Reviewed adapters authenticate transport, endpoint and service identity with read-only credentials outside worktrees. Every envelope binds accepted configuration digest, collector identity/version, source IDs, UTC source/observation times, revision, pagination completeness and retained evidence-byte SHA-256. Hashes alone authenticate nothing.

- PRs: repository numeric ID, PR ID, refs, base/head/tree, review IDs/authors/states/commit bindings, dismissals, merge state/commit and queue target/build generation. Re-read head after collection; drift invalidates the bundle. Authenticated commit objects establish ancestry.
- CI: check-run ID/attempt, repository, exact head/required synthetic merge, producer integration identity, workflow path/content digest, status/conclusion. Missing checks never pass.
- Tickets: provider/project/issue IDs, status revision, actor/time and required history. Disabled integration forbids reads; report DISABLED, never inferred closure.
- Local runs: trusted host adapter authenticates protected controller dispatch/run/stream IDs, candidate tuple, lease, activity sequence, exit/result and observation time. Worker assertions remain UNVERIFIED.
- Verdicts: independently read registered retained files, reject aliases/replacements, hash exact bytes; bind run/head/round, artifact/completion/provider receipts and prior accepted hashes. Timestamps or supplied hashes cannot authenticate files.

## Availability and polling

Report FRESH, STALE, UNAVAILABLE, UNVERIFIED or DISABLED per source, with reason, last success, age, next attempt and scope. STALE exceeds its reviewed freshness limit. Preserve last good values; timeouts, incomplete pagination, authentication failures and clock uncertainty emit anomalies, never silently "no change". Recovery records gaps. Absence requires fresh complete inventory.

Configure intervals, timeouts, request/page budgets and freshness limits. Conditional reads cannot extend freshness without authoritative revalidation. Serialize per source; honor quota/reset and Retry-After. Transient errors use capped exponential backoff plus jitter within budgets; authentication failures await repair. Persist retry deadlines. Exhaustion reports degraded coverage; other sources continue.

## Snapshot and deterministic diff

Supporting evidence snapshots contain format version, sequence, previous hash, configuration digest, existing candidate/dispatch bindings, envelopes and normalized values. Use AWF canonical UTF-8 JSON and SHA-256. Sort sources/objects by stable ID and sets deterministically; preserve meaningful order. Keep immutable snapshots in protected external state. Diff consecutive snapshots by object ID/field path, comparing semantic values/statuses while excluding collection times/retry metadata. Freshness transitions count. Hash sorted old/new differences. Initial collection declares a baseline, never invented history.

## Rule-based events

Routine: authenticated progress, review/check changes, observed merge, recovery or unchanged fresh heartbeat.
Anomalies carry cause, evidence, scope and next action:

- Verdict-file edit: byte hash differs for the same retained artifact identity.
- Force-push: old head is not current head's ancestor; missing ancestry is unknown.
- Untagged commit: each `reachable(candidate_head)-reachable(accepted_base)` commit requires one final-paragraph `AWF-Association: T@C` line byte-matching accepted ticket-ID T/contract-SHA256 C; duplicates flag, incomplete ancestry=unknown.
- Idle lane: WORKING exceeds threshold since first FRESH baseline/latest FRESH authenticated unseen candidate-tree/bound-success-result. Heartbeats/replays never reset. Persist elapsed/cursors across restarts; pauses/non-FRESH gaps freeze accrual, retain reasons.
- CI/gate failure: current-candidate check fails or existing gate refuses.
- Run failure: authenticated terminal failure or lost run heartbeat.
- ETA slip: recorded forecast exceeds approved deadline/tolerance; missing estimates remain unknown.

Owner: authority/integrity conflict, exhausted recovery or anomaly requiring disposition. Escalation grants no authority and changes no scope, ETA, reviews or accounting.

## Delivery, restart and heartbeat

One configurable authenticated hook uses `deliver_status`. Batch routine events at existing digest cadence; urgent anomalies/owner items request immediate delivery. Render stream reason/next_action/activity/verification_gate and delivery prose; preserve closed schemas and review-batching semantics. Controller alone journals validated CONTROL events using payload_hash/evidence and existing hash chain; evidence comments retain digest_sha256.

Keys: configuration/source/object/rule/candidate/old-new-semantic-hashes/occurrence-sequence. PENDING: persist outbox/payload/stable delivery_id before send; recovery sends. Persist pre-transport attempt. UNCERTAIN: sent/outcome unknown; unacknowledged-attempt recovery retries identical ID/bytes. ACKNOWLEDGED: persist received authenticated ID/payload-bound acknowledgement before checkpoint. After-ack/pre-checkpoint crash: use durable receipt, else UNCERTAIN. Receiver atomically persists ID/payload/receipt; mismatches refuse, duplicates re-acknowledge. Restart verifies chains/re-observes/reports gaps; actions never replay. Independently monitored durable heartbeat exposes instance/sequence, last cycle, coverage and delivery age. External supervision signals MISSED_HEARTBEAT after its approved deadline even when watcher/hook stops.

## Bounded trial

Explicit owner approval is required before any live run. Pin configuration, sources, hook, budgets, thresholds and automatic stop within 24 hours. Measure requests/quota, detection/delivery latency, false/duplicate/missed alerts, stale coverage, resource use and restart/heartbeat recovery. Exercise synthetic anomalies without modifying live records. Stop on expiry, owner request, integrity/authentication failure, budget breach or unexpected mutation/model invocation. Preserve evidence; owner dispositions results before extension.

## OPEN DECISIONS

1. Placement: inside the controller or separate service?
2. Which trusted sources supply local run status?
3. What inbound interface does the lead accept?
4. What default polling, digest, freshness and heartbeat intervals apply?
5. Approve association/base bindings/idle thresholds; implementation blocked.
