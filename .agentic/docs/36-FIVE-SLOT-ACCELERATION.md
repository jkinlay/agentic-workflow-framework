# Five-slot acceleration contract

The AWF 1.9.6 five-slot profile: one sole controller, one dedicated
adversarial-case handler, workers A-C. Reviewed Epic integration/PR steward:
deterministic non-model infrastructure, never a sixth agent. Reviewers run after
candidate freeze; independent-review requirements remain mandatory.

Negotiate capacity before dispatch. Fewer than five observed slots requires
reported degraded mode/explicit authorization evidence authenticated by host.
Reference validator checks evidence shape only, never grants authority or
silently reduces default. Every
role reports `RUNNING`, `PAUSED` or `BLOCKED`. Running roles cannot exceed
observed slots; non-running roles carry reason/resume trigger/evidence digest.
Degraded evidence names every paused role. Four-slot hosts
name the paused role; one-slot hosts cannot claim concurrent workers. `other_streams_continue` is derived from workers that are actually
running rather than asserted by the plan.

## Acceleration order

Before tests verify expected head/tree/harness digest/required refs/installed code origins; refuse mismatches. Record resolved/existing/empty/unique run directories. Derive status from observed counts; distinguish verified results/inferred causes/skips/unexecuted coverage. Retain detailed evidence outside upstream using sanitized references. Hashes identify bytes, never immutability.

1. Freeze the exact repository/PR/base/head/tree/manifest tuple and the canonical
   provider PR-body digest.
2. Run the permanently named `pre-controller-adversarial-regression-gate` over
   the complete ordered inventory in
   `validation/five-slot-adversarial-regressions.json`. The accumulated
   `race`, `alias`, `replacement-object`, `provider-identity` and
   `receipt-replay` categories are all mandatory. Each inventory member names a
   repository-relative Python artifact and a test that must exist in it.
   Receipts preserve inventory order and bind the frozen candidate, test ID,
   evidence path, exact artifact digest and host result digest into one
   recomputed execution digest. Receipt cardinality must exactly equal the
   frozen inventory cardinality before receipt iteration; duplicate, unknown,
   missing or trailing receipts fail before the full controller cycle.
3. Partition heavy tests deterministically into at most three resource-bounded
   shards. Every shard has an exact test list and result digest; the candidate,
   assignments and receipts produce one aggregate digest.
4. Run exactly one full suite against the frozen tuple, then one exact-tuple
   controller verification.
5. Preserve frozen independent-review completion, the publication scan, the deny
   scan, and final independent review in that order. Any tuple drift invalidates
   the chain and requires a new freeze.

Private deny baseline receipts follow the narrow, exact-tuple policy in
[`37-PRIVATE-DENY-SCAN.md`](37-PRIVATE-DENY-SCAN.md). They are separate from
publication-scan receipts; neither gate grants exceptions for the other.

Automatically canonicalize PR body: strict UTF-8, no BOM, LF endings/exactly one
trailing LF. Raw provider-body readback must equal canonical bytes before its
SHA-256 enters candidate tuple; semantically equivalent rewrites mismatch.

## Streams, Jira and findings

At lane split/base movement record pairwise path overlap/later lane's integration owner. Trial-integrate interacting candidates in intended squash order; validate affected CI shapes before landing. Preserve target protections unless explicitly authorized replacement changes them; test removed interfaces remain absent. Trials never replace final candidate review; obey queue merge methods.

Each worker has one dependency-ordered current deliverable. Running work
is `ACTIVE` and Jira `In Progress`. Paused and blocked started work stays
`In Progress` because those events do not write Jira; PR-ready work is `In
Review`. Remaining inactive work is `OPEN`/Jira `Open` or `ON_HOLD`/Jira `On
Hold`. Started work cannot return to `Open`. A stream blocker does not stop an
unblocked worker when capacity remains. Controller alone performs Jira
lifecycle writes/merge-count reporting; evidence validator performs neither.

Every accepted implementation critic finding joins permanent inventory with
stable regression ID/named test/evidence path.
The plan is rejected until each accepted finding has exactly one such member.
Deleting an accepted finding's regression is a tracked, manifest-bound
change, never ephemeral review. The PR 33 controller findings
remain individually mapped as `C33-F01` selected-engine parallel caps,
`C33-F02` unrelated-engine host caps, `C33-F03` queued sibling/retry
cancellation, `C33-F04` sanitizer receipt binding, and `CV33-F01` durable
quarantined-lease retention.

File broker persists `awf-heavy-validation-broker-state-3` under OS lock. `PARTIAL` or `FAILED` process-tree cleanup records a bounded
outcome, mechanism and timestamp against the exact lease ID and fencing token
before the launch gate releases queued work. Expiry retains all quarantined
worker, engine, GPU and named-resource claims across restart. Ordinary expired
leases remain reclaimable; ordinary `release` cannot remove quarantine. The
separate `release_quarantined` path requires a `TERMINATED` evidence envelope
with an allowlisted source, observation time and proof digest, itself bound by
digest to the exact lease and fence. Malformed, mismatched or non-quarantined
recovery requests fail closed. Live v2 state fails closed; empty v2 state
upgrades safely.

Result aggregate and serial-equivalence digests include each partition's
Windows launch artifact method and SHA-256. Omit per-run snapshot paths; sanitizer's reviewed digest remains receipt-bound.

## Reference command

`five_slot_acceleration.py` validates already collected evidence. It does not
launch the adversarial gate, shards, full suite, agents, Jira, reviews or provider
actions. Trusted host supplies pinned plan/inventory digests/local
body/raw provider readback. Passing receipts always report
`execution_authority: false` and `owner_ready: NO`.

## Host handoffs

Acknowledge briefs immediately; escalate missing acknowledgement after 15 minutes. Record host profile/dependency method/harness revision/observed capabilities via [worker brief](../templates/worker-brief.md). Freeze host configuration during runs. Interrupted runs are incomplete; reconcile all descendants before replacement work. Substituted evidence requires authorized degraded mode.
