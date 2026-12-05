# Document, decision and evidence ports

AWF-323 slice 1 provides offline reference adapters. Real HTTP adapters are outside
this slice. The ports grant no merge, release, adapter-enablement or owner authority.

## Reviewed settings

The optional `document_evidence` section in project configuration has `document`
and `evidence` objects, each with `enabled: false` and `adapter_id: null` by default.
Omitting the section keeps both OFF. Enable each separately through a reviewed
settings change, binding a logical adapter identity. No site address or credential
is shipped. `responsible_reviewer_ids` defaults to an empty list;
`signoff_ttl_seconds` defaults to 900 and cannot exceed 900.
See the [closed settings schema](../schemas/document-evidence-settings.schema.json).

## Host boundary

[DocumentPort and EvidencePort](../lib/agentic/document_evidence.py) read an exact
[AWF-321 reference](56-REVISION-PINNED-REFERENCES.md). Document writes publish the
approved version; evidence writes store exact bundle bytes and return URI/SHA-256.
No newline normalization occurs. Provider callbacks must enforce conditional
version publication and immutable evidence identities. Readers return only
identity, pinned revision and content, or missing.

The [reference adapters](../lib/agentic/reference_document_evidence.py) wrap injected
backends; they contain no HTTP client. Configure a trusted host factory with accepted
default-branch configuration, authenticated source observation, system time,
independent approval admission and a protected durable journal outside workers.
Candidate records cannot supply these dependencies or assert acceptance.
`MemoryJournal` is an atomic test fake; live execution requires a durable host
implementation of the documented `Journal` protocol. No live adapter is enabled here.

Only `build_controller_apply` issues a transient write capability, bound to exact
operation request and content digest. Direct adapter calls and forged capabilities
refuse. The deterministic operation ID binds target, revision, digest and accepted
configuration. Retain INTENT atomically before any write. Every completed write is
read back and compared by value, including recomputed content SHA-256; a provider's
write response alone is insufficient. Retained evidence contains metadata and
digests, never document contents, bundles or raw provider diagnostics.

Adapters raise `PreSendRefused` only for pure preflight failures while the capability
remains unconsumed; apply closes INTENT as NOT_SENT, returns VALIDATION_REFUSED and
leaves the scope available. The reference adapter checks arguments and copies the
request before `require_write_capability` consumes the capability immediately before
the backend callback. It never translates backend exceptions: even `PreSendRefused`
after consumption is UNKNOWN_OUTCOME, with pinned read-back and no reissue. Every
port implementation must consume the capability before any backend access or effect.

A mismatch or unknown outcome returns UNVERIFIED and stops the configured adapter
scope. A crash leaves INTENT, which also stops subsequent writes. Never reissue,
even under another operation ID. An observed identical operation returns its
retained result without another write. Independent reconciliation is a host/owner
responsibility; this slice supplies no automatic reset or retry.

## Verified human sign-off

Issue a [sign-off request](../schemas/document-signoff-request.schema.json) before
publication, binding exact native document identity, revision, content digest,
accepted configuration, unique request ID and expiry. `signoff_text` renders its
canonical digest in one exact approval line. The trusted observer retrieves an
immutable human source record by ID; candidate-supplied raw source is insufficient.

`verify_signoff` requires a trusted owner or named responsible reviewer from accepted
configuration, exact raw text/digest, unchanged creation/update time, provider time
within the pre-issued window and current system time, plus an atomic single-use
request/source replay ledger. It rechecks accepted configuration. Stale revisions,
edits, untrusted actors, expired requests and replay return UNVERIFIED. Verification
confers no execution authority. Document apply requires this verification itself;
a caller-provided VERIFIED label cannot substitute.

Apply completes pure sign-off, adapter identity, configuration, approval and expiry
checks, then atomically admits intent before consuming either sign-off ID. Fenced
or in-flight operations return VALIDATION_REFUSED without consumption; an observed
identical operation returns its cached result without consuming the presented
sign-off. The adapter completes pure preflight before `require_write_capability`
atomically consumes both sign-off IDs at the effect boundary. A refused pure check
leaves the original sign-off usable within its validity window; a consumption replay
refusal closes the admitted intent as NOT_SENT.
Approval, configuration or time can change between the last check and journal.begin;
the guarantee is admission at the last check, not a transaction across host callbacks.
Every adapter must consume the capability immediately before any backend access or
effect, and before returning. Returning with an unconsumed capability is a protocol
violation: apply attempts pinned read-back, records STOPPED/UNKNOWN_OUTCOME and fences
the scope without reissue, even if the receipt and read-back match.

## Offline fallback and tests

Disabled or absent adapters produce local provisional AWF-321 records without
transport, approval-observer or clock calls. Retain these in protected local state.
Adopt later only through `references.adopt` with an explicit native key and matching
observed revision/digest; adoption performs no external write. Unadopted references
remain UNVERIFIED. Shared reference metadata checks reuse the existing credential
detectors, including tokens embedded after word characters.

`test_document_evidence_ports` uses fake backends and journals for AC1-AC5, with
socket access denied during round trips. CI needs no live service, paid call,
credential or provider account. Test results are local evidence, not human sign-off.
