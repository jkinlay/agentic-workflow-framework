# Specification review rubric

AWF 1.9.7. Normative specification rubric. A specification may not
redefine the gate. Existing AWF authority boundaries remain mandatory.

## Rules of use

- U-1 Passing requires findings and marks gates below.
- U-2 The author declares the profile; the critic checks it and may override an
  answer with recorded evidence.
- U-3 N/A requires a reason and is allowed only for a profile-off module.
- U-4 Run the shipped mechanical checker; attach its complete output. The critic
  reads that output instead of repeating mechanical checks by eye.
- U-5 Add no criteria. Map concerns to the nearest criterion, or propose a rubric
  change to the owner outside this gate.
- U-6 The critic does not edit the specification.
- U-7 Every finding needs a location, quotation or check result as evidence.
  Discard unsupported findings.

## Profile

Answer with booleans and reasons before review:

| Question | Yes enables |
| --- | --- |
| P-1 Can it change something live or act for a person? | A |
| P-2 Does it handle credentials/sensitive data or cross trust boundaries? | B |
| P-3 Does it hold state or run unattended? | C |
| P-4 Must someone operate it after delivery? | D |
| P-5 Does it make numerical or empirical claims? | E |

## Criteria

Review all twelve core criteria and enabled modules.

| ID | Criterion and required challenge |
| --- | --- |
| C-01 | Problem alignment: solves the stated problem; purpose changes have owner decisions. |
| C-02 | Scope discipline: explicit non-goals; backlog stays within scope. |
| C-03 | Coverage: required behavior and every interface have requirements. |
| C-04 | Internal consistency: statements, IDs, names and numbers agree. |
| C-05 | Clarity: a new reader can follow consistently defined terms. |
| C-06 | Evidence honesty: distinguish observed/supplied facts, assumptions and unknowns; claim only executed checks. |
| C-07 | Decision completeness: choices are made or have owner, default and consequence. |
| C-08 | Design concreteness: requirements name component, execution location and technology. |
| C-09 | Buildability: engineers can begin each item without unresolved design questions. |
| C-10 | Testability: requirements have falsifiable tests in named, available environments. |
| C-11 | Traceability: requirements map to components, work items and tests; items carry tier, cap, scope, dependencies and estimate. |
| C-12 | Proportionality/feasibility: fit people, time and problem; consider build versus buy. |
| A | Safety/authority: who authorises effects, no self-granted authority, stop mechanism. |
| B | Security architecture: topology, enforcement locations, identities, keys and data classes. |
| C | Failure/recovery: timeout, partial completion, restart; reconcile unknown outcomes before retry. |
| D | Operability/handover: runbooks, alerts, recovery objectives, named operators and deputies. |
| E | Quantitative rigour: lineage, point-in-time data, tolerances, seeds; separate software correctness from empirical claims. |

## Findings, marks and gate

Each finding records ID, criterion, severity, location, evidence, consequence and
closure condition. Blocker means unbuildable, unsafe, or unable to solve the
problem. Major means rework or a wrong result without preventing a start. Minor
means a local, cheap fix. Failed or unverified mechanical checks seed C-04/C-11
findings and must remain represented.
Seeds default to Major; critics may choose Minor or Blocker only with a stated severity reason; Minors remain nonblocking.

The findings gate requires no open Blocker and every Major fixed or owner-accepted
with a recorded reason. Minors do not block. Closure needs a specification change or
owner decision, never the author's explanation alone. Mandatory boundaries cannot
be waived. Retain findings and review history.

After findings, report one integer mark, 0–10, per applicable criterion, citing
its findings. Anchors: 2 absent/contradicted; 5 present but requires guessing;
8 actionable, remaining findings Minor; 10 no findings and clean mechanical
checks. An open Major/Blocker forbids 8+. Retained owner-accepted Majors also stay
below 8. Ten requires no findings for that criterion and all checks clean.
Show previous marks; first review uses null with FIRST_REVIEW. Exempt criteria
whose only open findings are owner-accepted Majors with bound reasons; other
applicable criteria need 9+, allowing one 8 with no open Major.

## Confirmed owner values

Confirmed 28 November 2026: A/B requires a different model family or human before
acceptance; report marks; original findings-only gate; shipped offline checker
with attached output; three rounds, then owner on failure. Unknown family fails
independence. Quotes: [confirmed defaults](../defaults/specification-review-policy.json).
30 November 2026: "Yes, same 9+ rule" replaced the findings-only gate;
"Yes, accepted Major can pass" added the exemption above. Three rounds remain.

Use [format](54-SPECIFICATION-FORMAT.md) and review template.
`check_specification.py validate-review` recomputes the gate and validates records,
with `execution_authority: false`. In 1.9.7 the reviewer and owner accept manually;
automatic acceptance wiring comes later. Round-three failure reports
OWNER_DECISION_REQUIRED, never an automatic fourth round.
