# Reference Jira adapter configuration

Version 1.9.6. Review and SHA-pin the adapter configuration separately from the
accepted project configuration. The inert generated example is
[`reference-controller-adapter.json`](../examples/reference-controller-adapter.json).
Configure credential environment-variable names only.

`jira.credential_type` is mandatory and selects exactly one protocol:

| Value | Authorization | REST base |
| --- | --- | --- |
| `oauth` | Bearer token from `token_env` | `https://api.atlassian.com/ex/jira/<cloud_id>` |
| `scoped_api_token` | Basic email:token from `email_env` and `token_env` | Same gateway |
| `unscoped_api_token` | Basic email:token from `email_env` and `token_env` | Configured `site` |

OAuth omits `email_env`; API tokens require a distinct email variable.
Missing credentials/unsupported combinations refuse. Child environments strip both
variables. Never retain headers, Basic encodings, HTTP debugging or raw exceptions.

`site` must be a credential-free HTTPS origin without even a trailing slash,
path, query or fragment. Pin `cloud_id`, `provider_project_id`, `project_key`
and `controller_actor_id`. The adapter anonymously matches `/_edge/tenant_info.cloudId`. OAuth additionally
matches the cloud ID and site URL in accessible resources. REST account and
project checks remain mandatory. No redirect is followed.

The authenticated account's `/myself.timeZone` must be an available IANA zone
for search. Enhanced GET `/rest/api/3/search/jql` explicitly requests
`issuetype,status,updated`, uses opaque provider tokens and requires `isLast`.
Each new traversal takes a fresh UTC observation. Its fixed JQL cutoff is the
start of that UTC minute, rendered as `yyyy-MM-dd HH:mm` in the account's zone,
with **exclusive** `updated < cutoff`. Ambiguous daylight-saving minutes refuse. The current partial minute is excluded;
counts describe that bounded query, not every recently updated issue.

Enhanced search is eventually consistent. A COUNTED result requires two
consecutive complete traversals with identical issue membership, status and
updated values (the adapter also compares issue type). This observes agreement,
not a transactionally consistent server snapshot. The first traversal emits no
countable items. Adapter continuation handles retain each opaque provider token
and traversal phase. A fresh cursor-less call replaces the observation.
Both traversals together must fit 20 search requests, 10,000 returned items,
16 MiB and 60 seconds; controller limits can be stricter. Duplicate IDs,
repeated tokens, malformed pages, missing fields, drift or exhausted limits
leave counts UNOBSERVED. No provider total is synthesized.

`status_map` values are **status IDs**, never transition IDs or display names.
The shipped PROJECT_CONFIG names (`Ready`, `In Review`, etc.) are placeholders,
not usable live IDs. In a three-status project, an explicitly reviewed mapping
can assign both logical `in_progress` and `in_review` to the same observed
In Progress status ID; PR_READY is then a no-op when already there. Alternatively,
retain the required mapping keys and set `lifecycle_writes.in_review: false`.
Do not silently invent an In Review status. Owner-closure holds still apply.

`merged_status_id` and `merged_transition_id` are separate identities. Before
any transition POST, the adapter GETs the issue's available transitions and
requires the selected transition's `to.id` to equal the planned status ID.
Absence or mismatch refuses before recording an attempt or writing. Existing
pre-read, durable attempt, readback, unknown-outcome and no-replay protections
remain; AWF-175 changelog pagination is deferred, including the 100-entry cap.

Fake-HTTP tests do not qualify tenants. Supervise read-only probes; separately approve writes.

## Approved-plan ports

Only the controller's verified `apply_plan` calls `create_epic`, `create_plan_ticket`, `create_release`,
`link_issues`, `ensure_next_sprint`, `assign_to_sprint` using its process-local
capability. Direct calls refuse before HTTP. Requests bind `operation_id`,
`plan_id` (approved digest), accepted `project_id` and, for
Epics/leaves/Releases/links, `plan_item_id`. Retained `(plan_id, plan_item_id)`
intent fences changed operations; retries return observations.
`create_ticket` refuses `plan_id`; legacy interfaces unchanged.

Adapter configuration `jira.plan_writes.field_ids` must map `team`, `start_date`,
`story_points` and `sprint` to distinct fields. Sprint operations require
`jira.plan_writes.board_id`; creation also requires `sprint_name_pattern` containing
`{start_date}` and `sprint_length_days`. No tenant field or board defaults exist.

Epics carry summary, description, Team ID, start/due dates, labels and story
points (1,2,3,5,8,13,21); Tasks/Stories add `issue_type`, priority, `parent_epic`,
`fix_version` (Sprint-assigned only; backlog omits it). Descriptions become Jira documents. Releases carry name/start/release
dates; links source/target keys and direction; assignments issue/creation/Sprint IDs.

Intent precedes POST; retries require `OBSERVED`, unchanged intent. Read-back compares labels, Team IDs, fields and Markdown/ADF text by value. Genuine differences or unknown outcomes retain `STOPPED`
and report suspected external automation without reissue. A `STOPPED` plan record
stops plan ports only; legacy `create_ticket` follows its own per-operation rule.
Released/archived versions cannot become milestones. Release reuse requires a
retained operation or explicit `existing_release_id`, never name alone.
`apply_plan` validates all requests with the ports' shared validator, then checks
Release conflicts before resolving the Sprint **before all other writes**.
`ensure_next_sprint` accepts approved `start_date`/`end_date`; mismatches refuse
before creation/reuse. Dates use `jira.plan_writes.site_timezone` (IANA; default
UTC). Creation derives dates from active Sprint end and configured length.
No port starts/closes sprints or transitions issues. Assignment requires
plan's observed leaf creation and refuses active/closed membership.
Disabled Jira makes no requests.

Write records index `(specification_sha256, specification_item_id)` across plans.
Revisions explicitly adopt written resources: `existing_epic_key`,
`existing_issue_key` (tickets/demo), `existing_release_id`, `existing_sprint_id`.
Adoption writes nothing. Reports separate new `written`, retained `replayed`, `adopted`, fresh `observed` results and
`VALIDATION_REFUSED`, `OBSERVED_MISMATCH`, `UNKNOWN_OUTCOME`; only the latter two
report suspected external automation. Approval expiry is rechecked before each POST.
