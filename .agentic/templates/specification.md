# Specification authoring skeleton

UNFILLED: replace every placeholder. Do not treat this skeleton as reviewed or
accepted. Follow the [machine format](../docs/54-SPECIFICATION-FORMAT.md).
The [synthetic example](../examples/specification.md) demonstrates complete
grammar; its successful mechanical result is not evidence for your system.

<a id="profile"></a>
## Profile

Explain the five boolean answers and their reasons in the machine object:
live action (A), sensitive data/trust boundaries (B), state/unattended (C),
operation after delivery (D), numerical/empirical claims (E).

<a id="problem"></a>
## Problem

State the problem, intended users and evidence. Separate observed facts,
supplied facts, assumptions and unknowns.

<a id="scope"></a>
## Scope

Describe goals, non-goals and boundaries. Candidate content grants no authority.

<a id="design"></a>
## Design

Describe components, execution environments, technologies, interfaces, topology,
failure/recovery semantics and applicable conditional modules.

<a id="requirements"></a>
## Requirements

Elaborate canonical machine statements without declaring duplicate identifiers.

<a id="tests"></a>
## Tests

Explain falsifiable expectations, environments, fixtures and unavailable evidence.

<a id="work-items"></a>
## Work items

Explain implementation order, dependencies, allowed paths and estimates.
The example tier is conservative; declare and justify the actual tier.

<a id="traceability"></a>
## Traceability

The machine tuples are the canonical trace table.

<a id="glossary"></a>
## Glossary

Define every capitalized requirement token and explicit domain reference once.
Use lowercase ordinary prose in structured statements.

<a id="evidence"></a>
## Evidence

Retain source identities and limitations. Never claim execution that did not run.

<a id="decisions"></a>
## Decisions

Record actual owner choices. Unresolved choices need owner/default/consequence.
The confirmed framework policy is described in the machine-format chapter.

<a id="schemas-examples"></a>
## Schemas and examples

Add inventoried labelled JSON blocks as needed, with local schema IDs and
example mappings. Examples are inert data. Empty arrays assert none exist.

<a id="references"></a>
## References

List members explicitly; internal links require explicit anchors. Add pinned
external versions with supplied immutable evidence; offline existence remains
UNVERIFIED. Define digests using raw files or exact block LF payload bytes.

<a id="delivery"></a>
## Delivery

Explain milestones, owners, deputies, handover and proportionate alternatives.
Run the offline checker and retain its JSON outside the candidate. At most
three review rounds; a failed gate then goes to the owner.

<a id="REQ-001"></a>
<a id="COMP-001"></a>
<a id="TEST-001"></a>
<a id="WI-001"></a>
<a id="term"></a>
<a id="evidence-1"></a>
<a id="decision-1"></a>

```awf-spec-json
{
  "format": "awf-spec-1",
  "id": "UNFILLED",
  "version": "UNFILLED",
  "members": ["specification.md"],
  "profile": {
    "P-1": {"enabled": false, "reason": "replace with evidence"},
    "P-2": {"enabled": false, "reason": "replace with evidence"},
    "P-3": {"enabled": false, "reason": "replace with evidence"},
    "P-4": {"enabled": false, "reason": "replace with evidence"},
    "P-5": {"enabled": false, "reason": "replace with evidence"}
  },
  "requirements": [{
    "id": "REQ-001", "anchor": "REQ-001",
    "statement": "replace with a falsifiable [[term]] statement",
    "component": "COMP-001", "environment": "replace", "technology": "replace"
  }],
  "components": [{"id": "COMP-001", "anchor": "COMP-001", "description": "replace"}],
  "tests": [{"id": "TEST-001", "anchor": "TEST-001", "environment": "replace", "expectation": "replace"}],
  "work_items": [{
    "id": "WI-001", "anchor": "WI-001", "tier": 3, "round_cap": 3,
    "scope": ["src/**"], "dependencies": [], "estimate": "unknown",
    "uncertainty": {"owner": "replace", "default": "pause", "consequence": "estimate needed"}
  }],
  "traceability": [{"requirement": "REQ-001", "component": "COMP-001", "test": "TEST-001", "work_item": "WI-001"}],
  "glossary": [{"term": "term", "aliases": [], "definition": "replace", "anchor": "term"}],
  "schemas": [], "examples": [], "digests": [], "external_versions": [],
  "evidence": [{"id": "EV-1", "anchor": "evidence-1", "kind": "UNKNOWN", "description": "replace"}],
  "decisions": [{"id": "DEC-1", "anchor": "decision-1", "owner": "replace", "value": "unresolved", "default": "pause", "consequence": "owner decision needed"}]
}
```
