#!/usr/bin/env python3
"""Generate the versioned schema catalog. No runtime schema downloads."""
from __future__ import annotations
import argparse
import copy
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic import VERSION
from agentic.lane_labels import MAX_LANES, STREAM_LABELS


def obj(properties, **extra):
    return {"type": "object", "additionalProperties": False,
            "required": list(properties), "properties": properties, **extra}


def arr(items, minimum=0, **extra):
    return {"type": "array", "items": items, "minItems": minimum, **extra}


def text(minimum=1, **extra):
    return {"type": "string", "minLength": minimum, **extra}


def integer(minimum=0, **extra):
    return {"type": "integer", "minimum": minimum, "maximum": 9007199254740991, **extra}


def capacity(minimum=0):
    # Match planning's authenticated host/resource observation limit. This is
    # a serialization safety ceiling, not evidence of available host capacity.
    # Native operating streams retain their stricter twelve-stream bound.
    return integer(minimum, maximum=1000)


GIT_REPOSITORY = text(pattern=r"^(?!\.+/)(?![^/]+/\.+$)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def reference_schemas():
    """Closed, portable references; target contents are never embedded."""
    atom = text(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
    digest = text(pattern=r"^[0-9a-f]{64}\Z")
    git_sha = text(pattern=r"^[0-9a-f]{40}\Z")
    # Closed artifact forms: DNS HTTPS paths, AWF evidence IDs and SHA-256 URNs.
    # Components exclude colons/equality, escapes and dot-only path segments.
    label = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    component = r"[A-Za-z0-9_-][A-Za-z0-9_.-]*"
    evidence_uri = (rf"^(?:https://{label}(?:\.{label})+(?::[0-9]+)?/"
                    rf"{component}(?:/{component})*|urn:awf:evidence:{component}|"
                    r"urn:sha256:[0-9a-f]{64})\Z")
    native = {
        "jira": obj({"namespace": atom, "key": text(pattern=r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*\Z")}),
        "document": obj({"namespace": atom, "id": atom}),
        "git": obj({"repository": text(pattern=r"^(?!\.+/)(?![^/]+/\.+\Z)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")}),
        "evidence": obj({"uri": text(pattern=evidence_uri)}),
        "awf_state": obj({"path": text(pattern=r"^records/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.json\Z")}),
    }
    provisional = obj({"provisional_id": text(pattern=r"^urn:awf:provisional:[A-Za-z0-9_-]+\Z")})
    revisions = {
        "jira": obj({"id": atom, "field_set": arr(enum("objective", "acceptance_criteria", "accountable_owner", "dependencies", "status"), 1, uniqueItems=True)}),
        "document": obj({"version": integer(1)}),
        "git": obj({"commit": git_sha, "tree": git_sha}),
        "evidence": obj({"sha256": digest}),
        "awf_state": obj({"sha256": digest}),
    }
    record = obj({"system": enum(*native), "identity": {"oneOf": list(native.values()) + [provisional]},
                  "revision": {"oneOf": list(revisions.values())[:3] + [revisions["evidence"]]},
                  "digest_sha256": digest, "retrieved_at": text(format="date-time"),
                  "observer": atom, "provisional": {"type": "boolean"},
                  "execution_authority": const(False), "adopted_key": {"oneOf": list(native.values())}})
    record["required"].remove("adopted_key")
    record["allOf"] = []
    for system in native:
        record["allOf"].append(when("system", system, {
            "properties": {"revision": revisions[system], "adopted_key": native[system]},
            "allOf": [{"if": {"properties": {"provisional": const(True)}},
                       "then": {"properties": {"identity": provisional}},
                       "else": {"properties": {"identity": native[system]}, "not": {"required": ["adopted_key"]}}}]}))
    reference = {**ref("reference-record"), "allOf": [
        {"if": {"properties": {"provisional": const(True)}},
         "then": {"required": ["adopted_key"]}}]}
    decision = obj({"build": {**reference, "properties": {"system": enum("git", "evidence")}},
                    "environment": obj({"id": atom, "revision": atom}), "scenario": reference,
                    "evidence": arr({**reference, "properties": {"system": const("evidence")}}, 1, uniqueItems=True),
                    "decision": enum("ACCEPT", "REJECT"), "decider": atom,
                    "decided_at": text(format="date-time"), "execution_authority": const(False)})
    return {"reference-record": record, "acceptance-decision": decision}


def enum(*values):
    return {"enum": list(values)}


def const(value):
    return {"const": value}


def nullable(value):
    return {"oneOf": [value, {"type": "null"}]}


def ref(name):
    return {"$ref": f"urn:awf:1.2:{name}"}


def when(field, value, condition):
    return {"if": {"properties": {field: const(value)}, "required": [field]}, "then": condition}


SHA = text(pattern="^[0-9a-f]{40}$")
OBJECT_ID = text(pattern="^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
DIGEST = text(pattern="^[0-9a-f]{64}$")
UUID = text(format="uuid")
TIME = text(format="date-time")
BOOL = {"type": "boolean"}
STRINGS = arr(text(), uniqueItems=True)
BASE64_BYTES = obj({
    "encoding": const("base64"),
    "data": text(4, pattern="^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$"),
})
TRUE, FALSE = const(True), const(False)
ROLES = ["controller", "worker", "critic", "specialist", "collector", "owner", "verifier"]
STATES = ["BACKLOG", "READY", "DISPATCHED", "IN_PROGRESS", "PR_DRAFT", "READY_FOR_CRITIC",
          "CHANGES_REQUESTED", "AMENDING", "SPECIALIST_REVIEW", "FINAL_REVIEW",
          "READY_FOR_OWNER_AUTHORIZATION", "OWNER_AUTHORIZED", "MERGING", "MERGE_UNKNOWN",
          "MERGED", "MERGED_PENDING_JIRA", "DONE", "BLOCKED", "FAILED", "CANCELLED", "SUPERSEDED", "REOPENED",
          "REVIEW_CAP_REACHED", "MERGED_PENDING_OWNER_CLOSURE"]
RESUME_STATES = ["READY", "IN_PROGRESS", "READY_FOR_CRITIC", "CHANGES_REQUESTED", "SPECIALIST_REVIEW", "FINAL_REVIEW",
                 "MERGED_PENDING_JIRA", "REVIEW_CAP_REACHED", "MERGED_PENDING_OWNER_CLOSURE"]
BOUNDARY_CODES = ["PROTECTED_PATH", "SCOPE_ESCAPE", "CREDENTIAL_EXPOSURE", "UNSAFE_PATH", "UNREGISTERED_PRODUCER",
                  "CI_BINDING", "INDEPENDENCE"]
SKIP_REASONS = ["PLATFORM_PRIVILEGE", "EXTERNAL_DATA", "LICENCE_ABSENT", "TOOLCHAIN_ABSENT"]
LIFECYCLE_EVENTS = ["WORKER_STARTED", "PR_READY", "OWNER_CHANGES_REQUESTED", "HEAD_CHANGED", "JIRA_RECONCILED"]
CONTROLLER_EVENT_TYPES = ["STATE_TRANSITION", "INVALIDATION", "CONTROL", "MERGED", "MERGE_ATTEMPTED", "OWNER_AUTHORIZED",
                          "JIRA_DONE", "evidence_comment", "lifecycle_transition", "authorization_request",
                          "cap_disposition", "finding_disposition", "post_merge_finding", "owner_closure"]
EVIDENCE = arr(text(format="uri"), 1, uniqueItems=True)
BINDING = obj({"project_id": UUID, "repository_id": integer(1), "issue_id": text(),
               "requirements_hash": DIGEST, "contract_hash": DIGEST, "policy_hash": DIGEST,
               "candidate_id": DIGEST})
CRITIC_ARTIFACT_BINDING = obj({"critic_run_id": UUID, "result_sha256": DIGEST,
                               "head_sha": SHA, "round": integer(1)})
REVIEW_ROUND_RECEIPT = obj({
    "critic_artifact_binding": CRITIC_ARTIFACT_BINDING,
    "result_json": text(2), "completion_cycle_id": UUID,
    "completion_tuple_sha256": DIGEST, "completion_reviewer_set_sha256": DIGEST,
    "completion_snapshot_json": text(2), "completion_snapshot_sha256": DIGEST,
    "review_verdict_json": text(2), "review_verdict_sha256": DIGEST,
    "posting_observation_json": BASE64_BYTES, "posting_observation_sha256": DIGEST,
})
# Legacy receipts stay schema-readable only so the semantic evaluator can
# return NOT_READY for absent retained bytes.  Current exports always include it.
REVIEW_ROUND_RECEIPT["required"].remove("result_json")
OVERCAP_APPROVAL = obj({
    "channel": const("github_pr_comment"),
    "source": const("host_observation"),
    "comment_id": integer(1),
    "comment_url": text(format="uri"),
    "repository_id": integer(1),
    "pr_number": integer(1),
    "actor_id": integer(1),
    "created_at": TIME,
    "updated_at": TIME,
    "raw_body": text(),
    "observed_at": TIME,
    "producer_id": text(),
    "run_id": UUID,
    "provider_kind": const("github"),
    "round_started_at": TIME,
    "provider_response_bytes": BASE64_BYTES,
    "provider_response_sha256": DIGEST,
    "collector_receipt_sha256": DIGEST,
})
JIRA_PROVIDER = obj({"cloud_id": text(), "site": text(format="uri"), "project_id": text(),
                     "project_key": text(pattern="^[A-Z][A-Z0-9]*$"),
                     "controller_actor_id": text()})


def bound(properties, **extra):
    return obj({"schema_version": const(3), "record_id": UUID, "created_at": TIME,
                "producer_id": text(), "run_id": UUID, "binding": BINDING, **properties}, **extra)


BASIS = {"oneOf": [obj({"criterion_id": text()}), obj({"boundary_code": enum(*BOUNDARY_CODES)})]}
FINDING = obj({"id": text(), "severity": enum("BLOCKER", "MAJOR", "MINOR", "NIT"),
               "summary": text(), "evidence": EVIDENCE,
               "status": enum("OPEN", "RESOLVED", "DISPUTED"),
               "resolution_evidence": arr(text(format="uri"), uniqueItems=True),
               "basis": nullable(BASIS), "supersedes_finding_id": nullable(text()), "path": nullable(text())},
              allOf=[{"if": {"properties": {"severity": enum("BLOCKER", "MAJOR")}},
                      "then": {"properties": {"basis": BASIS}}}])
CLOSURE = obj({"result": enum("MET", "NOT_MET", "UNKNOWN"), "evidence": EVIDENCE})
NO_BLOCKERS = {"not": {"contains": {"type": "object", "required": ["severity", "status"],
                                     "properties": {"severity": enum("BLOCKER", "MAJOR"),
                                                    "status": enum("OPEN", "DISPUTED")}}}}
AC_RESULT = obj({"id": text(), "verdict": enum("PASS", "FAIL", "UNKNOWN"), "evidence": EVIDENCE})
GATE_NAMES = ["review_completion", "verdict_posting", "acceptance_criteria", "scope", "critic_current_tuple", "specialist_reviews",
              "required_ci", "ci_candidate_binding", "blocking_threads_zero", "dependencies",
              "merge_compatibility", "ticket_snapshot_current", "review_coverage", "provenance", "local_ci_parity",
              "publication_safety"]



def usage_schemas():
    """AWF-316 v1 metadata and complete attributed-report serialization shapes."""
    from agentic.reporting.usage_contracts import DIFFICULTIES
    scope = obj({k: text(maxLength=256) for k in
        ('project_id', 'repository_id', 'tenant_id', 'issue_id', 'ticket_id', 'creation_id')})
    person = obj({'status': enum('KNOWN', 'UNKNOWN', 'UNASSIGNED'),
                  'person_id': nullable(text(maxLength=256)), 'display_name': nullable(text(maxLength=256))})
    member = obj({'assignee': person, 'epic_id': nullable(text()),
        'sprint_status': enum('KNOWN', 'UNKNOWN', 'NONE'), 'sprint_id': nullable(text()),
        'sprint_plan_digest': nullable(DIGEST)})
    header = dict(kind=text(), version=const(1), record_id=text(), scope=scope, made_at=TIME,
        revision=integer(1), first_id=text(), previous_digest=nullable(DIGEST))
    estimate = obj({**header, 'kind': const('ticket_estimate'), 'time_value': nullable(integer()),
        'time_unit': enum('seconds', 'minutes', 'hours'), 'difficulty': nullable(enum(*DIFFICULTIES)),
        'setter': text(), 'rationale': text(maxLength=2048), 'comparison_key': text(), 'evidence_id': text()})
    fraction = obj({'numerator': {'type': 'integer'}, 'denominator': integer(1)})
    forecast = obj({**header, 'kind': const('token_forecast'), 'estimate_id': text(), 'estimate_digest': DIGEST,
        'effort_seconds': nullable(integer()), 'membership': member, 'method': enum('ROUGH', 'MEASURED', 'UNAVAILABLE'),
        'method_version': const('hourly-difficulty-1'), 'basis': text(maxLength=2048), 'tokens': nullable(integer()),
        'rate_tokens_per_hour': nullable(fraction), 'sample_ids': arr(text(), uniqueItems=True),
        'sample_digests': arr(DIGEST), 'sample_count': integer(), 'calibration_cutoff': TIME,
        'settings_digest': DIGEST, 'measured_threshold': integer(1)})
    attribution = obj({'kind': const('run_attribution'), 'version': const(1), 'record_id': text(), 'scope': scope,
        'run_id': text(), 'started_at': TIME, 'observed_at': nullable(TIME), 'evidence_id': nullable(text()),
        'membership': member})
    observation = obj({'kind': const('ticket_attribution_observation'), 'version': const(1), 'scope': scope,
        'run_id': text(), 'started_at': TIME, 'observed_at': nullable(TIME), 'evidence_id': nullable(text()),
        'observation_id': nullable(text()), 'response_digest': nullable(DIGEST), 'assignee': person,
        'reason': nullable(text())})
    count = integer()
    number = nullable({'type': 'integer'})
    mean = nullable(fraction)
    usage = obj({**{k: count for k in ('run_denominator', 'known_run_count', 'unknown_run_count',
        'ticket_denominator', 'known_ticket_count', 'unknown_ticket_count')}, 'unknown_run_ids': arr(text()),
        'actual_tokens': number, 'known_subtotal': number, 'mean_tokens_per_run': mean, 'mean_tokens_per_ticket': mean,
        'open_reservations': obj({'run_count': count, 'known_run_count': count, 'unknown_run_count': count,
                                 'known_subtotal': number, 'tokens': number}), 'reason': nullable(text())})
    comparison = obj({**{k: count for k in ('ticket_denominator', 'matched_count', 'excluded_count')},
        'exclusions': arr(obj({'ticket_id': text(), 'reason': text()})),
        **{k: number for k in ('forecast_tokens', 'actual_tokens', 'error_tokens')},
        **{k: mean for k in ('mean_forecast_tokens', 'mean_actual_tokens', 'mean_error_tokens',
                            'mean_absolute_error_tokens', 'relative_error')}, 'basis': text()})
    total = obj({'tokens': number, 'known_subtotal': number, 'ticket_denominator': count,
                 'known_ticket_count': count, 'unknown_ticket_count': count})
    baseline = obj({'basis': text(), 'ticket_ids': arr(text()), 'first': total, 'current': total,
                    'completed_comparison': comparison})
    average_properties = {**{k: count for k in ('entity_denominator', 'known_entity_count', 'unknown_entity_count')},
        'mean_tokens': mean, 'known_entity_mean_tokens': mean,
        **{k: text() for k in ('population', 'denominator_basis', 'known_entity_mean_basis')},
        'all_entity_denominator': nullable(count), 'unknown_membership_bucket_count': count,
        'unknown_membership_entity_count': nullable(count), 'nonentity_bucket_count': count, 'reason': nullable(text())}
    average = obj(average_properties)
    average['required'] = ['entity_denominator', 'known_entity_count', 'unknown_entity_count', 'mean_tokens', 'known_entity_mean_tokens']
    revision = obj({k: copy.deepcopy(forecast['properties'][k]) for k in ('record_id', 'revision', 'made_at',
        'estimate_id', 'method', 'method_version', 'basis', 'tokens', 'sample_ids', 'sample_count', 'calibration_cutoff', 'measured_threshold')})
    estimate_revision = obj({k: copy.deepcopy(estimate['properties'][k]) for k in
        ('record_id', 'revision', 'made_at', 'time_value', 'time_unit', 'difficulty', 'setter', 'rationale')})
    estimate_revision['required'] = ['revision', 'made_at', 'time_value', 'time_unit', 'difficulty']
    ticket = obj({'id': text(), 'epic_id': nullable(text()), 'completed': nullable(BOOL), 'usage': usage,
        'forecast': obj({'tokens': number, 'actual_tokens': number, 'kind': text(), 'error_tokens': number,
                         'relative_error': mean, 'reason': nullable(text())}),
        'forecast_history': obj({'first_tokens': number, 'current_tokens': number, 'revisions': arr(revision)}),
        'estimate_history': arr(estimate_revision), 'baseline_forecast': baseline})
    aggregate = obj({'id': nullable(text()), 'ticket_ids': arr(text()), 'usage': usage,
        'cohorts': obj({k: usage for k in ('completed', 'in_progress', 'unknown')}),
        'forecast_comparison': comparison, 'baseline_forecast': baseline, 'attribution_basis': text(),
        'attribution_label': text(), 'status': text()})
    aggregate['required'] = ['id', 'ticket_ids', 'usage', 'cohorts', 'forecast_comparison', 'baseline_forecast']
    attributed = obj({'id': nullable(text()), 'status': enum('KNOWN', 'UNKNOWN', 'UNASSIGNED', 'NONE'),
        'display_name': text(), 'ticket_ids': arr(text()), 'attribution_basis': text(), 'usage': usage,
        'baseline_forecast': baseline, 'baseline_comparison': comparison, 'attribution_label': text()})
    attributed['required'].remove('attribution_label')
    report_scope = obj({'project_id': text(), 'ticket_ids': arr(text()), 'attribution_basis': text(),
                        'repository_id': text(), 'tenant_id': text()})
    report_scope['required'] = ['project_id', 'ticket_ids', 'attribution_basis']
    report = obj({'format': const('awf-attributed-usage-report-1'), 'status': const('USAGE_REPORT'),
        'scope': report_scope, 'coverage': obj({'basis': text(), 'start': nullable(TIME), 'gaps': arr(text())}),
        'source': text(), 'excluded_run_count': count, 'duplicate_run_count': count,
        'entity_averages': obj({k: average for k in ('tickets', 'epics', 'sprints', 'persons', 'projects')}),
        'tickets': arr(ticket), 'epics': arr(aggregate), 'projects': arr(aggregate),
        'persons': arr(attributed), 'sprints': arr(attributed), 'visibility': text(),
        'forecast_attribution_basis': text(), 'unattributed_run_count': count,
        'trust_basis': text(), 'as_of': nullable(TIME), 'forecast_methods': arr(enum('ROUGH', 'MEASURED', 'UNAVAILABLE'))})
    for key in ('trust_basis', 'as_of', 'forecast_methods'):
        report['required'].remove(key)
    return {'ticket-estimate': estimate, 'token-forecast': forecast,
            'ticket-attribution-observation': observation, 'run-attribution': attribution, 'usage-report': report}


def specification_schemas():
    """Offline document grammar and non-authorizing mechanical report."""
    anchor = text(pattern=r'^[A-Za-z][A-Za-z0-9_-]*$')
    def identity(prefix):
        return text(pattern=rf'^{prefix}-[0-9]{{3,}}$')
    def located(properties):
        return obj({'anchor': anchor, **properties})
    document = obj({
        'format': const('awf-spec-1'), 'id': text(), 'version': text(),
        'members': arr(text(), 1, maxItems=128),
        'profile': obj({f'P-{i}': obj({'enabled': BOOL, 'reason': text()}) for i in range(1, 6)}),
        'requirements': arr(located({'id': identity('REQ'), 'statement': text(),
            'component': identity('COMP'), 'environment': text(), 'technology': text()}), 1),
        'components': arr(located({'id': identity('COMP'), 'description': text()}), 1),
        'tests': arr(located({'id': identity('TEST'), 'environment': text(), 'expectation': text()}), 1),
        'work_items': arr(located({'id': identity('WI'), 'tier': integer(1, maximum=3),
            'round_cap': integer(1, maximum=3), 'scope': arr(text(), 1),
            'dependencies': arr(identity('WI')),
            'estimate': {'oneOf': [{'type': 'number', 'minimum': 0, 'maximum': 1000000}, const('unknown')]},
            'uncertainty': nullable(obj({'owner': text(), 'default': text(), 'consequence': text()}))}), 1),
        # References are deliberately strings: semantic closure emits SC-TRACE.
        'traceability': arr(obj({key: text() for key in ('requirement', 'component', 'test', 'work_item')})),
        'glossary': arr(located({'term': text(), 'aliases': arr(text()), 'definition': text()})),
        'schemas': arr(obj({'block': anchor, 'id': text(pattern=r'^urn:spec:[A-Za-z0-9:_-]+$')})),
        'examples': arr(obj({'block': anchor, 'schema': anchor})),
        'digests': arr(obj({'subject': text(), 'convention': enum('raw', 'block-lf'), 'sha256': DIGEST})),
        'external_versions': arr(obj({'locator': text(format='uri'), 'version': text(),
            'evidence': nullable(obj({'path': text(), 'sha256': DIGEST, 'version': text()}))})),
        'evidence': arr(located({'id': text(), 'kind': enum('OBSERVED', 'SUPPLIED', 'ASSUMPTION', 'UNKNOWN'),
                                'description': text()})),
        'decisions': arr(located({'id': text(), 'owner': text(), 'value': text(),
                                 'default': text(), 'consequence': text()})),
    })
    check_ids = ('SC-INPUT', 'SC-FORMAT', 'SC-IDS', 'SC-TRACE', 'SC-WORK',
                 'SC-GLOSSARY', 'SC-SCHEMAS', 'SC-DIGESTS', 'SC-LINKS', 'SC-EXTERNAL')
    count = integer()
    mechanical = obj({
        'format': const('awf-spec-mechanical-1'), 'status': enum('PASS', 'FAIL', 'UNVERIFIED'),
        'execution_authority': FALSE,
        'checker': obj({'id': const('awf-spec-check-1'), 'sha256': DIGEST,
                        'document_schema_sha256': DIGEST, 'report_schema_sha256': DIGEST}),
        'policy_identity': const('CORE_CHECK_ONLY'),
        'inputs': arr(obj({'path': text(), 'sha256': DIGEST, 'bytes': count})),
        'checks': arr(obj({'id': enum(*check_ids), 'status': enum('PASS', 'FAIL', 'UNVERIFIED'),
            'criterion': enum('C-04', 'C-11'), 'locations': arr(text()), 'message': text()}), 1),
        'finding_seeds': arr(obj({'id': text(), 'check_id': enum(*check_ids),
            'criterion': enum('C-04', 'C-11'), 'severity': const('MAJOR'), 'locations': arr(text()),
            'evidence': text(), 'closure': text()})),
        'counts': nullable(obj({'words': count, 'longest_paragraph': count,
            'requirements': count, 'tests': count, 'work_items': count,
            'deferrals': obj({word: count for word in ('approved', 'qualified', 'applicable', 'TBD')})})),
        'external_versions': arr(obj({'locator': text(), 'version': text(),
            'status': const('UNVERIFIED'), 'supplied_evidence_sha256': nullable(DIGEST)})),
    })
    criterion = enum(*[f'C-{i:02}' for i in range(1, 13)], *'ABCDE')
    profile = document['properties']['profile']
    evidence = arr(text(pattern=r'\S'), 1, uniqueItems=True)
    identity_record = obj({'kind': enum('MODEL', 'HUMAN'), 'family': text(),
        **{key: text() for key in ('model', 'session', 'run', 'effort', 'tool_version')}})
    resolution = obj({'kind': enum('SPECIFICATION_CHANGE', 'OWNER_DECISION'),
        'actor': text(pattern=r'\S'), 'reason': text(pattern=r'\S'), 'evidence': evidence,
        'document_sha256': DIGEST,
        'previous_specification_text': text(maxLength=1048576),
        'owner_decision': obj({'path': text(pattern=r'\S'), 'sha256': DIGEST})},
        required=['kind', 'actor', 'reason', 'evidence', 'document_sha256'])
    review = obj({
        'format': const('awf-spec-review-1'), 'synthetic': BOOL,
        'document': obj({'id': text(), 'version': text(), 'sha256': DIGEST}),
        'rubric_sha256': DIGEST, 'policy_sha256': DIGEST,
        'declared_profile': profile, 'effective_profile': profile,
        'overrides': arr(obj({'question': enum(*[f'P-{i}' for i in range(1, 6)]),
            'reason': text(pattern=r'\S'), 'evidence': evidence})),
        'mechanical': mechanical, 'mechanical_sha256': DIGEST,
        'author': identity_record, 'round': integer(1, maximum=3),
        'rounds': arr(obj({'round': integer(1, maximum=3), 'reviewer': identity_record,
                           'evidence': evidence}), 1, maxItems=3),
        'coverage': arr(obj({'criterion': criterion, 'status': enum('REVIEWED', 'N/A'),
                              'reason': text(pattern=r'\S')}), 17, maxItems=17),
        'findings': arr(obj({'id': identity('SF'), 'criterion': criterion,
            'severity': enum('BLOCKER', 'MAJOR', 'MINOR'),
            'status': enum('OPEN', 'DISPUTED', 'FIXED', 'OWNER_ACCEPTED'),
            'location': text(pattern=r'\S'), 'evidence': evidence,
            'raised': obj({'document_sha256': DIGEST, 'location_sha256': nullable(DIGEST)}),
            'severity_reason': text(pattern=r'\S'),
            'consequence': text(pattern=r'\S'), 'closure_condition': text(pattern=r'\S'),
            'resolution': nullable(resolution), 'seed_id': nullable(text()),
            'boundary_code': nullable(enum(*BOUNDARY_CODES))}, required=[
                'id', 'criterion', 'severity', 'status', 'location', 'evidence', 'raised',
                'consequence', 'closure_condition', 'resolution', 'seed_id', 'boundary_code'])),
        'gate': enum('PASS', 'FAIL'), 'previous_record_sha256': nullable(DIGEST),
        'scorecard': arr(obj({'criterion': criterion, 'mark': integer(0, maximum=10),
            'previous_mark': nullable(integer(0, maximum=10)),
            'previous_reason': enum('FIRST_REVIEW', 'PREVIOUS_REVIEW', 'PROFILE_CHANGED'),
            'findings': arr(identity('SF'), uniqueItems=True), 'rationale': text(pattern=r'\S')}), 12, maxItems=17),
    })
    return {'specification-document': document, 'specification-mechanical': mechanical,
            'specification-review': review}


def jira_plan_schemas():
    """Offline proposal and recorded review; neither grants write authority."""
    key = text(pattern=r'^[A-Z][A-Z0-9_]*-[1-9][0-9]*$')
    points = {'type': 'integer', **enum(1, 2, 3, 5, 8, 13, 21)}
    strings = arr(text(pattern=r'\S'), 1, uniqueItems=True)
    defaults = obj({
        'team': text(pattern=r'\S'),
        'sprint_length_working_days': integer(1, maximum=260),
        'capacity_working_days': {'type': 'number', 'exclusiveMinimum': 0,
                                  'maximum': 100000},
        'lane_capacity': integer(1, maximum=1000),
        'start_date': text(format='date'), 'sprint_goal': text(pattern=r'\S'),
        'labels': strings,
        'field_mapping': obj({name: text(pattern=r'\S')
                              for name in ('team', 'start_date', 'story_points')})})
    epic = obj({'id': key, 'project': text(), 'summary': text(pattern=r'\S'),
        'component': text(pattern=r'^COMP-[0-9]{3,}$'),
        'relative_size': points, 'labels': strings,
        'existing_epic_key': key}, required=['id', 'project', 'summary', 'component',
                                            'relative_size', 'labels'])
    ticket = obj({'id': key, 'project': text(), 'epic': key,
        'summary': text(pattern=r'\S'),
        'acceptance_criteria': arr(obj({'text': text(pattern=r'\S'),
            'requirements': arr(text(pattern=r'^REQ-[0-9]{3,}$'), 1,
                                uniqueItems=True)}), 1),
        'named_test': text(pattern=r'^TEST-[0-9]{3,}$'),
        'estimate': obj({'working_days': {'type': 'number', 'exclusiveMinimum': 0,
            'maximum': 260}, 'assumptions': strings}),
        'story_points': points, 'milestone': key,
        'existing_issue_key': key,
        'priority': enum('Highest', 'High', 'Medium', 'Low', 'Lowest'),
        'risk_tier': integer(1, maximum=3), 'closure_standard': const('FULL'),
        'dependencies': arr(key, uniqueItems=True), 'files': arr(text(), uniqueItems=True),
        'components': arr(text(pattern=r'^COMP-[0-9]{3,}$'), uniqueItems=True),
        'labels': strings})
    ticket['required'].remove('existing_issue_key')
    ticket['anyOf'] = [{'properties': {field: {'minItems': 1}}}
                       for field in ('files', 'components')]
    milestone = obj({'id': key, 'sprint_index': integer(1, maximum=260),
        'component': text(pattern=r'^COMP-[0-9]{3,}$'),
        'what_to_show': text(pattern=r'\S'), 'pass_checks': strings,
        'required_ticket_ids': arr(key, 1, uniqueItems=True),
        'demo_story_points': points,
        'demo_priority': enum('Highest', 'High', 'Medium', 'Low', 'Lowest'),
        'existing_release_id': text(pattern=r'^[1-9][0-9]*$'),
        'existing_demo_issue_key': key})
    for field in ('existing_release_id', 'existing_demo_issue_key'):
        milestone['required'].remove(field)
    proposal = obj({'format': const('awf-jira-plan-proposal-1'),
        'source_specification_sha256': DIGEST, 'planning_defaults': defaults,
        'epics': arr(epic, 1, maxItems=128), 'tickets': arr(ticket, 1, maxItems=512),
        'milestones': arr(milestone, 1, maxItems=260),
        'existing_sprint_id': integer(1)})
    proposal['required'].remove('existing_sprint_id')
    resolution = nullable(obj({
        **{name: text(pattern=r'\S') for name in ('actor', 'reason', 'evidence')},
        'kind': enum('PLAN_CHANGE', 'OWNER_DECISION'), 'plan_sha256': DIGEST,
        'owner_decision': nullable(obj({'path': text(pattern=r'\S'), 'sha256': DIGEST}))}))
    review = obj({'format': const('awf-jira-plan-review-1'),
        'plan_sha256': DIGEST, 'mechanical_sha256': DIGEST,
        'round': integer(1, maximum=3), 'previous_record_sha256': nullable(DIGEST),
        'inputs': obj({name: text(pattern=r'\S') for name in
                       ('proposal', 'spec', 'config', 'plan', 'existing', 'mechanical')}),
        'reviewer': obj({'identity': text(pattern=r'\S'), 'family': text(pattern=r'\S')}),
        'marks': arr(obj({'criterion_id': enum(*(f'J-{i:02}' for i in range(1, 13))),
            'mark': integer(0, maximum=10), 'reason': text(pattern=r'\S')}), 12, maxItems=12),
        'findings': arr(obj({'id': text(pattern=r'^JF-[0-9]{3,}$'),
            'criterion_id': enum('BOUNDARY', *(f'J-{i:02}' for i in range(1, 13))),
            'seed_id': nullable(enum('BOUNDARY', 'J-01', 'J-05', 'J-06', 'J-09', 'J-12')),
            'severity': enum('BLOCKER', 'MAJOR', 'MINOR', 'NOTE'),
            'status': enum('OPEN', 'FIXED', 'OWNER_ACCEPTED'),
            'evidence': text(pattern=r'\S'), 'description': text(pattern=r'\S'),
            'resolution': resolution}), maxItems=512)})
    # Authentication actors remain required; a person hash is never an actor.
    resolution['oneOf'][0]['properties']['actor']['not'] = {'anyOf': [
        {'pattern': '^[0-9a-fA-F]{64}$'}, {'pattern': '^[sS][hH][aA]256:'}]}
    hashed = obj({'sha256': DIGEST})
    fields = {'type': 'object', 'propertyNames': {'not': {'enum': [
        'actor', 'actor_sha256', 'accountId', 'account_id', 'email', 'emailAddress',
        'displayName', 'updatedBy', 'creator', 'reporter', 'assignee', 'author', 'user', 'users']}},
        'additionalProperties': hashed}
    read_back = obj({name: hashed for name in ('id', 'key', 'projectId', 'name',
        'startDate', 'releaseDate', 'released', 'archived', 'originBoardId', 'state', 'endDate')}, required=[])
    read_back['properties']['fields'] = fields
    stop = obj({'status': const('STOPPED'),
        'stop_kind': enum('VALIDATION_REFUSED', 'OBSERVED_MISMATCH', 'UNKNOWN_OUTCOME'),
        'actor': const('unknown'), 'observed_at': text(format='date-time'),
        'jira_updated_at': nullable(text()), 'read_back': nullable(read_back),
        'reason': enum('validation refused before POST; reconcile without another POST',
            'suspected external automation conflict; observed read-back mismatch; never reissue',
            'suspected external automation conflict; outcome unknown; never reissue'),
        'reason_sha256': DIGEST})
    return {'jira-plan-proposal': proposal, 'jira-plan-review': review,
            'jira-plan-stop-evidence': stop}


def status_report_schemas():
    """Report-only contracts; producer records retain their own verifiers."""
    unknown = obj({'status': const('UNKNOWN'), 'reason': text()})

    def metric(properties, **options):
        return {'oneOf': [unknown, obj({'status': const('KNOWN'), **properties}, **options)]}

    decision = obj({'mode': enum('fixed_count', 'max_cap'), 'value': integer(1),
                    'actor': text(), 'decided_at': TIME, 'source': text()})
    rejected = obj({**decision['properties'], 'reason': text()})
    constraint = obj({'name': text(), 'value': integer(), 'actor': nullable(text()),
                      'observed_at': nullable(TIME), 'source': text(), 'reason': text()})
    schedule = {'oneOf': [obj({'kind': const('UNKNOWN'), 'reason': text()}),
        obj({'kind': const('INTERVAL'), 'minutes': integer(1)}),
        obj({'kind': const('UTC_DAILY_SLOTS'), 'timezone': const('UTC'),
             'slots': arr(text(pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$'), 1, uniqueItems=True)})]}
    window = nullable(obj({'opens_at_minute': integer(), 'closes_at_minute': integer()}))
    task = obj({'key': text(), 'predecessors': STRINGS, 'scheduled_start_minute': integer(),
                'rounds': integer(1), 'round_minutes': integer(1),
                'owner_touchpoint_minutes': integer(), 'owner_review_window': window})
    scenario = obj({'source': text(), 'tasks': arr(task)})
    eta_inputs = obj({'scenario_format': const('AWF55_INTEGER_SCENARIOS_V1'),
        'effective_lanes': integer(1), 'start_gap_minutes': integer(),
        'scenarios': obj({'p50': scenario, 'p80': scenario}),
        'forecast_anchor_at': nullable(TIME)},
        required=['scenario_format','effective_lanes','start_gap_minutes','scenarios'])
    selector = obj({'allow_entire_project': BOOL, 'selector_mode': text(),
        'included_epics': STRINGS, 'labels_any': STRINGS, 'components_any': STRINGS,
        'additional_jql': text(0), 'ownership_required': BOOL})
    release = obj({'project_id': text(), 'workflow_version': text(), 'jira_enabled': BOOL,
                   'scope_selector': nullable(selector)})
    route_binding = nullable(obj({'project_id': text(), 'ticket_id': text(), 'head': text(),
                                  'policy_sha256': DIGEST, 'operating_hash': nullable(DIGEST)}))
    scope = obj({'kind': enum('role','tier','stream','epic_stream','agent','ticket'),
                 'id': nullable(text()), 'stream': nullable(text())})
    roles = enum('controller','worker','critic','specialist','simple_worker','design','spec_review')
    declaration = obj({'role': roles, 'scope': scope, 'model': text(),
        'reasoning_effort': text(), 'source': text(), 'pinned': nullable(BOOL), 'enabled': nullable(BOOL)})
    proposal = metric({'model': text(), 'reasoning_effort': text(), 'dispatch_performed': FALSE})
    observation = metric({**{key: text() for key in ('run_id','requested_model','requested_effort',
        'observed_model','observed_effort','codex_cli_version','outcome')},
        'tokens': {'oneOf': [integer(), const('unknown')]}, 'authentication': const('CALLER_ASSERTED')})

    def route_records(value):
        return arr(obj({'role': roles, 'source': text(), 'binding': route_binding, 'value': value}))

    report = obj({'inputs_sha256': DIGEST,
        'outstanding': metric({'count': integer(), 'tickets': STRINGS, 'source': text()}),
        'priority': metric({'groups': arr(obj({'tier': integer(1, maximum=3), 'cap': integer(1),
                                             'count': integer(), 'tickets': STRINGS, 'sources': STRINGS}))}),
        'lanes': metric({'recommendation': integer(), 'effective': integer(),
            'owner_override': nullable(decision), 'binding_constraint': text(), 'source': text(),
            'binding_constraints': STRINGS, 'constraint_details': arr(constraint, 1)},
            required=['status','recommendation','effective','owner_override','binding_constraint','source']),
        'lane_observations': obj({'rejected_override': nullable(rejected)}),
        'merge_train': metric({'enabled': BOOL, 'cadence_minutes': nullable(integer(1)),
            'source': text(), 'source_owner_review': const('normal_tier_final_gate'), 'schedule': schedule},
            required=['status','enabled','cadence_minutes','source','source_owner_review']),
        'eta': metric({'p50_minutes': integer(), 'p80_minutes': integer(), 'basis': eta_inputs,
            'confidence': obj({'quantiles': {'type':'array', 'items':{'type':'number'},
                                            'minItems':2, 'maxItems':2}, 'source': const('supplied_integer_scenarios')}),
            'forecast': metric({'anchor_at': TIME, 'p50_completion_at': TIME, 'p80_completion_at': TIME})}),
        'release_binding': metric({'inputs': release, 'sha256': DIGEST}),
        'routing': metric({'binding': route_binding, 'declarations': arr(declaration),
                           'proposals': route_records(proposal), 'observations': route_records(observation)})},
        required=['inputs_sha256','outstanding','priority','lanes','merge_train','eta','release_binding','routing'])
    report['properties'].update(status=const('UNKNOWN'), reason=text())
    report['dependentRequired'] = {'status': ['reason'], 'reason': ['status']}
    report['allOf'] = [when('status', 'UNKNOWN', {
        'properties': {name: unknown for name in
            ('outstanding', 'priority', 'lanes', 'merge_train', 'eta', 'routing')},
        'not': {'required': ['lane_observations']}})]
    # Producer-owned record shapes evolve independently of this projection.
    # Runtime admission uses AWF-48/50/115 semantic verifiers, never this object
    # placeholder as authority. The request and projected metrics are closed.
    producer_record = {'type': 'object', '$comment': 'Requires the producer semantic verifier before projection.'}
    github = obj({'actor_id': integer(1), 'actor_login': text(), 'auth_profile': nullable(text()),
        'repository_id': integer(1), 'repository': text(), 'readable': BOOL,
        'protocol': enum('https','ssh'), 'observed_at': TIME})
    jira = obj({'connection_id': text(), 'cloud_id': text(), 'site': text(format='uri'),
        'account_id': text(), 'account_login': text(), 'observed_at': TIME,
        'projects': arr(obj({'project_id': text(), 'project_key': text(), 'browse': BOOL}))})
    request = obj({'record_id': UUID, 'created_at': TIME,
        'binding': obj({'project_id': text(), 'repository_id': integer(1), 'repository': text(),
            'cloud_id': text(), 'provider_project_id': text(), 'project_key': text(), 'release_sha256': DIGEST}),
        'github_identity': nullable(github), 'jira_connections': nullable(arr(jira)),
        'inventory': nullable(obj({'status': const('KNOWN'), 'source': text(),
            'tickets': arr(producer_record)})),
        'assignments': nullable(arr(producer_record)), 'plan': nullable(producer_record),
        'override_state': nullable(producer_record), 'planning_graph': nullable(producer_record),
        'merge_train': nullable(report['properties']['merge_train'])},
        required=['record_id','created_at','binding','github_identity','jira_connections'])
    return {'status-report': report, 'status-report-input': request}


def catalog(*, include_ticket_plan=True):
    """Return the complete generated contract catalog by default.

    Ticket plans are deterministic planner output, not operator-authored draft
    forms.  Draft-form callers must explicitly pass
    ``include_ticket_plan=False`` while parity checks use the complete catalog.
    """
    schemas = {}
    ticket_key = text(pattern="^[A-Z][A-Z0-9_]*-[1-9][0-9]*$")
    control_character_range = f"{chr(0)}-{chr(31)}{chr(127)}"
    exact_repo_path = text(pattern=(
        r"^(?!/)(?![A-Za-z]:)(?!\.{1,2}(?:/|$))"
        r"(?!.*(?:/\.{1,2})(?:/|$))(?!.*//)(?!.*[\x5c*?\[\]{}])"
        f"(?!.*[{control_character_range}])"
        r"(?!.*\/$).+$"
    ))
    idle_lane_reason = nullable(enum(
        "NO_READY_TICKET", "PREDECESSOR_UNMERGED", "FILE_CLASH",
        "OWNERSHIP_CONFLICT", "GENERATOR_ORDER_BUSY", "START_GAP_PENDING",
        "HOLD", "CAP_REACHED", "PLAN_UNREADABLE", "MERGE_FREEZE",
        "RESYNC_PENDING",
    ))
    blocker = enum(
        "NO_READY_TICKET", "PREDECESSOR_UNMERGED", "FILE_CLASH",
        "OWNERSHIP_CONFLICT", "GENERATOR_ORDER_BUSY", "START_GAP_PENDING",
        "HOLD", "CAP_REACHED", "PLAN_UNREADABLE", "MERGE_FREEZE",
        "RESYNC_PENDING",
    )
    owner_review_window = nullable(obj({
        "opens_at_minute": integer(),
        "closes_at_minute": integer(),
    }))
    ticket_plan_item = obj({
        "key": ticket_key,
        "dependencies": arr(ticket_key, uniqueItems=True),
        "write_paths": arr(exact_repo_path, 1, uniqueItems=True),
        "duration_minutes": integer(1),
        "risk_tier": integer(1, maximum=3),
        "round_cap": integer(1),
        "owner_review_window": owner_review_window,
        "earliest_start_minute": integer(),
        "critical_path": BOOL,
        "critical_path_position": nullable(integer(1)),
        "serial_path_id": text(),
        "serial_predecessor": nullable(ticket_key),
        "lane_class": enum("critical", "feeder", "controller"),
        "independent": BOOL,
        "generator_order_slot": nullable(integer(1)),
        "owner_lane": text(),
        "blockers": arr(blocker, uniqueItems=True),
        "idle_lane_reason": idle_lane_reason,
        "prestage_allowed": BOOL,
        "phase": text(),
        "status": text(),
        "in_lane": BOOL,
    }, allOf=[
        {
            "if": {"properties": {"critical_path": const(True)}},
            "then": {"properties": {"critical_path_position": integer(1)}},
            "else": {"properties": {"critical_path_position": {"type": "null"}}},
        },
        {
            "if": {"properties": {"risk_tier": const(1)}},
            "then": {"properties": {"round_cap": integer(1, maximum=1)}},
        },
        {
            "if": {"properties": {"risk_tier": const(2)}},
            "then": {"properties": {"round_cap": integer(1, maximum=2)}},
        },
        {
            "if": {"properties": {"risk_tier": const(3)}},
            "then": {"properties": {"round_cap": integer(1, maximum=3)}},
        },
        {
            "if": {"properties": {"blockers": {
                "type": "array",
                "minItems": 1,
                "items": enum("MERGE_FREEZE", "RESYNC_PENDING"),
            }}},
            "then": {"properties": {
                "prestage_allowed": const(True),
                "in_lane": const(True),
                "status": const("prestaged-hold"),
            }},
            "else": {"properties": {"prestage_allowed": const(False)}},
        },
    ])
    if include_ticket_plan:
        schemas["ticket-plan"] = obj({
            "format": const("awf-ticket-plan-1"),
            "schema_version": const(3),
            "lane_cap": capacity(1),
            "start_gap_minutes": integer(),
            "tier3_round_cap": integer(1, maximum=3),
            "generator_order": arr(ticket_key, uniqueItems=True),
            "critical_path": arr(ticket_key, 1, uniqueItems=True),
            "duration_minutes": integer(1),
            "tickets": arr(ticket_plan_item, 1),
            "edges": arr(obj({
                "from": ticket_key,
                "to": ticket_key,
                "kind": enum("dependency", "file_overlap", "generator_order"),
                "paths": arr(exact_repo_path, uniqueItems=True),
            })),
            "observed_minute": integer(),
            "lane_status": arr(obj({
                "owner_lane": text(),
                "idle_since_minute": integer(),
                "idle_minutes": integer(),
                "status_verdict": enum("OK", "FAIL"),
                "ready_tickets": arr(ticket_key, uniqueItems=True),
                "idle_lane_reasons": arr(blocker, uniqueItems=True),
            })),
            "mermaid": text(),
        })
    operating_model = obj({
        "model": text(maxLength=256),
        "reasoning_effort": enum("low", "medium", "high", "xhigh", "max", "ultra"),
        "pinned": BOOL,
    }, required=["model", "reasoning_effort"])
    operating_stream = obj({
        "worker": operating_model,
        "reviewer": operating_model,
    }, required=["worker"])
    operating_epic_stream = {
        "type": "object", "minProperties": 1,
        "properties": {
        "worker": {"$ref": "#/properties/controller"},
        "reviewer": {"$ref": "#/properties/controller"},
        },
        "additionalProperties": False,
    }
    operating_epic_override = {
        "type": "object", "minProperties": 1,
        "properties": {
        "streams": {
            "type": "object", "minProperties": 1,
            "patternProperties": {"^[A-L]$": operating_epic_stream},
            "additionalProperties": False,
        },
        "controller": {"$ref": "#/properties/controller"},
        "specialist": {"$ref": "#/properties/specialist"},
        "critic": {"$ref": "#/properties/critic"},
        },
        "additionalProperties": False,
    }
    operating_streams = obj({
        "count": integer(1, maximum=MAX_LANES),
        **{label: operating_stream for label in STREAM_LABELS},
    }, required=["count"])
    reviewer_requirements = []
    for count, label in enumerate(STREAM_LABELS, 1):
        reviewer_requirements.append({
            "if": {"properties": {"streams": {"properties": {
                "count": {"minimum": count},
            }}}, "required": ["streams"]},
            "then": {"properties": {"streams": {"properties": {
                label: {"required": ["reviewer"]},
            }}}},
        })
    calendar_clock = text(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    calendar_days = arr(integer(1, maximum=7), minimum=1, maxItems=7, uniqueItems=True)
    operating_calendar = obj({
        "timezone": text(), "work_mode": const("continuous"),
        "review_batching": obj({
            "enabled": BOOL, "weekdays": calendar_days,
            "presentation_time": calendar_clock, "cutoff_time": calendar_clock,
        }, required=[]),
        "eod": obj({"time": calendar_clock, "weekdays": calendar_days}, required=[]),
    }, required=[])
    reporting = obj({
        'mode': enum('off', 'teams', 'slack', 'both'),
        'bindings': arr(obj({
            'project': text(maxLength=256), 'repository': text(maxLength=256),
            'scope_revision': text(maxLength=256), 'platform': enum('teams', 'slack'),
            'destination': text(maxLength=256), 'revision': text(maxLength=256),
            'secret_ref': text(maxLength=256, pattern=r'^(env|vault|secret):[A-Za-z0-9_./-]+$'),
        }), maxItems=2),
    }, required=[])
    from agentic.reporting.settings import BINDING_PATTERNS
    for field, pattern in BINDING_PATTERNS.items():
        reporting['properties']['bindings']['items']['properties'][field]['pattern'] = '^(?:' + pattern + ')$'
    schemas["operating-config"] = obj({
        'reporting': reporting,
        "operating_calendar": operating_calendar,
        "budgeting": obj({"accounting_enabled": BOOL, "enforcement_enabled": BOOL,
                          "max_tokens_per_ticket": integer(1),
                          "max_tokens_per_project": integer(1),
                          "enforcement_mode": enum("strict", "pre_run")},
                         required=["accounting_enabled", "enforcement_enabled",
                                   "max_tokens_per_ticket", "max_tokens_per_project"],
                         allOf=[{"if": {"properties": {"enforcement_enabled": const(True)}},
                                 "then": {"properties": {"accounting_enabled": const(True)}}}]),
        "version": const(1),
        "source": {"type": "string", "pattern": "^(default|user|recommendation:R-[0-9a-f]{24})$"},
        "epic_overrides": {
            "type": "object", "maxProperties": 1000,
            "propertyNames": {"maxLength": 80},
            "patternProperties": {
                "^[A-Z][A-Z0-9_]*-[1-9][0-9]*$": operating_epic_override,
            },
            "additionalProperties": False,
        },
        "streams": operating_streams,
        "controller": operating_model,
        "specialist": operating_model,
        "simple_worker": obj({**operating_model["properties"], "enabled": BOOL},
                             required=["model", "reasoning_effort", "enabled"]),
        "critic": operating_model,
    }, required=["version", "source", "streams", "controller", "specialist", "simple_worker"],
       allOf=[{"if": {"not": {"required": ["critic"]}},
               "then": {"allOf": reviewer_requirements}}])
    schemas["operating-change"] = obj({
        "id": {"type": "string", "pattern": "^C-[0-9a-f]{32}$"},
        "created_at": text(20, format="date-time", maxLength=40),
        "instruction": {"type": ["string", "null"], "maxLength": 65536},
        "before_hash": {"anyOf": [{"type": "string", "pattern": "^[0-9a-f]{64}$"},
                                    {"type": "null"}]},
        "after_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "changes": {"type": "array", "maxItems": 64,
                    "items": obj({"path": text(maxLength=128), "before": {}, "after": {}})},
        "source": {"type": "string", "pattern": "^(default|user|recommendation:R-[0-9a-f]{24})$"},
        "applied_from": enum("chat", "bootstrap"),
        "sequence": {"type": "integer", "minimum": 1},
        "previous_change_id": {"type": ["string", "null"],
                               "pattern": "^C-[0-9a-f]{32}$"},
        "governance_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    }, allOf=[{
        "if": {"properties": {"applied_from": const("chat")}},
        "then": {"properties": {"instruction": text()}},
        "else": {"properties": {"instruction": {"type": "null"}}},
    }])
    schemas['operating-change']['properties']['unprotected_before_hash'] = {'type': ['string', 'null'], 'pattern': '^[0-9a-f]{64}$'}
    schemas['operating-change']['properties']['unprotected_after_hash'] = DIGEST
    schemas['operating-change']['properties']['legacy_before_configuration'] = {'type': 'object'}
    schemas["operating-epics"] = obj({
        "schema_version": const(1),
        "epics": {"type": "array", "maxItems": 1000, "items": obj({
            "id": {"type": "string", "pattern": "^[A-Z][A-Z0-9_]*-[1-9][0-9]*$"},
            "title": text(maxLength=2048),
            "scope": {"anyOf": [
                {"type": "null"},
                {"type": "array", "maxItems": 64,
                 "items": {"type": "string", "maxLength": 512}},
            ]},
            "risk_flags": {"type": "array", "uniqueItems": True, "maxItems": 32,
                           "items": text(maxLength=128)},
            "complexity": enum("low", "medium", "high"),
            "uncertainty": enum("low", "medium", "high"),
            "verification": enum("strong", "weak", "none"),
        }, required=["id", "title", "scope"])},
    })
    schemas["operating-recommendation"] = obj({
        "id": {"type": "string", "pattern": "^R-[0-9a-f]{24}$"},
        "created_at": text(20, format="date-time", maxLength=40),
        "operating_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "governance_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "inputs": obj({
            "epics": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "inventory": {"anyOf": [
                {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                {"type": "null"},
            ]},
        }),
        "input_files": obj({
            "epics": {"type": ["string", "null"]},
            "inventory": {"type": ["string", "null"]},
        }),
        "input_content": obj({
            "epics": {"type": "string", "maxLength": 1048576},
            "inventory": {"type": ["string", "null"], "maxLength": 1048576},
        }),
        "rows": {"type": "array", "maxItems": 14016, "items": obj({
            "path": text(maxLength=128), "current": {}, "recommended": {},
            "reason": text(maxLength=4096),
        })},
        "epic_count": {"type": "integer", "minimum": 0},
        "ticket_count": {"type": "integer", "minimum": 0},
        "execution_authority": FALSE,
        "applied": FALSE,
    })
    private_sha = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
    private_count = integer(0, maximum=1000000)
    private_candidate = obj({
        "repository_id": {"type": "integer", "minimum": 1},
        "pr_number": {"type": "integer", "minimum": 1},
        "base_sha": {"type": "string", "pattern": "^[0-9a-f]{40,64}$"},
        "head_sha": {"type": "string", "pattern": "^[0-9a-f]{40,64}$"},
        "tree_sha": {"type": "string", "pattern": "^[0-9a-f]{40,64}$"},
        "manifest_sha256": {"$ref": "#/$defs/sha256"},
        "provider_pr_body_sha256": {"$ref": "#/$defs/sha256"},
    })
    schemas["private-deny-scan"] = obj({
        "format": const("awf-private-deny-scan-receipt-1"),
        "policy_id": const("exact-current-tree-baseline-v1"),
        "status": enum("PASS", "BLOCKED"),
        "classification": enum("NO_MATCHES", "BASE_PREEXISTING_UNCHANGED"),
        "candidate": {"$ref": "#/$defs/candidate"},
        "provider_pr_body_sha256": {"$ref": "#/$defs/sha256"},
        "mapping_sha256": {"$ref": "#/$defs/sha256"},
        "scanner_sha256": {"$ref": "#/$defs/sha256"},
        "counts": obj({name: private_count for name in (
            "history_matches", "diff_added_matches", "diff_deleted_matches",
            "body_matches", "base_matches", "head_matches",
        )}),
        "paths": {"type": "array", "items": obj({
            "path": text(maxLength=512, pattern="^[A-Za-z0-9._ -]+(/[A-Za-z0-9._ -]+)*$"),
            "base_count": private_count, "head_count": private_count,
            "multiset_equal": BOOL,
        })},
        "unscanned": {"type": "array", "maxItems": 10000,
                      "items": text(maxLength=1024)},
        "scan_complete": BOOL,
        "baseline_authorization_sha256": {"oneOf": [
            {"type": "null"}, {"$ref": "#/$defs/sha256"},
        ]},
        "private_match_values_included": FALSE,
        "execution_authority": FALSE,
    }, allOf=[
        {"if": {"properties": {"status": const("PASS")}},
         "then": {"properties": {
            "unscanned": {"maxItems": 0}, "scan_complete": const(True),
        }}},
        {"if": {"properties": {"classification": const("NO_MATCHES")}},
         "then": {"properties": {
            "counts": {"properties": {"base_matches": const(0),
                                         "head_matches": const(0)}},
            "paths": {"maxItems": 0},
            "baseline_authorization_sha256": {"type": "null"},
        }}},
        {"if": {"properties": {"status": const("PASS"),
                                  "classification": const("BASE_PREEXISTING_UNCHANGED")}},
         "then": {"properties": {
             "counts": {"properties": {
                 "base_matches": {"minimum": 1}, "head_matches": {"minimum": 1},
                 "history_matches": const(0), "diff_added_matches": const(0),
                 "diff_deleted_matches": const(0), "body_matches": const(0),
             }},
             "paths": {"minItems": 1},
             "baseline_authorization_sha256": {"$ref": "#/$defs/sha256"},
         }}},
    ], **{"$defs": {"sha256": private_sha, "candidate": private_candidate}})
    schemas["private-deny-baseline-authorization"] = obj({
        "format": const("awf-private-deny-baseline-authorization-1"),
        "candidate": {"$ref": "urn:awf:1.2:private-deny-scan#/$defs/candidate"},
        "provider_pr_body_sha256": {"$ref": "urn:awf:1.2:private-deny-scan#/$defs/sha256"},
        "mapping_sha256": {"$ref": "urn:awf:1.2:private-deny-scan#/$defs/sha256"},
        "authorized_by": text(maxLength=512),
        "authorization_ref": text(maxLength=512),
    })
    schemas["candidate"] = obj({"host": text(format="uri"), "repository_id": integer(1),
        "repository": text(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"),
        "pr_number": integer(1), "target_base_branch": text(), "head_sha": SHA,
        "target_base_sha": SHA, "merge_base_sha": SHA, "head_tree_sha": SHA,
        "integration_tree_sha": SHA, "tested_merge_sha": nullable(SHA),
        "diff_sha256": DIGEST, "merge_method": enum("merge", "squash", "rebase")})
    review_tuple = obj({"repository": text(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"),
        "base_sha": SHA, "head_sha": SHA, "head_tree_sha": SHA,
        "contract_sha256": DIGEST, "review_input_sha256": DIGEST})
    review_counts = obj({name: integer() for name in
        ["required", "completed", "acceptable", "failed", "stale", "outstanding"]})
    reviewer_state = obj({"reviewer_id": text(),
        "state": enum("MISSING", "RUNNING", "ACCEPTABLE", "FAILED", "TIMED_OUT", "MALFORMED", "CANCELLED", "STALE", "DUPLICATE")})
    schemas["review-completion"] = obj({"schema_version": const(3), "cycle_id": UUID,
        "state": enum("COLLECTING", "SUBMITTING", "SUBMITTED", "SUBMISSION_UNKNOWN", "INVALIDATED"),
        "current": BOOL, "ready": BOOL, "tuple": review_tuple, "tuple_sha256": DIGEST,
        "required_reviewers": arr(text(), 1, uniqueItems=True), "reviewer_set_sha256": DIGEST,
        "counts": review_counts, "reviewers": arr(reviewer_state, 1, uniqueItems=True),
        "completion_snapshot_sha256": nullable(DIGEST)}, allOf=[
            {"if": {"properties": {"ready": const(True)}}, "then": {"properties": {
                "state": const("COLLECTING"), "current": const(True),
                "counts": {"properties": {"failed": const(0), "stale": const(0), "outstanding": const(0)}},
                "reviewers": {"items": {"properties": {"state": const("ACCEPTABLE")}}}}}}])
    schemas["review-completion"]["properties"]["exported_round_receipts"] = arr(
        REVIEW_ROUND_RECEIPT, uniqueItems=True)
    completion_snapshot = obj({"cycle_id": UUID, "tuple": review_tuple, "tuple_sha256": DIGEST,
        "required_reviewers": arr(text(), 1, uniqueItems=True), "reviewer_set_sha256": DIGEST,
        "counts": review_counts, "results": arr(obj({"reviewer_id": text(), "state": const("ACCEPTABLE"),
            "result_sha256": DIGEST, "terminal_at": TIME}), 1, uniqueItems=True)})
    schemas["review-submission"] = obj({"submission_id": UUID, "cycle_id": UUID,
        "completion_snapshot": completion_snapshot, "completion_snapshot_sha256": DIGEST,
        "aggregate": {}, "aggregate_sha256": DIGEST,
        "provider_preconditions": obj({"operation_id": UUID, "prepared_at": TIME,
            "repository": review_tuple["properties"]["repository"],
            "base_sha": SHA, "head_sha": SHA, "head_tree_sha": SHA,
            "tuple_sha256": DIGEST, "reviewer_set_sha256": DIGEST,
            "completion_snapshot_sha256": DIGEST, "aggregate_sha256": DIGEST}),
        "execution_authority": FALSE})
    classification_evidence = {str(tier): STRINGS for tier in (1, 2, 3)}
    classification_evidence_schema = obj(classification_evidence, minProperties=1)
    classification_evidence_schema["required"] = []
    schemas["risk-classification"] = obj({
        "tier": enum(1, 2, 3), "matched_tiers": arr(enum(1, 2, 3), 1, uniqueItems=True),
        "evidence": classification_evidence_schema, "rule": text(), "risk_flags": STRINGS})
    schemas["review-verdict"] = obj({
        "record_id": UUID, "created_at": TIME, "producer_id": text(), "run_id": UUID, "binding": BINDING,
        "verdict": enum("PASS", "P1", "P2", "REQUEST_CHANGES"),
        "tier": enum(1, 2, 3), "round": integer(1), "head_sha": SHA,
        "critic_artifact_binding": CRITIC_ARTIFACT_BINDING,
        "reviewer_id": text(), "pr_comment_url": text(format="uri"),
        "pr_body_link": text(format="uri"), "evidence": STRINGS,
        "posting_observation": obj({"source": const("host_observation"), "observed_at": TIME,
            "producer_id": text(), "run_id": UUID, "provider_kind": const("github"),
            "critic_artifact_binding": CRITIC_ARTIFACT_BINDING,
            "review_verdict_record_id": UUID, "review_verdict_sha256": DIGEST,
            "repository_id": integer(1), "pr_number": integer(1), "comment_id": integer(1),
            "comment_url": text(format="uri"), "comment_bytes": text(2), "comment_sha256": DIGEST,
            "body_link": text(format="uri"), "body_bytes": text(2), "body_sha256": DIGEST,
            "provider_response_bytes": BASE64_BYTES, "provider_response_sha256": DIGEST,
            "collector_receipt_sha256": DIGEST}),
        "owner_review": BOOL,
        "owner_id": integer(1),
        "candidate_binding": obj({"repository_id": integer(1), "pr_number": integer(1),
                                   "base_sha": SHA, "head_sha": SHA}),
        "critic_review": obj({"record_id": UUID, "run_id": UUID, "round": integer(1), "head_sha": SHA,
                               "verdict": enum("APPROVE", "REQUEST_CHANGES"), "findings_sha256": DIGEST}),
        })
    stream_status = obj({"stream": text(), "state": enum("WORKING", "PAUSED_INPUT", "BLOCKED", "COMPLETE"),
        "ticket": nullable(text()), "actor": text(), "reason": text(), "next_action": text(),
        "resume_trigger": text(), "exact_tuple": text(), "activity": text(), "verification_gate": text(),
        "reviewer_completion": review_counts, "open_findings": integer(), "jira_status": text(),
        "updated_at": TIME})
    unresolved_dispatch = obj({"dispatch_id": text(), "stream": text(), "ticket": text(),
        "exact_tuple": text(), "status": const("UNKNOWN"), "detached": BOOL, "updated_at": TIME})
    review_candidate = obj({"repository_id": integer(1), "pull_request": integer(1),
        "head_sha": SHA, "base_sha": SHA, "head_tree_sha": SHA, "final_gate_sha256": DIGEST})
    review_intent = obj({"intent_id": DIGEST, "candidate": review_candidate,
        "state": enum("PENDING", "CLAIMED", "DELIVERED", "WITHDRAWN", "EXHAUSTED"),
        "ready_at": TIME, "attempts": integer(), "held": BOOL, "scheduled_at": nullable(TIME),
        "reason": text(), "changed_at": TIME, "retry_at": nullable(TIME)})
    unresolved_review_batch = obj({"batch_id": DIGEST, "prepared_at": TIME,
        "state": const("UNKNOWN"), "reason": text(), "intent_ids": arr(DIGEST, 1)})
    exhausted_review_alert = obj({"intent_id": DIGEST, "state": const("EXHAUSTED"),
        "reason": text(), "retry_at": nullable(TIME)})
    review_status = obj({"intents": arr(review_intent),
        "unresolved_batches": arr(unresolved_review_batch),
        "owner_alerts": arr({"oneOf": [exhausted_review_alert, unresolved_review_batch]})})
    controller_status_digest = obj({"schema_version": const(3), "delivery_id": DIGEST, "observed_at": TIME,
        "kind": enum("REGULAR", "CHANGE"), "cadence_seconds": integer(1), "all_complete": BOOL,
        "review_batching": review_status,
        "unresolved_dispatches": {"type": "array", "items": unresolved_dispatch},
        "streams": arr(stream_status, 1, uniqueItems=True)}, allOf=[
            {"if": {"properties": {"all_complete": const(True)}},
             "then": {"properties": {"streams": {"items": {"properties": {"state": const("COMPLETE")}}}}}},
            {"if": {"properties": {"all_complete": const(False)}},
             "then": {"properties": {"streams": {"contains": {"properties": {"state": {"not": const("COMPLETE")}}}}}}}])
    controller_status_digest["required"].remove("unresolved_dispatches")
    controller_status_digest["required"].remove("review_batching")
    controller_status_digest['properties']['owner_policy_warnings'] = arr({'oneOf': [
        obj({'path': const('$.merge_gate.shared_owner_automation_actor_id'),
             'code': const('SHARED_OWNER_AUTOMATION_ACCOUNT'), 'message': text()}),
        obj({'path': const('$.jira.shared_owner_controller_actor_id'),
             'code': const('SHARED_OWNER_CONTROLLER_JIRA_ACCOUNT'), 'message': text()})]}, 1, maxItems=3)
    controller_status_digest['properties']['supersedes_delivery_id'] = DIGEST
    controller_status_digest['properties']['jira_owner_policy_observed_at'] = TIME
    controller_status_digest['properties']['owner_policy_observed_at'] = TIME
    schemas["controller-status-digest"] = controller_status_digest
    count_or_unobserved = {"oneOf": [integer(), const("UNOBSERVED")]}
    schemas["jira-progress"] = obj({"schema_version": const(3), "merged_ticket": text(), "scope": text(),
        "scope_sha256": DIGEST, "include_epics": BOOL, "snapshot_id": nullable(text()),
        "observed_at": TIME, "closed": count_or_unobserved, "remaining_open": count_or_unobserved,
        "jira_state": enum("COUNTED", "RECONCILED", "UNOBSERVED", "JIRA_DISABLED"), "reason": text()}, allOf=[
            {"if": {"properties": {"jira_state": const("COUNTED")}}, "then": {"properties": {
                "closed": integer(), "remaining_open": integer(), "snapshot_id": text()}}},
            {"if": {"properties": {"jira_state": {"enum": ["RECONCILED", "UNOBSERVED", "JIRA_DISABLED"]}}},
             "then": {"properties": {"closed": const("UNOBSERVED"), "remaining_open": const("UNOBSERVED")}}}])
    ac = obj({"id": text(), "text": text(), "validation": text()})
    dependency = obj({"issue_id": text(), "ticket": text(), "kind": enum("code", "deployment", "migration", "environment"),
        "direction": const("requires"), "satisfied": BOOL, "target": text(), "evidence": arr(text(format="uri"), uniqueItems=True)})
    schemas["jira-snapshot"] = obj({"schema_version": const(3), "issue_id": text(), "project_key": text(),
        "summary": text(), "description": text(0), "acceptance_criteria": arr(ac, 1),
        "dependencies": arr(dependency), "linked_requirements": arr(obj({"uri": text(format="uri"), "version": text(), "sha256": DIGEST})),
        "epic_ids": STRINGS, "labels": STRINGS, "component_ids": STRINGS})
    schemas["ticket-contract"] = obj({"schema_version": const(3), "contract_id": UUID, "contract_version": integer(1),
        "created_at": TIME, "project_id": UUID, "repository_id": integer(1), "issue_id": text(), "ticket": text(),
        "requirements_hash": DIGEST, "policy_hash": DIGEST, "objective": text(), "acceptance_criteria": arr(ac, 1),
        "dependencies": arr(dependency), "branch_origin_sha": SHA, "target_base_branch": text(),
        "scope": obj({"expected_paths": STRINGS, "allowed_adjacent_paths": STRINGS,
                      "protected_interfaces": STRINGS, "forbidden_changes": STRINGS,
                      "governance_change_authorization": nullable(UUID)}),
        "validation": obj({"commands": arr(text(), 1, uniqueItems=True), "test_cases": STRINGS,
                           "tests_not_applicable_reason": nullable(text()),
                           "required_resources": STRINGS,
                           "platform_distinction": nullable(obj({"reason": text(), "regression_test_id": text()}))}),
        "risk_flags": obj({k: BOOL for k in ["security", "schema_or_migration", "public_api", "data_loss", "concurrency", "production", "permissions", "release", "merge_gate", "ci_gate", "high_complexity", "high_uncertainty"]}),
        "specialist_domains": STRINGS, "disposition": enum("DRAFT", "BLOCKED", "READY"),
        "risk_tier": enum(1, 2, 3), "tier_justification": text(),
        "closure_standard": obj({"kind": enum("FULL", "DECLARED_LIMITATIONS"),
                                 "accepted_limitations": arr(obj({"id": text(), "text": text(), "attribution": text()})),
                                 "evidence_required": STRINGS}),
        "owner_closure_required": BOOL, "corrects": nullable(obj({"ticket": text(), "merge_commit_sha": SHA}))},
        allOf=[when("disposition", "READY", {"properties": {"dependencies": {"items": {"properties": {"satisfied": TRUE, "evidence": {"minItems": 1}}}}}}),
               {"if": {"properties": {"closure_standard": {"properties": {"kind": const("DECLARED_LIMITATIONS")}}}},
                "then": {"properties": {"closure_standard": {"properties": {"accepted_limitations": {"minItems": 1}}}}}}])
    schemas["ticket-contract"]["properties"]["scope"]["properties"]["evidence_paths"] = STRINGS
    schemas["ticket-contract"]["properties"]["scope"]["required"].append("evidence_paths")
    schemas["ticket-contract"]["properties"]["risk_flags"]["required"] = [
        key for key in schemas["ticket-contract"]["properties"]["risk_flags"]["required"]
        if key not in {"permissions", "release", "merge_gate", "ci_gate", "high_complexity", "high_uncertainty"}]
    contract_classification_evidence = obj({str(tier): STRINGS for tier in (1, 2, 3)}, minProperties=1)
    contract_classification_evidence["required"] = []
    schemas["ticket-contract"]["properties"]["risk_classification"] = obj({
        "tier": enum(1, 2, 3), "matched_tiers": arr(enum(1, 2, 3), 1, uniqueItems=True),
        "evidence": contract_classification_evidence,
        "rule": text(), "risk_flags": STRINGS})
    schemas["ticket-contract"]["required"].append("risk_classification")
    schemas["work-dispatch"] = bound({"contract_id": UUID, "contract_version": integer(1),
        "role": enum("worker", "amendment"), "branch": text(), "worktree_id": UUID,
        "lease": obj({"required": BOOL, "lease_id": nullable(UUID), "fencing_token": nullable(integer(1)), "expires_at": nullable(TIME)},
             allOf=[when("required", True, {"properties": {"lease_id": UUID, "fencing_token": integer(1), "expires_at": TIME}})]),
        "collision_check": enum("PASS", "FAIL", "UNKNOWN"), "collision_evidence": arr(text(format="uri")),
        "disposition": enum("PROPOSAL", "DENIED", "PERMITTED"), "control_generation": integer(1),
        "required_resources": STRINGS},
        allOf=[when("disposition", "PERMITTED", {"properties": {"collision_check": const("PASS"), "collision_evidence": {"minItems": 1}}})])
    schemas["run-attestation"] = bound({"role": enum(*ROLES), "context_id": UUID, "parent_run_id": nullable(UUID),
        "model": text(), "runtime_version": text(), "instruction_hash": DIGEST, "permission_profile_hash": DIGEST,
        "capabilities": STRINGS, "status": enum("COMPLETE", "FAILED", "CANCELLED"),
        "attestation_evidence": EVIDENCE,
        "resources_held": arr(obj({"name": text(pattern="^[a-z][a-z0-9_]*$"), "slots": capacity(1), "from": TIME, "until": TIME}))})
    change = obj({"path": text(), "action": enum("added", "modified", "deleted")})
    schemas["worker-result"] = bound({"status": enum("COMPLETE", "BLOCKED", "FAILED"), "commit_route": enum("WORKER", "PUBLISHER"), "dispatch_id": UUID,
        "files_changed": STRINGS, "tested_tree": OBJECT_ID, "changes": arr(change, 1, uniqueItems=True),
        "ignored_untracked": STRINGS, "acceptance_criteria": arr(AC_RESULT, 1),
        "validation": arr(obj({"command": text(), "started_at": TIME, "finished_at": TIME, "exit_code": integer(-2147483648),
            "tested_tree_sha": SHA, "clean_checkout": BOOL, "evidence": EVIDENCE,
            "tests_discovered": integer(), "tests_executed": integer(),
            "declared_skips": arr(obj({"id": text(), "reason_code": enum(*SKIP_REASONS)})),
            "unevaluable_files": STRINGS}), 1),
        "self_review_complete": BOOL, "findings_addressed": STRINGS, "blockers": STRINGS, "closure": CLOSURE},
        allOf=[when("commit_route", "PUBLISHER", {"required": ["tested_tree", "changes"]})])
    schemas["amendment-result"] = copy.deepcopy(schemas["worker-result"])
    for name in ("worker-result", "amendment-result"):
        for field in ("commit_route", "tested_tree", "changes", "ignored_untracked"):
            schemas[name]["required"].remove(field)
    review = {"verdict": enum("APPROVE", "REQUEST_CHANGES", "INCOMPLETE"), "acceptance_criteria": arr(AC_RESULT, 1),
              "findings": arr(FINDING), "prior_finding_ids": STRINGS, "closure": CLOSURE,
              "coverage": obj({"complete": BOOL, "file_manifest_sha256": DIGEST, "reviewed_paths": STRINGS, "omissions": STRINGS}),
              "evidence_checked": EVIDENCE}
    schemas["critic-review"] = bound(review, allOf=[when("verdict", "APPROVE", {"properties": {
        "acceptance_criteria": {"items": {"properties": {"verdict": const("PASS")}}}, "findings": NO_BLOCKERS,
        "closure": {"properties": {"result": const("MET")}},
        "coverage": {"properties": {"complete": TRUE, "omissions": {"maxItems": 0}}}}})])
    schemas["specialist-review"] = bound({"domain": text(), "reviewer_identity": text(), "trigger_evidence": EVIDENCE,
        "verdict": enum("PASS", "FAIL", "NOT_APPLICABLE", "INCOMPLETE"), "findings": arr(FINDING),
        "evidence_checked": EVIDENCE}, allOf=[when("verdict", "PASS", {"properties": {"findings": NO_BLOCKERS}})])
    schemas["specialist-dispatch"] = bound({"domain": text(), "required": TRUE, "trigger_evidence": EVIDENCE,
        "reviewer_identity": text(), "permission_profile_hash": DIGEST, "deadline": TIME})
    check = obj({"name": text(), "check_id": text(), "app_id": integer(1), "workflow_path": text(), "workflow_sha": SHA,
        "attempt": integer(1), "event": const("pull_request"), "conclusion": enum("success", "failure", "skipped", "neutral", "pending", "cancelled"),
        "tested_tree_sha": SHA, "tested_commit_sha": SHA, "tests_executed": integer(), "completed_at": TIME, "evidence": EVIDENCE,
        "checkout_depth": enum("full", "shallow", "unknown")})
    schemas["ci-evidence"] = bound({"retrieval_complete": BOOL, "candidate_type": const("synthetic_merge"), "checks": arr(check, 1),
        "collector_attestation_id": UUID})
    schemas["pr-snapshot"] = bound({"state": enum("OPEN", "CLOSED", "MERGED"), "draft": BOOL, "mergeable": BOOL,
        "retrieval_complete": BOOL, "file_manifest": arr(obj({"path": text(), "blob_sha": SHA}), 1),
        "body_sha256": DIGEST,
        "blocking_threads": arr(obj({"id": text(), "status": enum("OPEN", "RESOLVED"), "evidence": EVIDENCE})),
        "scope_pass": BOOL, "dependency_compatibility_pass": BOOL, "ruleset_verified": BOOL,
        "specialist_domains": STRINGS, "classification_complete": BOOL, "collector_attestation_id": UUID,
        "evidence": EVIDENCE})
    scan_finding = obj({"commit": OBJECT_ID, "path": text(), "line": nullable(integer(1)), "source": text(),
        "change": nullable(enum("added", "deleted")), "detector_id": text(),
        "classification": enum("BLOCKING", "PRE_EXISTING"), "redacted_excerpt": text()})
    unscanned = obj({"commit": OBJECT_ID, "path": text(), "source": text(),
        "reason": enum("binary", "oversize", "invalid-utf8"),
        "parent": nullable(OBJECT_ID)})
    schemas["publication-scan"] = obj({"schema_version": const(3), "status": enum("PASS", "BLOCKED"),
        "base_sha": OBJECT_ID, "head_sha": OBJECT_ID, "pr_body_sha256": nullable(DIGEST),
        "additional_pr_body_sha256": arr(DIGEST), "comment_sha256": arr(DIGEST),
        "mapping_sha256": nullable(DIGEST), "project_config_sha256": nullable(DIGEST),
        "mapping_loaded": BOOL, "mapping_location": const(".agentic-state/publication-deny.json"),
        "commits_scanned": arr(OBJECT_ID), "findings": arr(scan_finding),
        "total_findings": integer(), "blocking_findings": integer(), "pre_existing_findings": integer(),
        "unscanned": arr(unscanned), "unscanned_count": integer(),
        "coverage": obj({"current_files": TRUE, "commit_messages": TRUE, "every_patch": TRUE,
            "generated_reports": text(), "captured_command_output": text(), "strict_utf8": TRUE,
            "pr_bodies": BOOL, "pr_comments": BOOL}),
        "execution_authority": FALSE})
    schemas["publication-scan"]["properties"]["supplemental_project_config_sha256"] = {
        "type": "string", "pattern": DIGEST["pattern"]}
    schemas["rules-activation-decision"] = obj({
        "format": const("awf-rules-activation-decision-1"),
        "status": enum("BLOCKED", "RULES_OBSERVED"),
        "configuration": obj({"status": const("ACCEPTED"), "policy_sha256": DIGEST,
                              "merge_method": enum("merge", "squash", "rebase")}),
        "binding": obj({"repository": text(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"),
                        "repository_id": integer(1), "default_branch": text()}),
        "observed_rules_state": enum("APPLIED", "MISSING", "UNOBSERVED"),
        "observed_rules": {"type": "object"},
        "publication_consequence": obj({"code": enum("PUBLICATION_GOVERNANCE_OBSERVED",
            "PUBLICATION_GOVERNANCE_MISSING", "PUBLICATION_GOVERNANCE_UNOBSERVED"), "message": text()}),
        "proposed_ruleset": {"type": "object"},
        "proposed_ruleset_sha256": DIGEST,
        "owner_approval_action": obj({"required": BOOL,
            "state": enum("PENDING", "DECLINED", "APPLIED", "NOT_REQUIRED", "NOT_AVAILABLE"),
            "actor": const("repository_owner_or_administrator"), "approval": text(),
            "provider_request": obj({"method": const("POST"), "endpoint": text(),
                                     "body_sha256": DIGEST, "body": {"type": "object"}})}),
        "post_action_observation": obj({"required": BOOL,
            "state": enum("APPLIED", "MISSING", "UNOBSERVED", "NOT_APPLICABLE"),
            "observation_sha256": nullable(DIGEST), "observed_at": nullable(TIME),
            "configuration_compatible": nullable(BOOL)}),
        "final_rules_state": enum("APPLIED", "MISSING", "UNOBSERVED"),
        "operational_blocker": BOOL,
        "blocker_codes": arr(enum("RULES_UNOBSERVED", "RULES_OBSERVATION_NOT_LIVE", "RULES_OBSERVATION_INVALID",
            "RULES_OBSERVATION_WRONG_REPOSITORY", "RULES_OBSERVATION_WRONG_REPOSITORY_ID",
            "RULES_OBSERVATION_WRONG_DEFAULT_BRANCH", "RULES_OBSERVATION_STALE_OR_FUTURE",
            "RULES_MISSING", "OWNER_APPROVAL_PENDING",
            "OWNER_DECLINED", "POST_ACTION_OBSERVATION_MISSING", "POST_ACTION_OBSERVATION_INVALID",
            "POST_ACTION_OBSERVATION_NOT_LIVE", "POST_ACTION_OBSERVATION_WRONG_REPOSITORY",
            "POST_ACTION_OBSERVATION_WRONG_REPOSITORY_ID",
            "POST_ACTION_OBSERVATION_WRONG_DEFAULT_BRANCH", "POST_ACTION_OBSERVATION_STALE_OR_FUTURE",
            "POST_ACTION_OBSERVATION_NOT_FRESH", "RULES_MISSING_AFTER_ACTION"), uniqueItems=True),
        "provider_mutation_performed": FALSE,
        "execution_authority": FALSE,
    }, allOf=[when("status", "RULES_OBSERVED", {"properties": {
        "operational_blocker": FALSE, "blocker_codes": {"maxItems": 0},
        "final_rules_state": const("APPLIED")}}),
        when("status", "BLOCKED", {"properties": {
            "operational_blocker": TRUE, "blocker_codes": {"minItems": 1}}})])
    schemas["run-disposition-request"] = obj({
        "format": const("awf-run-disposition-request-1"), "request_id": UUID,
        "project_id": text(), "ticket_id": text(), "run_id": UUID,
        "runs_used": integer(1), "run_cap": integer(1),
        "open_findings": STRINGS,
        "recommended_action": enum("continue", "rescope", "park"),
        "recorded_at": TIME, "owner_delivery_required": TRUE})
    schemas["doctor-output"] = obj({
        "format": const("awf-doctor-1"), "template_version": const(VERSION), "root": text(),
        "runtime": obj({"interpreter": text(), "entry_point": text(),
                        "interpreter_exists": BOOL, "entry_point_exists": BOOL}),
        "shell": const("powershell"),
        "commands": arr(obj({"purpose": enum("adoption", "verification", "validation", "status", "operating"),
                             "command": text(), "expected_exit_codes": arr(integer(), 1, uniqueItems=True)}), 5,
                        maxItems=5, allOf=[
                            {"contains": {"properties": {"purpose": const(purpose)}, "required": ["purpose"]},
                             "minContains": 1, "maxContains": 1}
                            for purpose in ("adoption", "verification", "validation", "status", "operating")]),
        "long_argument_transport": obj({"method": const("literal_argv"),
            "detail": const("Every supported value, including long hashes and paths, is passed as one literal argv element with PowerShell single-quote escaping. No generic JSON carrier or response-file transport is implemented.")}),
        "activation_summary": obj({"status": const("EXTENSION_POINT"), "detail": text()}),
        "execution_authority": FALSE})
    # Runtime diagnostics are optional for older producers, but draft forms
    # expose every property, including the healthy runtime's empty values.
    schemas["doctor-output"]["properties"] = {
        "warnings": {"type": "array", "items": text()},
        "next_action": {"type": ["string", "null"], "minLength": 1},
        **schemas["doctor-output"]["properties"],
    }
    gate_results = obj({name: obj({"result": enum("PASS", "FAIL", "N_A"), "evidence": EVIDENCE}) for name in GATE_NAMES})
    gate_pass = {"properties": {"gates": {"properties": {name: {"properties": {"result": const("PASS")}}
                    for name in GATE_NAMES if name != "specialist_reviews"}}, "execution_authority": FALSE}}
    gate_pass["properties"]["gates"]["properties"]["specialist_reviews"] = {"properties": {"result": enum("PASS", "N_A")}}
    schemas["final-gate"] = bound({"candidate": ref("candidate"), "review_submission": ref("review-submission"), "gates": gate_results,
        "record_ids": STRINGS, "required_specialist_domains": STRINGS, "residual_risks": STRINGS,
        "risk_tier": enum(1, 2, 3), "tier_justification": text(), "closure_standard": enum("FULL", "DECLARED_LIMITATIONS"),
        "risk_classification": ref("risk-classification"),
        "accepted_findings": STRINGS,
        "verified_critic_artifact_bindings": arr(CRITIC_ARTIFACT_BINDING, uniqueItems=True),
        "conclusion": enum("READY_FOR_OWNER_AUTHORIZATION", "NOT_READY"),
        "execution_authority": FALSE, "evaluation_mode": const("offline_reference"), "expires_at": TIME},
        allOf=[when("conclusion", "READY_FOR_OWNER_AUTHORIZATION", gate_pass), {
            "if": {"properties": {"required_specialist_domains": {"minItems": 1}, "conclusion": const("READY_FOR_OWNER_AUTHORIZATION")}},
            "then": {"properties": {"gates": {"properties": {"specialist_reviews": {"properties": {"result": const("PASS")}}}}}}}])
    schemas["authorization-request"] = bound({"request_id": UUID, "gate_id": UUID, "gate_hash": DIGEST,
        "candidate": ref("candidate"), "expires_at": TIME, "expected_text": text(), "decision": const("REQUEST_ONLY")})
    schemas["owner-authorization"] = bound({"request_id": UUID, "gate_id": UUID, "gate_hash": DIGEST,
        "source": obj({"channel": const("github_pr_comment"), "event_id": UUID, "comment_id": integer(1),
             "repository_id": integer(1), "pr_number": integer(1), "created_at": TIME, "updated_at": TIME,
             "raw_body": text(), "raw_body_sha256": DIGEST, "actor_id": integer(1), "actor_login": text(),
             "deleted": FALSE, "authentication_evidence": EVIDENCE}),
        "decision": enum("AUTHORIZE", "DENY", "REVOKE"), "parser_version": const("awf-auth-1"),
        "candidate": ref("candidate"), "expires_at": TIME, "execution_authority": FALSE})
    schemas["blocker"] = bound({"reason_code": text(), "summary": text(), "evidence": EVIDENCE,
        "resume_state": enum(*RESUME_STATES),
        "resolved": BOOL, "resolution_evidence": arr(text(format="uri"))})
    schemas["failure"] = bound({"reason_code": text(), "summary": text(), "recoverable": BOOL, "outcome_uncertain": BOOL, "evidence": EVIDENCE})
    schemas["recovery"] = bound({"previous_state": enum(*STATES), "resume_state": enum(*STATES), "blocker_id": UUID,
        "reconciliation_id": UUID, "evidence": EVIDENCE})
    schemas["merge-attempt"] = bound({"operation_id": UUID, "authorization_id": UUID, "candidate": ref("candidate"),
        "status": enum("PROPOSED", "UNKNOWN", "DENIED"), "execution_authority": FALSE, "evidence": EVIDENCE})
    schemas["merge-result"] = bound({"operation_id": UUID, "candidate": ref("candidate"), "merged": BOOL,
        "result_commit_sha": nullable(SHA), "result_tree_sha": nullable(SHA), "observed_base_before": nullable(SHA),
        "authorized_candidate_matched": BOOL, "evidence": EVIDENCE}, allOf=[when("merged", True, {"properties": {"result_commit_sha": SHA, "result_tree_sha": SHA}})])
    schemas["jira-transition"] = bound({"operation_id": UUID, "merge_result_id": nullable(UUID),
        "jira_provider": JIRA_PROVIDER,
        "lifecycle_event": enum(*LIFECYCLE_EVENTS),
        "from_status_id": text(), "to_status_id": text(), "transition_id": text(),
        "status": enum("PROPOSED", "UNKNOWN", "SUCCEEDED", "FAILED"), "evidence": EVIDENCE,
        "read_back": obj({"observed_status": nullable(text()), "observed_actor": nullable(text()), "observed_at": nullable(TIME)})},
        allOf=[when("lifecycle_event", "JIRA_RECONCILED", {"properties": {"merge_result_id": UUID}})])
    signed = {"authorization_request_id": UUID, "owner_source": obj({"channel": const("github_pr_comment"), "comment_id": integer(1),
        "actor_id": integer(1), "actor_login": text(), "raw_body": text(), "raw_body_sha256": DIGEST, "created_at": TIME, "updated_at": TIME})}
    schemas["review-cap-disposition"] = bound({"record_id": DIGEST,
        "decision": enum("MERGE_WITH_NOTES", "PARK", "RESCOPE", "EXTEND_ONE_CYCLE"),
        "critic_artifact_binding": CRITIC_ARTIFACT_BINDING,
        "review_verdict_record_id": UUID, "review_verdict_sha256": DIGEST,
        "open_finding_ids": STRINGS, "notes": text(0), "cycles": integer(), "cap_extensions": integer(),
        "successor_ticket": nullable(text()), **signed, "evidence": EVIDENCE},
        allOf=[when("decision", "RESCOPE", {"properties": {"successor_ticket": text()}})])
    schemas["finding-disposition"] = bound({"finding_id": text(), "decision": enum("ACCEPT_RISK", "REQUIRE_FIX", "NOT_A_DEFECT"),
        "rationale": text(), "head_sha": SHA, **signed, "evidence": EVIDENCE})
    schemas["tier-reassignment"] = bound({"contract_id": UUID, "contract_version": integer(1), "from_tier": enum(1, 2),
        "to_tier": enum(1, 2), "rationale": text(), **signed, "evidence": EVIDENCE})
    schemas["owner-closure"] = bound({"merge_result_id": UUID, "closure_kind": enum("release", "publication", "qualification", "cutover", "production_acceptance", "other"),
        "rationale": text(), **signed, "evidence": EVIDENCE})
    # Enrolled owner consumers retain accepted policy outside signed
    # provider bodies. Other consumers still use the rootless refusal. These
    # optional fields form one closed, indivisible annotation; semantic checks
    # re-observe its exact policy bytes before accepting a shared actor.
    owner_policy_annotation = {
        "shared_owner_automation_account": TRUE,
        "owner_policy_sha256": DIGEST,
        "accepted_owner_policy": obj({
            "status": const("OBSERVED"), "shared_owner_automation_actor_id": integer(1),
            "policy_sha256": DIGEST, "config_sha256": DIGEST, "workflow_sha256": DIGEST,
            "default_branch_ref": text(pattern="^refs/remotes/origin/.+$"),
            "default_branch_commit": OBJECT_ID,
            "warnings": arr({"oneOf": [
                obj({"path": const("$.merge_gate.shared_owner_automation_actor_id"),
                     "code": const("SHARED_OWNER_AUTOMATION_ACCOUNT"), "message": text()}),
                obj({"path": const("$.jira.shared_owner_controller_actor_id"),
                     "code": const("SHARED_OWNER_CONTROLLER_JIRA_ACCOUNT"), "message": text()})]}, 1, maxItems=2),
            "execution_authority": FALSE,
        }),
    }
    owner_policy_annotation["accepted_owner_policy"]["properties"]["shared_owner_controller_actor_id"] = text(pattern=r"^\S(?:(?:\s|\S)*\S)?$")
    jira_owner_policy = copy.deepcopy(owner_policy_annotation['accepted_owner_policy'])
    jira_owner_policy['properties']['shared_owner_automation_actor_id'] = nullable(integer(1))
    jira_owner_policy['required'].append('shared_owner_controller_actor_id')
    schemas['jira-shared-owner-evidence'] = obj({
        'shared_owner_controller_account': TRUE, 'owner_policy_sha256': DIGEST,
        'accepted_owner_policy': jira_owner_policy, 'controller_history_sha256': DIGEST,
        'owner_closure_required': TRUE,
        'snapshot': obj({'issue_id': text(), 'project_key': text(), 'summary': text(0),
                         'epic_ids': STRINGS, 'labels': STRINGS, 'component_ids': STRINGS}),
        # Raw provider bytes are bounded and interpreted by the existing Jira
        # history rules and independent controller revalidation, not by schema.
        'history': {'type': 'object'}, 'provider_updated_at': text(),
    })
    for name in ("owner-authorization", "review-cap-disposition", "finding-disposition",
                 "tier-reassignment", "owner-closure", "review-verdict", "final-gate"):
        schemas[name]["properties"].update(copy.deepcopy(owner_policy_annotation))
        schemas[name]["dependentRequired"] = {
            key: [other for other in owner_policy_annotation if other != key]
            for key in owner_policy_annotation}
    schemas["closeout-record"] = bound({"pr_number": integer(1), "reviewed_head_sha": SHA, "base_sha": SHA,
        "merge_commit_sha": SHA, "merge_tree_sha": SHA,
        "bound_files": arr(obj({"path": text(), "blob_sha": SHA, "sha256": DIGEST}), 1),
        "gate_record_id": UUID, "review_record_ids": arr(UUID, 1, uniqueItems=True),
        "jira_transition_record_id": nullable(UUID), "evidence": EVIDENCE})
    schemas["comment-digest-input"] = obj({"awf_state": text(), "ticket": text(),
        "repository": GIT_REPOSITORY,
        "pr_number": integer(1), "head_sha": SHA, "base_sha": SHA, "tree_sha": SHA,
        "risk_tier": enum(1, 2, 3), "authorities": arr(enum("merge", "release", "activation", "qualification", "Jira Done"), 1),
        "execution_authority": FALSE}, required=["awf_state", "ticket"])
    for name in ("closeout-record", "final-gate", "comment-digest-input"):
        schemas[name]["properties"]["references"] = arr(ref("reference-record"), 1)
    schemas["scope-change"] = bound({"request_id": UUID, "reason": text(), "requested_changes": arr(text(), 1),
        "decision": enum("REQUESTED", "APPROVED", "DENIED"), "owner_ids": arr(integer(1), uniqueItems=True),
        "expires_at": TIME, "evidence": EVIDENCE}, allOf=[when("decision", "APPROVED", {"properties": {"owner_ids": {"minItems": 1}}})])
    schemas["controller-event"] = obj({"schema_version": const(3), "event_id": UUID, "project_id": UUID,
        "sequence": integer(1), "timestamp": TIME, "actor": enum(*ROLES), "event_type": enum(*CONTROLLER_EVENT_TYPES),
        "digest_sha256": nullable(DIGEST),
        "ticket": nullable(text()), "previous_state": nullable(enum(*STATES)), "state": nullable(enum(*STATES)),
        "candidate": nullable(ref("candidate")), "external_event_id": nullable(text()),
        "correlation_id": UUID, "causation_id": nullable(UUID), "payload_hash": DIGEST,
        "previous_hash": DIGEST, "event_hash": DIGEST, "evidence": EVIDENCE}, allOf=[{
            "if": {"properties": {"event_type": enum("MERGED", "MERGE_ATTEMPTED", "OWNER_AUTHORIZED", "JIRA_DONE")}},
            "then": {"properties": {"candidate": ref("candidate"), "ticket": text(), "state": enum(*STATES)}}},
            when("event_type", "evidence_comment", {"properties": {"digest_sha256": DIGEST, "ticket": text()}}),
            when("event_type", "lifecycle_transition", {"properties": {"ticket": text(), "state": enum(*STATES)}})])
    schemas["host-lease"] = obj({"schema_version": const(3), "lease_id": UUID, "project_id": UUID, "task_id": UUID,
        "fencing_token": integer(1), "control_generation": integer(1), "resource_class": enum("standard", "heavy", "gpu"),
        "worker_slots": capacity(1), "heavy_slots": capacity(), "gpu_slots": capacity(), "issued_at": TIME,
        "expires_at": TIME, "status": enum("ACTIVE", "EXPIRED", "RELEASED", "REVOKED"), "evidence": EVIDENCE,
        "resources_held": arr(obj({"name": text(pattern="^[a-z][a-z0-9_]*$"), "slots": capacity(1), "from": TIME, "until": TIME}))})
    schemas["reconciliation"] = obj({"schema_version": const(3), "record_id": UUID, "created_at": TIME, "project_id": UUID,
        "state_revision": integer(), "complete": BOOL, "sources": arr(obj({"source": text(), "complete": BOOL, "observed_at": TIME, "evidence": EVIDENCE}), 1),
        "unknown_operation_ids": STRINGS, "orphan_run_ids": STRINGS, "required_actions": STRINGS})
    schemas["checkpoint"] = obj({"schema_version": const(3), "record_id": UUID, "created_at": TIME, "project_id": UUID,
        "sequence": integer(), "event_hash": DIGEST, "snapshot_hash": DIGEST, "database_backup_uri": text(format="uri")})
    schemas["project-state"] = obj({"schema_version": const(3), "project_id": UUID, "refreshed_at": TIME,
        "sequence": integer(), "event_hash": DIGEST, "control_mode": enum("PAUSED", "RUNNING", "STOPPED"),
        "control_generation": integer(1), "tickets": arr(obj({"issue_id": text(), "state": enum(*STATES), "revision": integer()})),
        "pending_operation_ids": STRINGS, "unknown_operation_ids": STRINGS, "active_lease_ids": STRINGS,
        "owner_actions": STRINGS, "authoritative": FALSE})
    activation_check = obj({"code": text(pattern="^[A-Z][A-Z0-9_]*$"), "stage": text(),
        "state": enum("PASS", "INVALID", "MISMATCH", "UNAVAILABLE", "UNOBSERVED", "NOT_APPLICABLE"),
        "evidence": text(), "remedy": text(), "observed_at": TIME})
    capability = obj({"state": enum("AVAILABLE", "UNAVAILABLE", "UNOBSERVED", "NOT_APPLICABLE"),
        "evidence": text(), "observed_at": TIME}, required=["state", "evidence", "observed_at"])
    capability["properties"]["completed_by"] = text()
    schemas["activation-status"] = {"type": "object", "additionalProperties": True,
        "required": ["version", "project_state", "checks", "capabilities", "activation", "execution_authority"],
        "properties": {"version": const(VERSION),
            "project_state": nullable(enum("INSTALLED", "CONFIGURED", "ACTIVE")),
            "checks": arr(activation_check),
            "capabilities": obj({name: capability for name in ["local_work", "external_data_read",
                "branch_publication", "pr_creation", "independent_review", "jira_read", "jira_write", "merge_execution"]}),
            "activation": obj({"blockers": arr(activation_check), "next_command": text()}),
            "execution_authority": FALSE}}
    schemas["activation-status"]["properties"]["activation"]["properties"]["warnings"] = arr(text())
    schemas["evidence-bundle"] = obj({"schema_version": const(3), "candidate": ref("candidate"),
        "snapshot": ref("jira-snapshot"), "contract": ref("ticket-contract"), "dispatch": ref("work-dispatch"),
        "worker": ref("worker-result"), "critic": ref("critic-review"), "specialists": arr(ref("specialist-review")),
        "review_submission": ref("review-submission"),
        "ci": ref("ci-evidence"), "pr": ref("pr-snapshot"), "runs": arr(ref("run-attestation"), 3),
        "prior_findings": arr(FINDING), "finding_dispositions": arr(ref("finding-disposition")),
        "cap_disposition": nullable(ref("review-cap-disposition")), "publication_scan": ref("publication-scan"),
        "tier_classification": nullable(ref("risk-classification")), "review_verdicts": arr(ref("review-verdict"), 1),
        "overcap_approvals": arr(OVERCAP_APPROVAL),
        "review_round_receipts": arr(REVIEW_ROUND_RECEIPT),
        "ticketed_p2_records": arr(obj({"finding_id": text(), "ticket_key": text()})),
        "owner_review": nullable(ref("review-verdict")),
        "evidence_registry": arr(obj({"uri": text(format="uri"), "sha256": DIGEST,
            "producer_id": text(), "retained_until": TIME}), 1),
        "provenance_mode": enum("offline_fixture", "production_observation")})
    schemas["evidence-bundle"]["required"].remove("owner_review")
    schemas["evidence-bundle"]["required"].remove("overcap_approvals")
    schemas["evidence-bundle"]["required"].remove("review_round_receipts")
    overcap_schema = schemas["evidence-bundle"]["properties"]["overcap_approvals"]["items"]
    overcap_schema["properties"].update(copy.deepcopy(owner_policy_annotation))
    overcap_schema["dependentRequired"] = {
        key: [other for other in owner_policy_annotation if other != key]
        for key in owner_policy_annotation}
    role_policy = obj({"model": text(), "reasoning_effort": enum("low", "medium", "high", "xhigh", "max", "ultra"),
        "fallback": const("deny"), "approved_model_ids": arr(text(), 1, uniqueItems=True),
        "permission_profile": text(), "network_allowlist": STRINGS})
    schemas["project-config"] = obj({"version": const(3), "template": obj({"expected_workflow_version": const(VERSION)}),
        "project": obj({"id": UUID, "name": text(), "short_name": text()}),
        "jira": obj({"cloud_id": text(), "site": text(format="uri"), "provider_project_id": text(),
          "project_key": text(pattern="^[A-Z][A-Z0-9]*$"), "controller_actor_id": text(),
          "shared_owner_controller_actor_id": nullable(text(pattern=r"^\S(?:(?:\s|\S)*\S)?$")),
          "scope": obj({"allow_entire_project": BOOL, "selector_mode": enum("all", "any"),
              "included_epics": STRINGS, "labels_any": STRINGS, "components_any": STRINGS,
              "additional_jql": const(""), "ownership_required": TRUE}),
          "status_map": obj({k: text() for k in ["backlog", "ready", "in_progress", "in_review", "done"]}),
          "lifecycle_writes": obj({k: BOOL for k in ["in_progress", "in_review", "done"]}),
          "owner_closure_keywords": STRINGS,
          "dependency_direction": const("requires"), "mutations_owner": const("controller")}),
        "github": obj({"host": text(format="uri"), "repository_id": integer(1), "repository": text(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"),
           "expected_actor_id": nullable(integer(1)), "expected_actor_login": nullable(text()),
           "auth_profile": nullable(text()),
           "base_branch": text(), "branch_pattern": text(), "merge_method": enum("merge", "squash", "rebase"),
           "draft_pr_first": TRUE, "one_repository_per_controller": TRUE}),
        "execution": obj({"profile": const("manual_reference"), "max_parallel_tickets": capacity(1),
           "max_lanes": integer(1, maximum=MAX_LANES),
           "child_env_strip_extra": arr(text(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$"), 0, uniqueItems=True),
           "native_streams": obj({"enabled": BOOL, "dispatch_policy": const("ready_independent")}),
           "max_parallel_tickets_per_stream": capacity(1), "max_agent_runs_per_ticket": integer(1),
           "max_spawn_depth": integer(0, maximum=1), "max_amendment_cycles": integer(1),
           "max_cap_extensions": integer(0, maximum=3),
           "risk_tiers": obj({"tier1_eligible_paths": STRINGS, "tier1_excluded_paths": STRINGS,
               "tier1_review": obj({"roles": arr(enum("critic", "specialist"), 1, uniqueItems=True),
                                    "specialist_when_touching": STRINGS, "findings": const("advisory")}),
               "tier2_review": obj({"roles": arr(enum("critic", "specialist"), 2, uniqueItems=True), "findings": const("blocking")}),
                "tier3_review": obj({"roles": arr(enum("critic", "specialist"), 2, uniqueItems=True), "findings": const("blocking"), "max_rounds": integer(1, maximum=3)})}),
           "transient_retry_limit": integer(0, maximum=5), "max_run_seconds": integer(1),
           "max_tool_calls_per_run": integer(1), "max_tokens_per_ticket": integer(1),
           "max_cost_microusd_per_ticket": nullable(integer(1)), "daily_project_cost_microusd": nullable(integer(1)),
           "one_writer_per_ticket": TRUE, "roles": obj({r: role_policy for r in ["controller", "worker", "critic", "specialist"]}),
           "route_capabilities": obj({"observation_path": text(), "max_age_days": integer(1)}),
           "host_broker": obj({"enabled": BOOL, "broker_id": text(0), "lease_before_dispatch": TRUE,
                              "max_workers": capacity(1), "max_heavy_jobs": capacity(), "max_gpu_jobs": capacity(),
                              "resources": {"type": "object", "propertyNames": {"pattern": "^[a-z][a-z0-9_]*$"},
                                            "additionalProperties": capacity(1)}})}),
        "validation": obj({"commands": arr(text(), 1, uniqueItems=True), "ci_candidate_policy": const("synthetic_merge_required"),
          "require_candidate_bound_ci_evidence": TRUE, "required_ci_checks": arr(obj({"name": text(), "app_id": integer(1),
            "workflow_path": text(), "workflow_sha": SHA, "workflow_blob_sha": SHA,
            "min_tests_executed": integer(1), "verifies_history": BOOL, "local_command": text()},
            required=["name", "app_id", "workflow_path", "workflow_sha", "min_tests_executed"]), 0),
          "max_evidence_age_seconds": integer(1), "test_timeout_seconds": integer(1)}),
        "scope": obj({"protected_paths": arr(text(), 1, uniqueItems=True), "generated_paths": STRINGS,
            "architecture_docs": STRINGS, "product_docs": STRINGS}),
        "critic": obj({"required": TRUE, "independent_context": TRUE, "blocking_severities": arr(enum("BLOCKER", "MAJOR", "MINOR", "NIT"), 2, uniqueItems=True),
            "require_re_review_after_any_head_change": TRUE, "require_re_review_after_any_target_base_change": TRUE,
            "require_full_final_review": TRUE}),
        "specialist_reviews": {"type": "object", "minProperties": 1, "additionalProperties": obj({"required_when_triggered": TRUE,
            "paths": STRINGS, "keywords": STRINGS, "risk_flags": STRINGS, "reviewer_identity": text()})},
        "merge_gate": obj({"human_authorization_required": TRUE, "execution_after_authorization": const("owner_manual"),
          "automatic_merge_enabled": FALSE, "require_critic_approval_current_tuple": TRUE, "require_specialist_reviews_current_tuple": TRUE,
          "require_required_ci_green": TRUE, "require_zero_unresolved_blocking_threads": TRUE,
          "invalidate_on_head_change": TRUE, "invalidate_on_target_base_change": TRUE,
          "authorization_ttl_seconds": integer(1, maximum=86400), "trusted_owner_ids": arr(integer(1), 0, uniqueItems=True),
          "shared_owner_automation_actor_id": nullable(integer(1)),
          "production_posting_collector_ids": arr(text(), 0, uniqueItems=True),
          "high_risk_owner_quorum": integer(1)}),
        "controller": obj({**{k: BOOL for k in ["dispatch_enabled", "auto_dispatch", "auto_request_critic", "auto_resume_amendments"]},
                           "auto_transition_jira": BOOL, "status_cadence_seconds": integer(1)}),
        "audit": obj({"store_must_be_outside_worktrees": TRUE, "retention_days": integer(1), "redact_secrets": TRUE}),
        "portfolio": obj({"read_only": TRUE, "cross_project_dispatch": FALSE})})
    jira = schemas["project-config"]["properties"]["jira"]
    # Current governance keys are optional for upgraded 1.8.9 configurations; the
    # code applies the documented defaults when they are absent. Bootstrap writes them.
    execution = schemas["project-config"]["properties"]["execution"]
    for container, keys in ((execution, ["risk_tiers", "max_cap_extensions", "route_capabilities", "child_env_strip_extra", "max_lanes"]),
                            (execution["properties"]["host_broker"], ["resources"]),
                            (jira, ["lifecycle_writes", "owner_closure_keywords"]),
                            (schemas["project-config"]["properties"]["validation"]["properties"]["required_ci_checks"]["items"], ["verifies_history", "local_command"])):
        container["required"] = [key for key in container["required"] if key not in keys]
    execution["properties"]["risk_tiers"]["required"] = [key for key in execution["properties"]["risk_tiers"]["required"]
                                                            if key != "tier3_review"]
    # Null is an explicit installation residue, rejected by semantic acceptance.
    schemas["project-config"]["properties"]["github"]["properties"]["repository_id"] = {"anyOf": [integer(1), {"type": "null"}]}
    github = schemas["project-config"]["properties"]["github"]
    github["required"] = [key for key in github["required"]
                          if key not in {"expected_actor_id", "expected_actor_login", "auth_profile"}]
    jira["properties"]["enabled"] = BOOL
    jira["required"].remove("shared_owner_controller_actor_id")
    for key in ("cloud_id", "provider_project_id", "controller_actor_id"):
        jira["properties"][key] = {"anyOf": [text(), {"type": "null"}]}
    jira["properties"]["site"] = {"anyOf": [text(format="uri"), {"type": "null"}]}
    jira["properties"]["project_key"] = {"anyOf": [text(pattern="^[A-Z][A-Z0-9]*$"), {"type": "null"}]}
    jira["allOf"] = [{"if": {"properties": {"enabled": {"const": False}}, "required": ["enabled"]},
        "then": {"properties": {key: {"type": "null"} for key in
                                  ("cloud_id", "site", "provider_project_id", "project_key", "controller_actor_id")}},
        "else": {"if": {"properties": {key: {"type": "null"} for key in
                    ("cloud_id", "site", "provider_project_id", "project_key", "controller_actor_id")}},
                 "else": {"properties": {"cloud_id": nullable(text()), "site": text(format="uri"),
                                           "provider_project_id": nullable(text()),
                                           "project_key": text(pattern="^[A-Z][A-Z0-9]*$"),
                                           "controller_actor_id": nullable(text())}}}}]
    # Optional for migrated static configurations. Routing has a strict semantic
    # validator in model_routing.py, shared by configuration validation and CLI.
    schemas["project-config"]["properties"]["execution"]["properties"]["model_routing"] = {"type": "object"}
    # New projects derive reviewer count from OPERATING_CONFIG streams.count.
    # A retained explicit legacy count remains binding and must agree; chat
    # operating changes never rewrite this protected governance field.
    schemas["project-config"]["properties"]["execution"]["properties"]["independent_reviewers"] = obj({
        "count": capacity(), "allocation": enum("one_per_stream", "shared_critic")}, required=["allocation"])
    # Optional for upgraded configurations; absence means the documented
    # 10-minute / 600-second controller status cadence.
    schemas["project-config"]["properties"]["controller"]["required"].remove("status_cadence_seconds")
    # This allowlist can only narrow a runtime-owned registry.  It is optional
    # for migrated configurations and cannot register a collector by itself.
    schemas["project-config"]["properties"]["merge_gate"]["required"].remove(
        "production_posting_collector_ids")
    schemas["project-config"]["properties"]["merge_gate"]["required"].remove(
        "shared_owner_automation_actor_id")
    # Optional and append-only for upgrades: tracked declarations add detectors;
    # built-ins can be tuned only by the ignored operator-local mapping.
    schemas["project-config"]["properties"]["publication"] = obj({
        "deny_literals": arr(text(), uniqueItems=True),
        "deny_regexes": arr(obj({"id": text(pattern="^[a-z][a-z0-9_]*$"), "pattern": text(format="regex")}), uniqueItems=True),
        "internal_hostnames": arr(text(pattern="^[A-Za-z0-9][A-Za-z0-9.-]*$"), uniqueItems=True),
        "large_file_allowances": arr(obj({
            # Literal control characters serialize as JSON escapes, avoiding
            # network-share-shaped runs of JSON-escaped regex backslashes.
            "path": text(maxLength=4096, pattern=r"^(?!/)(?!.*[\x5c:*?\[\]" + "\x00-\x1f\x7f" + r"])(?!.*(?:^|/)\.{1,2}(?:/|$))[^/]+(?:/[^/]+)*$"),
            "sha256": DIGEST,
            "reason": text(maxLength=1024, pattern=r"^[^\s](?:[^" + "\x00-\x1f\x7f" + r"]*[^\s])?$"),
            "approver": text(maxLength=255, pattern=r"^[^\s](?:[^" + "\x00-\x1f\x7f" + r"]*[^\s])?$")}), maxItems=256)})
    schemas["project-config"]["properties"]["publication"]["required"].remove("large_file_allowances")
    resource_alias = {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"}
    resource_digest = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
    resource_state = enum(
        "UNOBSERVED", "SANDBOX_BLOCKED", "PROCESS_START_FAILED", "COMMAND_NONZERO",
        "MAPPING_MISSING", "PATH_NOT_FOUND", "ACCESS_DENIED", "INVALID_OUTPUT",
        "READ_VERIFIED", "STALE", "MAPPING_CHANGED")
    receipt_state = copy.deepcopy(resource_state)
    receipt_state["enum"].insert(3, "TIMEOUT")
    schemas["external-resource-claim"] = obj({
        "format": const("awf-external-resource-claim-1"),
        "status": enum("CLAIM_ACCEPTED", "CLAIM_REJECTED"),
        "resource_alias": resource_alias,
        "kind": enum("accessibility", "data_validity", "completeness", "absence"),
        "value": enum("CONFIRMED", "UNCONFIRMED"),
        "reason": nullable(text()),
        "execution_authority": FALSE,
    })
    schemas["external-resource-evidence"] = obj({
        "format": const("awf-external-resource-evidence-1"),
        "resource_alias": resource_alias,
        "observed_at": {"type": "string", "format": "date-time"},
        "result": resource_state,
        "execution_authority": FALSE,
    })
    schemas["external-resource-mapping"] = obj({
        "format": const("awf-external-resource-mapping-1"),
        "resources": {
            "type": "object",
            "propertyNames": {"pattern": "^[a-z][a-z0-9_]{0,63}$"},
            "additionalProperties": obj({
                "local_path": text(),
                "canonical_locator": text(),
                "mapping_kind": enum("local", "mapped_drive", "unc"),
            }),
        },
    })
    schemas["external-resource-receipt"] = obj({
        "format": const("awf-external-resource-receipt-1"),
        "visibility": const("operator_local"),
        "receipt_id": resource_digest,
        "resource_alias": resource_alias,
        "task_id": text(),
        "principal": text(),
        "session_id": text(),
        "observed_at": {"type": "string", "format": "date-time"},
        "permission": obj({
            "access": const("read_only"),
            "scope": enum("one_command", "task", "application_session", "project"),
            "expires_at": nullable({"type": "string", "format": "date-time"}),
            "source": enum("existing_grant", "narrow_approval"),
        }),
        "state": receipt_state,
        "error_layer": text(),
        "command_sha256": resource_digest,
        "attempts": arr(obj({
            "attempted_at": {"type": "string", "format": "date-time"},
            "command_sha256": resource_digest,
            "state": receipt_state,
            "error_layer": text(),
            "exit_code": nullable({"type": "integer"}),
        }), 1, maxItems=2),
        "evidence": obj({
            "listing_limit": {"type": "integer", "minimum": 1, "maximum": 1000},
            "listing_count": nullable({"type": "integer", "minimum": 0}),
            "sample_metadata_observed": BOOL,
            "bytes_read": {"type": "integer", "minimum": 0, "maximum": 1},
            "accessibility": enum("CONFIRMED", "UNCONFIRMED"),
            "data_validity": const("UNCONFIRMED"),
        }),
        "private_mapping_fingerprint": resource_digest,
        "execution_authority": FALSE,
    })
    schemas["external-resource-registry"] = obj({
        "format": const("awf-external-resource-registry-1"),
        "resources": {
            "type": "object",
            "propertyNames": {"pattern": "^[a-z][a-z0-9_]{0,63}$"},
            "additionalProperties": obj({
                "access": enum("read", "read_only", "write"),
                "required_by": {
                    "type": "array", "uniqueItems": True,
                    "items": {"type": "string", "minLength": 1},
                },
                "host_mapping": const("operator_local"),
                "sensitivity": enum("public", "internal", "restricted", "confidential"),
                "probe": obj({
                    "sample_relative_path": text(),
                    "listing_limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                    "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 30},
                }),
            }),
        },
    })
    schemas["external-resource-scan"] = obj({
        "format": const("awf-external-resource-scan-1"),
        "status": const("BOUNDED_SCAN_ACCEPTED"),
        "resource_alias": resource_alias,
        "bounds": obj({
            "recursive": BOOL,
            "max_depth": {"type": "integer", "minimum": 0, "maximum": 32},
            "file_limit": {"type": "integer", "minimum": 1, "maximum": 100000},
            "date_range": obj({
                "start": {"type": "string", "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$"},
                "end": {"type": "string", "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$"},
            }),
            "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 3600},
        }),
        "execution_authority": FALSE,
    })
    # Additive evidence: new producers bind their separately observed operating
    # snapshot; historical records can remain absent/null, never relabelled.
    for name in ("work-dispatch", "specialist-dispatch"):
        schemas[name]["properties"]["operating_hash"] = nullable(DIGEST)
    schemas.update(reference_schemas())
    adapter_setting = obj({"enabled": {"type": "boolean", "default": False},
                           "adapter_id": nullable(text(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"))})
    port_settings = obj({"document": copy.deepcopy(adapter_setting),
                         "evidence": copy.deepcopy(adapter_setting),
                         "responsible_reviewer_ids": arr(integer(1), uniqueItems=True),
                         "signoff_ttl_seconds": integer(1, maximum=900)})
    # Entire optional section omitted by existing adopters: both ports stay OFF.
    schemas["project-config"]["properties"]["document_evidence"] = copy.deepcopy(port_settings)
    schemas["document-evidence-settings"] = port_settings
    schemas["document-evidence-write"] = obj({"operation_id": DIGEST,
        "reference": {"$ref": "urn:awf:1.2:reference-record"}})
    schemas["document-signoff-request"] = obj({
        "request_id": text(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"),
        "reference": {"$ref": "urn:awf:1.2:reference-record"},
        "issued_at": TIME, "expires_at": TIME, "configuration_sha256": DIGEST,
        "execution_authority": FALSE})
    schemas["document-signoff-observation"] = obj({
        "source_id": text(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"),
        "actor_id": integer(1), "created_at": TIME, "updated_at": TIME,
        "raw_body": text(maxLength=4096), "raw_body_sha256": DIGEST,
        "status": const("VERIFIED"), "configuration_sha256": DIGEST})
    schemas.update(status_report_schemas())
    schemas.update(usage_schemas())
    for name in ('estimate_ref', 'forecast_ref'):
        schemas['ticket-contract']['properties'][name] = nullable(obj({'record_id': text(), 'sha256': DIGEST}))
    schemas.update(specification_schemas())
    schemas.update(jira_plan_schemas())
    for name, schema in schemas.items():
        schema.update({"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": f"urn:awf:1.2:{name}",
                       "title": f"Agentic Workflow 1.2 — {name}"})
    schemas["external-resource-evidence"]["title"] += " (tracked view)"
    schemas["external-resource-mapping"]["title"] += " (operator local)"
    schemas["external-resource-receipt"]["title"] += " (operator local)"
    schemas["posting-collector-registration"] = obj({
        "collector_id": const("github-production-posting-collector"),
        "provider_kind": const("github"),
        "implementation_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "release_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "repository_ids": {
            "type": "array",
            "items": integer(1),
            "minItems": 1,
            "uniqueItems": True,
        },
        "receipts": {
            "type": "object",
            "propertyNames": {"format": "uuid"},
            "additionalProperties": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "minProperties": 1,
        },
    })
    schemas["posting-collector-registration"].update({
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:awf:1.2:posting-collector-registration",
        "title": f"Agentic Workflow {VERSION} — posting-collector-registration",
    })
    return schemas


def render_catalog():
    return {name: (json.dumps(schema, indent=2) + "\n").encode("utf-8")
            for name, schema in catalog(include_ticket_plan=True).items()}


def main(argv=()):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="verify generated schema bytes without changing files")
    args = parser.parse_args(argv)
    path = ROOT / ".agentic/schemas"
    rendered = render_catalog()
    if args.check:
        generated_names = {item.name.removesuffix(".schema.json")
                           for item in path.glob("*.schema.json")}
        mismatches = [name for name, data in rendered.items()
                      if not (path / f"{name}.schema.json").is_file()
                      or (path / f"{name}.schema.json").read_bytes() != data]
        mismatches.extend(sorted(generated_names - set(rendered)))
        if mismatches:
            print("Generated schema mismatch: " + ", ".join(mismatches), file=sys.stderr)
            return 1
        print(f"Checked {len(rendered)} generated schemas")
        return 0
    path.mkdir(parents=True, exist_ok=True)
    for name, data in rendered.items():
        (path / f"{name}.schema.json").write_bytes(data)
    print(f"Generated {len(rendered)} schemas")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
