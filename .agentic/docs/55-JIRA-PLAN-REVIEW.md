# Jira plan format and review

Planning takes accepted [specification](54-SPECIFICATION-FORMAT.md) bytes,
reviewed configuration and existing-ticket snapshots. Only apply writes Jira.

## Proposal and configuration

The [schema](../schemas/jira-plan-proposal.schema.json) defines closed objects. IDs are local.
Adoption requires explicitly listed observed keys (`existing_epic_key`,
`existing_issue_key`, `existing_demo_issue_key`) and unchanged expected fields.
Matching fields alone never adopt unlisted issues; adoption may add Sprint membership/links.
Source digest binds specification bytes. Each
acceptance criterion cites requirements; each ticket names a
specification test, estimate assumptions, priority, risk tier, FULL closure,
dependencies, files/components, explicit `story_points` and a proposed `milestone` Release ID. Milestones declare `demo_story_points` and `demo_priority`.
Epics declare a deliverable component
and relative size from 1, 2, 3, 5, 8, 13, 21.

Pass planning JSON containing `jira.planning`:
`team`, `sprint_length_working_days`, `capacity_working_days`, `lane_capacity`,
`start_date`, `sprint_goal`, `labels`, and `field_mapping` with site-specific
`team`, `start_date`, `story_points` IDs. `planning_defaults` must match. Missing team/capacity refuses.

Also configure `jira.project_key`, `jira.scope`, lane limits,
`execution.risk_tiers` and calendar timezone, `work_mode`, ISO
`working_weekdays`, `holidays`.

## Deterministic builder and checker

The builder refuses coverage gaps, unjustified tickets and
cycles. Minute-named graph fields carry
abstract centiday ticks. Dependencies, file serialization and lane capacity
constrain dates, rounded to occupied working days. Epic dates span
children. The critical path measures dependencies, without resource limits.
Critical-path priorities rise one level, capped at Highest.

Only the next Sprint receives initially unblocked tickets fitting capacity and
dates, ordered critical path, priority, ID. Later tickets and demo Stories stay
dated in the backlog; the builder omits their Release association. Later Sprints remain unassigned.
Milestones produce dated Releases and linked demo Stories. Prerequisites must
finish by Release; next-Sprint demos require selected prerequisites.
Sorted inventories make sealing order-independent.
Sorted-key UTF-8 JSON seals everything except `plan_sha256`.

The checker takes relative proposal/spec/config/plan/existing paths.
Snapshots supply observed keys/summaries: 0 PASS, 1 mechanical failure, 2 invalid/unavailable. Callers own snapshots.

`jira-plan apply --plan PATH --approval PATH` reloads the protected
`verify-approval` result: an unedited trusted-owner GitHub comment binding the
same plan, specification and PASS review. It rechecks accepted policy, retained
bytes and expiry against trusted time before writes. Summaries grant no authority.
Use reviewed adapter-module/SHA-256/config injection for the
reference Jira transport. Disabled Jira prints provisional records without
loading adapters. Explicit observed keys/Release IDs/Sprint IDs reuse items;
revisions require adoption of earlier writes. Operations retain intent,
read back, and stop on mismatch/unknown without reissue. Sprint dates resolve
before creation; Releases precede Epics, tickets, links, assignments and demos.

## Independent review

Attach the complete mechanical output. Record all twelve integer marks 0–10,
reasons, findings with evidence and dispositions in the
[review schema](../schemas/jira-plan-review.schema.json). Records bind SHA-256 of the actual plan and checker-report file bytes.
Inventory six `inputs` and earlier reviews chronologically.
Validation replays each checker, recomputes digests and verifies the complete
previous-record digest chain. Specification-content history binds plan lineage and ticket, refusing gaps, resets and fourth rounds. Every
non-PASS check seeds a retained Major finding (`seed_id` = criterion ID);
missing seeds refuse. Prior findings retain identity through closure.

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
Epic/ticket stays within configured project, team and label/component scope.
Existing-Epic selectors apply only to an explicit `existing_epic_key`;
new Epics need no existing key. Restricted selectors combine with AND;
arbitrary JQL and unsupported selector modes refuse.

Pass requires no open Blocker, all Majors fixed or owner-accepted, and every
mark at least 9 except one 8. Contradictory marks refuse. Ten requires no findings for that criterion;
unfixed Majors/Blockers forbid 8+. An accepted Major exempts its criterion
below 8 when all other outstanding findings are also owner-accepted, including
Minors. Boundary findings cannot be waived.

FIXED requires a previous finding and PLAN_CHANGE resolution bound to a new
plan digest. OWNER_ACCEPTED requires OWNER_DECISION resolution naming the
plan digest and a decision file's path/digest. That file binds kind, plan,
finding, actor and reason; an actor string alone proves nothing. The offline
validator checks consistency, not owner authenticity. Approval re-verifies owner records. Failed round three returns
OWNER_DECISION_REQUIRED. Approval text shows round/cap; passing needs independent review and owner approval.
