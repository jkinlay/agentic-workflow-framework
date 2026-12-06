# Jira mutation scope

`observe_issue_policy(issue)` returns `issue_key`, `issue_type` (`LEAF` or
`EPIC`), `observed_at` and `snapshot` with `issue_id`, `project_key`,
`epic_ids`, `labels`, `component_ids` and `summary`. Observations must bind
the canonical requested issue. The lifecycle accepts observations at most
30 minutes old and rechecks immediately before mutation.

Inventory filtering alone does not authorize writes. Missing, malformed or
unrelated scope refuses mutations. Assignment adapters return scope fields
with `read_issue`; scope is checked before labels and again before comments.
Lifecycle and batch writes preserve identity, durable-stop, read-back and
no-Epic-transition guards.

The reference writer requires pinned accepted project-configuration evidence
and rechecks scope before HTTP POST. Its Epic observer follows at most 16
canonical same-project parents. Legacy custom Epic-link mappings require
separate qualification. Nonempty `additional_jql` refuses writes pending
qualified predicate support.

These guards do not qualify credentials, required transition fields or status
name/ID normalization. Test both admitted and unrelated issues, absent evidence,
and a scope change between reads and writes before activation. Use fake
adapters for these regressions; successful tests grant no Jira write authority.

Approved-plan ports use the same pinned accepted configuration and
`agentic.policy.inside_scope` admission. Epic creation admits its requested
labels; planned leaves admit labels and their same-project Epic parent, then
recheck the observed issue. Both dependency-link endpoints require admission.
Assignment binds the issue key and provider ID to this plan's retained,
observed creation operation and rechecks membership immediately before POST.

Project releases and board sprints require whole-project admission: issue
selectors cannot authorize project resources. Board location and release
project identity must match accepted configuration. Missing field/board mappings
refuse before HTTP. Unknown or mismatched writes durably stop subsequent plan
writes, including new operation IDs; reconciliation must establish external
facts without replay. Retained observations keep available actor/time values
or explicit unknowns. These ports perform no issue transitions.
