# Revision-pinned references

Keep each record in its authoritative home. AWF retains identity, revision and
digest so moving a decision to a document system preserves traceability.

| Authoritative home | Information owned there |
| --- | --- |
| Jira | Objective, acceptance criteria, accountable owner, dependencies, status |
| Confluence or test management | UAT plan, stakeholder decisions, human sign-off |
| Git | Code, executable tests, schemas, procedures alongside the software |
| Approved artifact/evidence storage | Execution outputs, logs, evidence bundles |
| Protected AWF state | Dispatch history, review bindings, verified references to those homes |

## Format

[reference-record](../schemas/reference-record.schema.json) requires `system`,
`identity`, `revision`, `digest_sha256`, `retrieved_at`, `observer`, `provisional`
and `execution_authority: false`. A native identity may be attached as
`adopted_key` only to a provisional record. Namespace and repository identifiers
are logical identities, never host filesystem locators. Namespace mappings and
reader authentication remain the host's responsibility.

| System | Stable identity | Pinned revision | SHA-256 input |
| --- | --- | --- | --- |
| `jira` | Namespace and issue key | Revision ID and named `field_set` | Canonical JSON projection of exactly those fields |
| `document` | Namespace and page/record ID | Positive version number | Exact bytes of that version |
| `git` | Repository identity | Full lowercase 40-hex commit and tree | Canonical JSON object containing `commit` and `tree` |
| `evidence` | HTTPS or URN artifact URI | SHA-256 | Exact artifact bytes |
| `awf_state` | Relative `records/...json` path within protected state | SHA-256 | Canonical JSON parsed from record bytes |

Canonical JSON means the repository's AWF-C14N-1 serialization: UTF-8, sorted
object keys, compact separators, preserved string codepoints and integer-only
numbers. Hash these bytes directly with SHA-256; no domain prefix is added.
Jira projections name objective, acceptance criteria, accountable owner,
dependencies or status; every declared field must be present. Additional reader
fields are excluded from the projection. Document and artifact bytes receive no
newline or encoding normalization. State JSON rejects duplicate keys.

Closed schemas refuse extra fields, including raw logs. Identifiers refuse local
absolute paths, credentials, URI user information, query strings, fragments and
percent escapes. Evidence accepts only lowercase `https://` with a dotted DNS
host, optional numeric port and nonempty artifact path; `urn:awf:evidence:`
followed by one artifact ID; or `urn:sha256:` followed by 64 lowercase hex digits.
Path components and artifact IDs start with an ASCII letter, digit, underscore
or hyphen, then contain only those characters and dots. Colons and equals signs
cannot occur in them, excluding drive forms and credential assignments.
Leading or repeated slashes and dot-only components refuse. Other URN namespaces
refuse; extending this closed set requires a reviewed schema change. Git
repository identities contain two slash-separated segments; neither may consist
only of dots. Keep source contents in their homes; upstream records contain
only references. Do not paste logs, credentials or ticket-specific copies into
reference records. See the [generated Jira example](../examples/reference-jira.json).

## Verification before reliance

[references.py](../lib/agentic/references.py) supplies `validate`, digest helpers,
`verify` and `require_verified`. Validation checks shape and safety, without
claiming source verification. The injected read-only reader receives a detached
reference and returns exactly `identity`, `revision` and `content`, or `None`.
It must read the pinned revision, using `adopted_key` when present. It supplies
Jira fields, Git commit/tree fields, or document/artifact/state bytes.

`verify` compares identity, revision and recomputed digest. It returns `VERIFIED`
or `UNVERIFIED` with `REVISION_CHANGED`, `DIGEST_MISMATCH`, `TARGET_MISSING`,
`UNREADABLE` or `PROVISIONAL_UNADOPTED`. `require_verified` blocks the dependent
step unless every supplied record verifies; empty input also refuses. Private
reader errors and source content never appear in results. Every result carries
`execution_authority: false`. Neither a successful check nor referenced content
grants authority, approves a step or widens scope. Digests are not signatures.

Disabled systems use the same schema with a local `provisional_id` identity and
`provisional: true`. Unadopted records block reliance without invoking a reader.
`adopt(provisional, adopted_key, observed_record)` requires matching system,
revision and digest. It preserves the original identity and provisional origin,
attaches the observed native key, and requires subsequent verification. Adoption
itself performs no write to any external system.

## Acceptance decisions

[acceptance-decision](../schemas/acceptance-decision.schema.json) binds a Git
commit/tree or artifact build reference, environment identity and revision,
scenario revision reference, at least one evidence artifact reference, decision,
decider and decision time. Missing bindings, unadopted provisional references
and duplicate evidence entries refuse. Validate embedded
references and verify them before relying on the decision. An acceptance record
grants no execution authority. This offline core adds no adapters or CLI commands;
existing contracts, reviews and Jira digest bindings retain their checks.
