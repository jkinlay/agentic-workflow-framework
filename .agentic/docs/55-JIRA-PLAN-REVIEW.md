# Jira plan format and review

Offline, provisional slice 1 takes an accepted
[specification](54-SPECIFICATION-FORMAT.md), its exact UTF-8 Markdown bytes,
reviewed configuration and existing-ticket snapshot. It grants no authority
and performs no Jira, network, dispatch, approval or lifecycle actions.

## Proposal and configuration

The [proposal schema](../schemas/jira-plan-proposal.schema.json)
defines closed objects. IDs are local proposals, never existing Jira
keys to update. The source SHA-256 hashes all specification bytes, including
prose. Every acceptance criterion cites requirements; each ticket names a
specification test, estimate assumptions, priority, risk tier, FULL closure,
dependencies, files or components. Epics declare one deliverable component
and a relative size from 1, 2, 3, 5, 8, 13, 21.

Supply `jira.planning` in the configuration passed to this library:
`team`, `sprint_length_working_days`, `capacity_working_days`, `lane_capacity`,
`start_date`, `sprint_goal`, `labels`, and `field_mapping` with site-specific
`team`, `start_date`, `story_points` field IDs. The proposal's
`planning_defaults` must equal this complete object. There is no shipped team
name or implicit capacity. An absent or empty team refuses planning. This
library input contract adds no operating-settings or controller CLI wiring.

The configuration also supplies `jira.project_key`, `jira.scope`,
`execution.max_parallel_tickets`, `execution.max_lanes`,
`execution.risk_tiers` and `operating_calendar`. The latter declares timezone,
`work_mode` (`continuous` or `business_hours`), explicit ISO `working_weekdays`
and `holidays`. Both modes honor those explicit working days; no local clock
or inferred weekend policy is used. Calendar integration into the existing
operating-settings surface remains outside this slice.

## Deterministic builder and checker

`agentic.jira_plan.build_plan` validates inputs, refuses coverage gaps and
unreferenced tickets, and reuses the ticket graph planner. Cycles refuse.
Estimates have centiday precision; graph minute-named fields carry abstract
centiday ticks here, never elapsed minutes. Dependencies, file serialization
and the minimum configured lane capacity constrain scheduling. Dates use the
working day containing each start and last occupied tick. Epic dates span
children. Critical-path priorities rise one level, capped at Highest. Equal
choices use lexical ticket IDs.

The next Sprint holds only initially unblocked tickets, ordered critical path
first, then priority and ID, whose total effort fits capacity and scheduled
dates fit the Sprint. Milestone indices are one-based; each produces a Release
date on its Sprint's final working day and inert demo-Story fields naming
what to show, pass checks and required tickets. A milestone cannot precede
its prerequisites. Sorted-key compact UTF-8 JSON seals the complete output
except `plan_sha256` itself. No timestamps or random identities are added.

Run `python -B .agentic/scripts/check_jira_plan.py --root ROOT --proposal P --spec S --config C --plan L --existing E`.
All five paths are explicit relative input files. `E` is a supplied JSON array
of existing records containing summaries, including Epics. The checker
recomputes rather than trusting stored results. Exit 0 means PASS, 1 means
mechanical failure, 2 means invalid, unsafe or unavailable inputs. All results
carry `execution_authority: false`. Snapshot completeness and authenticity
remain caller obligations; empty supplied inventory is not a live observation.

## Independent review

Attach the complete mechanical output. Record all twelve integer marks 0–10,
reasons, findings with evidence and dispositions in the
[review schema](../schemas/jira-plan-review.schema.json). Bind the record to
the plan and mechanical digests; the offline gate checks recorded consistency,
not reviewer independence or owner authenticity.

| ID | Required challenge |
| --- | --- |
| J-01 | Every accepted requirement covered; every ticket justified. Mechanical. |
| J-02 | One deliverable component per Epic; coherent membership. |
| J-03 | Startable work, falsifiable criteria and named tests. |
| J-04 | One Sprint and one lane per ticket; sensible splitting. |
| J-05 | Complete acyclic dependencies; flag unordered file/component overlap. Mechanical. |
| J-06 | Recompute critical path, capacity, dates and Epic spans. Mechanical. |
| J-07 | Defensible estimates, assumptions, uncertainty and relative sizes. |
| J-08 | Consistent importance and critical-path priority. |
| J-09 | Configured tier review policy, eligible paths and FULL closure. Mechanical. |
| J-10 | Unblocked capacity-fitting first Sprint with a working goal. |
| J-11 | Demonstrable components, Release dates, demo checks and prerequisite links. |
| J-12 | Configured team, field mappings, labels, sizes and dates. Mechanical. |

Boundary, unscored: normalized duplicate summaries refuse; every proposed
Epic/ticket stays in the configured project and Epic/label/component scope.
Restricted selectors combine with AND; arbitrary JQL and unsupported selector
modes refuse. No existing item is transitioned. Later adapters must preserve
operation identities, per-write readback and stop-on-unknown behavior.

Pass requires no open Blocker, all Majors fixed or owner-accepted with reason,
and every mark at least 9 except at most one 8 without an open Major. Under the
30 November decision, a criterion whose only outstanding findings are
owner-accepted Majors is exempt; its mark stays below 8. Other criteria retain
the score threshold. Boundary findings cannot be waived. Fixes need evidence.
`evaluate_review` allows at most three rounds; failure at round three returns
`OWNER_DECISION_REQUIRED`, never an automatic fourth round. A passing record
still requires independent review and later owner approval binding before use.
