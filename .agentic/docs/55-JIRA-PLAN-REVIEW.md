# Jira plan format and review

Offline slice 1 takes accepted [specification](54-SPECIFICATION-FORMAT.md) bytes,
reviewed configuration and existing-ticket snapshot. It grants no authority
and performs no external actions.

## Proposal and configuration

The [proposal schema](../schemas/jira-plan-proposal.schema.json)
defines closed objects. IDs are local proposals. An optional Epic
`existing_epic_key` identifies existing membership, never an update. The source SHA-256 binds all specification bytes. Every
acceptance criterion cites requirements; each ticket names a
specification test, estimate assumptions, priority, risk tier, FULL closure,
dependencies, files or components. Epics declare one deliverable component
and a relative size from 1, 2, 3, 5, 8, 13, 21.

Supply `jira.planning` in the configuration passed to this library:
`team`, `sprint_length_working_days`, `capacity_working_days`, `lane_capacity`,
`start_date`, `sprint_goal`, `labels`, and `field_mapping` with site-specific
`team`, `start_date`, `story_points` field IDs. The proposal's `planning_defaults` must match. Missing team or capacity refuses.

Configuration also supplies `jira.project_key`, `jira.scope`, execution lane
limits, `execution.risk_tiers` and `operating_calendar`: timezone, `work_mode`,
ISO `working_weekdays` and `holidays`. Both calendar modes honor explicit days.

## Deterministic builder and checker

`agentic.jira_plan.build_plan` refuses coverage gaps, unjustified tickets and
cycles, reusing the ticket graph planner. Minute-named graph fields carry
abstract centiday ticks. Dependencies, file serialization and lane capacity
constrain dates, rounded to occupied working days. Epic dates span
children. The critical path measures dependencies, without resource limits.
Critical-path priorities rise one level, capped at Highest.

The next Sprint holds only initially unblocked tickets, ordered critical path
first, then priority and ID, whose total effort fits capacity and scheduled
dates fit the Sprint. One-based milestones produce Sprint-end Release dates and inert demo-Story
fields naming demonstrations, checks and prerequisites. Milestones refuse when prerequisites finish late or lack selection into that
or an earlier Sprint. Only next-Sprint selection exists here: later assignments
are never inferred from due dates. Epic, ticket, dependency, milestone and
calendar inventories are sorted by ID/date/value before sealing; submission
order cannot change output. Compact sorted-key UTF-8 JSON seals the output
except `plan_sha256`.

Run `python -B .agentic/scripts/check_jira_plan.py --root ROOT --proposal P --spec S --config C --plan L --existing E`.
All five paths are explicit relative input files. `E` supplies existing summaries, including Epics. The checker recomputes results. Exit 0 means PASS, 1 means
mechanical failure, 2 means invalid, unsafe or unavailable inputs. All results
carry `execution_authority: false`. Snapshot completeness and authenticity remain caller obligations.

## Independent review

Attach the complete mechanical output. Record all twelve integer marks 0–10,
reasons, findings with evidence and dispositions in the
[review schema](../schemas/jira-plan-review.schema.json). Records bind SHA-256 of the actual plan and checker-report file bytes.
Each record inventories its six `inputs` files. Run
`check_jira_plan.py --root ROOT --review R --previous R1 --previous R2`,
supplying every earlier record chronologically (none for round one).
Validation replays each checker, recomputes digests and verifies the complete
previous-record digest chain. Gaps, resets and fourth rounds refuse. Every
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
validator checks consistency, not owner authenticity. Slice 2's approval step
re-verifies owner records before use. Failed round three returns
OWNER_DECISION_REQUIRED. Passing still needs independent review and owner approval.
