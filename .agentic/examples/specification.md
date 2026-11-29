# Synthetic specification example

<a id="section-0"></a>
## Profile

all five modules are off because this is an inert demonstration.

<a id="section-1"></a>
## Problem

demonstrate the machine format using a constant formatter.

<a id="section-2"></a>
## Scope

one return value; storage and live actions are excluded.

<a id="section-3"></a>
## Design

a local formatter returns one literal value.

<a id="section-4"></a>
## Requirements

the canonical requirement is in the machine block.

<a id="section-5"></a>
## Tests

compare the return value with the expected literal.

<a id="section-6"></a>
## Work items

implement the formatter and its unit test.

<a id="section-7"></a>
## Traceability

the machine rows bind the requirement, component, test and work item.

<a id="section-8"></a>
## Glossary

the machine glossary defines the single capitalized state.

<a id="section-9"></a>
## Evidence

this is synthetic, with no observed execution or review.

<a id="section-10"></a>
## Decisions

the example owner chose one format.

<a id="section-11"></a>
## Schemas and examples

the labelled schema and example below are data, never executed.

<a id="section-12"></a>
## References

no external versions are claimed.

<a id="section-13"></a>
## Delivery

delivery would require implementation and independent review; this example grants no authority.

<a id="REQ-001"></a>
<a id="COMP-001"></a>
<a id="TEST-001"></a>
<a id="WI-001"></a>
<a id="ready"></a>
<a id="evidence-1"></a>
<a id="decision-1"></a>

```awf-spec-json
{
  "format": "awf-spec-1",
  "id": "SYNTHETIC-FORMATTER",
  "version": "1",
  "members": [
    "specification.md"
  ],
  "profile": {
    "P-1": {
      "enabled": false,
      "reason": "inert synthetic text formatter"
    },
    "P-2": {
      "enabled": false,
      "reason": "inert synthetic text formatter"
    },
    "P-3": {
      "enabled": false,
      "reason": "inert synthetic text formatter"
    },
    "P-4": {
      "enabled": false,
      "reason": "inert synthetic text formatter"
    },
    "P-5": {
      "enabled": false,
      "reason": "inert synthetic text formatter"
    }
  },
  "requirements": [
    {
      "id": "REQ-001",
      "anchor": "REQ-001",
      "statement": "the formatter returns [[READY]]",
      "component": "COMP-001",
      "environment": "offline unit test",
      "technology": "plain text"
    }
  ],
  "components": [
    {
      "id": "COMP-001",
      "anchor": "COMP-001",
      "description": "text formatter"
    }
  ],
  "tests": [
    {
      "id": "TEST-001",
      "anchor": "TEST-001",
      "environment": "offline unit test",
      "expectation": "output equals the literal ready value"
    }
  ],
  "work_items": [
    {
      "id": "WI-001",
      "anchor": "WI-001",
      "tier": 3,
      "round_cap": 3,
      "scope": [
        "src/formatter.py",
        "tests/test_formatter.py"
      ],
      "dependencies": [],
      "estimate": 1,
      "uncertainty": null
    }
  ],
  "traceability": [
    {
      "requirement": "REQ-001",
      "component": "COMP-001",
      "test": "TEST-001",
      "work_item": "WI-001"
    }
  ],
  "glossary": [
    {
      "term": "READY",
      "aliases": [],
      "definition": "the literal ready value",
      "anchor": "ready"
    }
  ],
  "schemas": [
    {
      "block": "value-schema",
      "id": "urn:spec:value"
    }
  ],
  "examples": [
    {
      "block": "value-example",
      "schema": "value-schema"
    }
  ],
  "digests": [
    {
      "subject": "#value-example",
      "convention": "block-lf",
      "sha256": "ac8a678ef912430809ab85a0f09486cde4bdea72aa47580f7d1740c7bdb2de14"
    }
  ],
  "external_versions": [],
  "evidence": [
    {
      "id": "EV-1",
      "anchor": "evidence-1",
      "kind": "ASSUMPTION",
      "description": "illustration only; no formatter was built or tested"
    }
  ],
  "decisions": [
    {
      "id": "DEC-1",
      "anchor": "decision-1",
      "owner": "example owner",
      "value": "plain text",
      "default": "none",
      "consequence": "one output format"
    }
  ]
}
```

```awf-schema-json value-schema
{"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": "urn:spec:value", "type": "string", "const": "ready"}
```

```awf-example-json value-example
"ready"
```
