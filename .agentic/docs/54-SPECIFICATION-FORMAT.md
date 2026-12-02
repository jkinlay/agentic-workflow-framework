# Specification machine format

The [authoring template](../templates/specification.md) and
[synthetic example](../examples/specification.md) illustrate `awf-spec-1`.
The generated [document schema](../schemas/specification-document.schema.json)
defines required fields and closed objects. Structured claims belong to exactly
one `awf-spec-json` fenced JSON object; prose elaborates them without competing
trace tables or identifier declarations.

Use UTF-8 without BOM. Fences start in column one with exactly three backticks;
payloads use LF and end with a newline. Other fence dialects are refused.
Required level-two headings, exactly once each: Profile, Problem, Scope, Design,
Requirements, Tests, Work items, Traceability, Glossary, Evidence, Decisions,
Schemas and examples, References, Delivery. Give each heading an explicit,
unique `<a id="name"></a>` anchor. Every located inventory row names an anchor.
Anchors use ASCII letters followed by letters, digits, underscores or hyphens.

The machine object contains:

- `format`, `id`, `version`, and `members`: the complete explicit input inventory,
  including the specification. Paths are relative to `--root`.
- `profile`: P-1 through P-5, each with boolean `enabled` and nonempty `reason`.
- `requirements`, `components`, `tests`, `work_items`: unique IDs respectively
  `REQ-`, `COMP-`, `TEST-`, `WI-` plus at least three digits. Each has `anchor`.
  Requirements name statement, component, environment and technology; tests
  name environment and falsifiable expectation.
- `traceability`: requirement/component/test/work_item tuples. Every declared
  requirement, component, test and work item participates; referenced IDs exist;
  components agree with requirements. Duplicate tuples fail.
- Work items declare tier 1–3, round_cap 1–3, nonempty scope allow-list,
  acyclic dependencies and nonnegative engineer-day estimate. Literal `unknown`
  requires `uncertainty` with owner/default/consequence; numerical estimates use
  null uncertainty. Scope supports whole `*` or `**` components.
- `glossary`: term, aliases, definition, anchor. Spellings are case-sensitive
  and globally unique. Every entry must be used in a requirement. Use
  `[[multiword term]]` for explicit references. All capitalized requirement
  tokens, including sentence starts, need definitions except identifiers and
  SHALL/SHOULD/MUST/MAY/NOT/AND/OR. Write ordinary prose in lowercase.
- `schemas` maps block names to unique `urn:spec:` IDs; `examples` maps blocks
  to schema block names. Fences are `awf-schema-json NAME` and
  `awf-example-json NAME`. Every discovered block is inventoried. Schemas declare
  Draft 2020-12; references use only inventoried IDs or JSON pointers. Recursive
  references, nested base changes and unknown formats are refused. Format
  checking is explicit; examples are never executed.
- `digests`: subject, SHA-256, convention. `raw` subjects are inventoried files;
  `block-lf` subjects are `#NAME`, hashing exact UTF-8 LF payload bytes including
  the terminal newline. Specification/self-covering blocks are prohibited;
  digest declarations cannot form dependency cycles.
  Only SHA-256 hex claims (plain or 0x-prefixed) are supported; other digest notations are refused.
- `external_versions`: locator/version and nullable supplied evidence
  path/version/SHA-256. Offline upstream existence is always UNVERIFIED, even
  when supplied bytes match. Empty inventory makes no external claim.
- `evidence`: id/anchor/kind/description; kinds OBSERVED, SUPPLIED, ASSUMPTION,
  UNKNOWN. `decisions`: id/anchor/owner/value/default/consequence.

Internal Markdown links resolve only to inventoried files and explicit anchors.
Link sources and targets (anchors/headings) use rendered regions only, excluding HTML comments, fenced/indented blocks and inline code in specification strings, prose and inventoried Markdown; unclassifiable constructs fail SC-LINKS.
Use inline links or full reference definitions. Paths reject traversal,
absolute/device/UNC names, case aliases, percent encoding, short-name aliases,
non-ASCII spellings, symlinks, reparse points and hardlinks. No repository walk.
Limits: 128 members, 1 MiB/file, 8 MiB total, JSON depth 48/20,000 nodes,
32 schemas, 64 KiB/schema. Exceeding limits is unevaluated.

Run `python -B .agentic/scripts/check_specification.py check --root ROOT --spec RELATIVE_PATH`.
The read-only command writes one [mechanical JSON](../schemas/specification-mechanical.schema.json)
object to stdout; retain it externally. Exit 0 means all checks PASS, 1 completed
failures, 2 malformed/unsafe/unavailable/incomplete input. Stable IDs are
SC-INPUT, SC-FORMAT, SC-IDS, SC-TRACE, SC-WORK, SC-GLOSSARY, SC-SCHEMAS,
SC-DIGESTS, SC-LINKS, SC-EXTERNAL. Every non-PASS yields a deterministic
MAJOR finding seed under C-04 or C-11. Counts are informational: whitespace
words, longest prose paragraph excluding fences/tables/headings/anchors,
requirements/tests/work items and whole-word approved/qualified/applicable/TBD.

Confirmed owner decisions, 28 November 2026: independence for A/B requires a
different family or human (“Yes, adopt it”); marks reported, never gating
(“Yes, report marks”); no open Blocker, Majors fixed or owner-accepted with
reason (“Yes, adopt it”); shipped offline checking (“Yes, ship the script”);
three rounds then owner (“Yes, three then me”). Scope is confirmed: “Yes, core
in 1.9.7”. This checker establishes no acceptance or execution authority.
It cannot judge purpose, feasibility, factual truth, semantic contradictions,
test adequacy, safety, glossary completeness or reviewer independence.
