# Reporting 1.9.6: operator contract

## Construction

OFF; cleared/absent bindings suspend.
Restart consumes suspension without backfill. No chat/accounting/dispatch/Jira/merge/activation authority.

Owner-merged PRs select off/teams/slack/both with project/repository/scope/
platform/destination/revision/secret_ref bindings. `show`: fetched settings/commit
and safe differences. Working/branch edits including OFF: ineffective; merge/fetch applies next load. Unverified/malformed policy refuses.
`operating validate --file` checks offline shapes; reachability/membership stays UNOBSERVED. Invalid bindings refuse before credentials.
Never retarget corrections/reset attempts.

configure_reporting requires provenance-matching trusted root; factories rederive policy from validated snapshot/governance/root. Require reviewed context/sender/channel IDs.
env:VARIABLE resolves references; owners manage permissions/rotation.

## Sources/periods

Ports reread digest-bound evidence; reporting_sources binds scope/maximum 100 PRs.
Periodic reports preserve AWF-244's read-only held/withdrawn/exhausted PR identities/recovery reasons.
Accounting: accepted setting/attributed ledger. Completed-cohort means/totals; canonical-observation forecasts. Missing data: unavailable.

AWF-244 supplies timezone/calendar: default EoD 17:00 Europe/London; 24/7 hourlies;
UTC identities distinguish DST folds. Downtime retains snapshots:
labelled hourly CATCH-UP/maximum two EoDs. Generation advances seven days/cycle. EoD excludes later merges. Invalid times/order/forecasts
invalidate affected figures, preserving reports/alerts.
Unknown inventory/dates prove no defects; elapsed statistics identify coverage.

Limits: Slack 12,000/Teams 20,000 UTF-8 bytes. Compact reports prioritize
decisions/count omissions; reporting-status retains complete hashed bodies. Identity/link failures refuse atomically.

## Usage snapshot

On-demand: `workflow.py --root PROJECT token-report --group-by all --format text`. Groups: ticket/epic/sprint/individual/project; JSON supported. OFF reads nothing. `--accounting on`: --ledger/--enrollments/--records. JSON: --forecasts/--attributions/--estimates; SQLite: --metadata-store/--attribution-store. Absent sources: USAGE_SOURCES_UNAVAILABLE, exit 0; Unknown isn't zero. usage_snapshot: controller/adapter reports; ticket-create: forecasts before creation.
Matching bounded in-memory copies span ledger/enrollment/metadata without locks; three attempts, then USAGE_SNAPSHOT_CHANGED. WAL refuses before SQLite opens sources; recovery requires trusted writers. No constructors/migrations/recovery. Hosts must detect whole-file metadata rollback; immutable rows cannot establish forecast-history continuity.

EoD Usage/detail_metrics covers totals/averages/denominators/coverage/forecast-versus-actual by tickets/Epics/Sprints/individuals/project. Unassigned/No Sprint/Unknown buckets exclude entity denominators. Preserve run-start Jira assignee. Forecasts retain original memberships/unique completed matched tickets/exclusions/signed actual-minus-forecast error. ROUGH: 1-9 measured samples; zero: labelled illustrative generic rates. Team: Jira display names; no account IDs/setter/rationale. Host-authenticated; destinations/authority unchanged.

## Delivery/deadlines

Sources: 30s via source_timeout(); expiry retains PARTIAL coverage,
unavailable totals/separate delivery admission. Delivered batches rotate one reobservation/cycle. Withdrawal corrects each delivery once;
delivered corrections seed restorations.

Per-platform: four advances, one historical reconciliation, 32 HTTP calls;
shared 30-second admission deadline. Alerts first; review reserves one advance.
NEW/RETRY preserve review admission. Retries overlap one periodic
class under original observation deadlines. Durable review/periodic
readback priority and hourly/EoD selection rotate. Join before retention/exit; counters/gates shared. Batches: one candidate; restorations share one drain. Observations check before/after
calls outside write transactions; cap: 15s.

Sustained overload (restart/new alert/candidate/hourly each turn; Teams ~2.2s/call, Slack ~1.5s/call) delays reviews: Teams alert (~26.4s)/review pre-POST (~21s) exceed 30s. Over 48 turns, longest review-attempt gaps: Teams 28/Slack 12. Alerts first; hourly/EoD/delivery/two-send ceiling/readback/reconciliation/charges unaffected. Fix: 1.9.8 follow-up.

HTTP: monotonic 15-second maximum spans DNS/body; expiry closes sockets.
Direct TLS ignores proxies; redirects/retries disabled. Delivery/cancellation/joins: **45 seconds**; sources/delivery: **75 seconds**,
excluding storage/host. Cancellation fences
reservation/transport entry, bounds joins. Noncooperative workers:
durable REPORT_DESTINATION_WORKER_NOT_QUIESCENT/revoked tokens.

Verification/payload/HTTP-budget admission precedes reservation. Validate immutable
policy before delivery; recheck default-ref identity/bindings pre-POST,
including injected senders. Cycles defer;
sends require fresh policy callbacks/loaders.
Retain factory/review gates; changed/unverified
identity forces full derivation. OFF/changed bindings refuse without state reset. Repeat candidate/window checks; recompute HTTP
time afterward. API acceptance (including Graph 201/chatMessage) proves
no landing. Timeouts require reconciliation; terminal rejection/absence permits one
retry, two sends across restart/concurrency. Unlisted: UNKNOWN.

Persist HTTP 429 Retry-After seconds (missing/invalid/Slack ratelimited: 60).
controller_report_cooldown covers reports/sender/destination changes/restarts:
Slack workspace/method; Graph tenant resources/methods. Verification, pagination
and readback check cooldown before admission. THROTTLED preserves SEND/RECONCILE;
read retries consume no send attempt. Two actual throttled POSTs become FAILED with
TWO_SEND_ATTEMPTS_EXHAUSTED.

## Retention/recovery

Filter credentials/resolved-values/paths before retention/rendering.
Enqueue validates bindings/intents pre-write; persist references only.
Custom resolvers prepare outside transactions. Link verification/filtering/rendering prepares immutable bytes; short transactions
recheck exact cursor/report/delivery/review dependencies before atomic persistence.
REPORT_PROJECTION_STATE_CHANGED refuses stale preparation until next cycle;
unrelated metadata cannot invalidate it. Unprepared transactional enqueue refuses.

Confirmation requires sender/destination/thread, final reserved delivery/hash
marker/normalized-content hash. Quote embedded markers. Invalid IDs/unknown
normalization remain UNKNOWN. Pagination: ten budgeted pages;
Graph links retain origin/resource.
JSONL: LOCAL_RECEIPT, channel_delivery:false. Review acknowledgement requires both
destinations' channel evidence; review/merge authority stays separate.

CLAIMED transfers to REPORTING after exact-payload retention;
REPORTING permits newer candidates. Recovery preserves send-started identities/attempts
when creating missing reports; provably unsent PREPARED claims release.
Live uninvoked retention failures release; restarts cannot infer proof.
Terminal failures: batches FAILED/members EXHAUSTED; platform successes survive.
Exhausted reviews generate one deduplicated owner alert. Failed alerts
enter nonrecursive periodic diagnostics: four identities/total; reporting-status retains all.

PENDING/ABSENT retry via rotation/fresh gates; THROTTLED awaits cooldown.
IN_FLIGHT/UNKNOWN reconcile without reposts. Missing gates/changed calendar/observation-budget refusal retain deferred evidence; restore evidence/calendar
or present a newly verified tuple.
Restoration readback survives withdrawal/cutoff; sends atomically charge windows
with fresh gates; exhaustion visibly defers until reopening.
Landed restorations seed withdrawal corrections. Correction/restoration chains
retain original channel roots separately from reply receipts across restarts.
WITHDRAWN/EXHAUSTED/terminal batches retain history; replay cannot revive them. Provider failures cannot block unrelated work.

Before migration disable/quiesce/reconcile/back-up; preserve intents/attempts.
`workflow.py reporting-status --state STATE --binding BINDING`.
