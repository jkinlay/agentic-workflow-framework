"""Offline evidence evaluation. Returns analysis, never an execution permit."""
from __future__ import annotations
import base64
import binascii
from copy import deepcopy
from datetime import timedelta
import fnmatch
from pathlib import Path
import re
import subprocess
import uuid

from . import ValidationError
from .coding_standards_host import AdmissionDriver, require_current_admission
from .canonical import (canonical, candidate_id, fingerprint, fresh, loads,
                        reject_git_sha_candidate_ids, sha256, timestamp, unique)
from .closeout import git
from .configuration import valid_workflow_blob_sha
from .policy import (CAPABILITIES, dependencies_satisfied, inside_scope, safe_path,
                     specialist_domains, validate_config)
from .review_policy import (blocking_findings, check_tier_declaration, closure_met, is_boundary,
                            tier1_specialist_domains, validate_findings)
from .review_tiers import classify
from . import provenance


def _enrolled_standards(context):
    if context is None:
        return False
    from .coding_standards import AcceptedState
    if (not isinstance(context, dict)
            or getattr(context.get('policy'), 'accepted_state', None) is not AcceptedState.ENABLED):
        return False
    if context.get('snapshot') is None:
        raise ValidationError('CODING_STANDARDS_SNAPSHOT_MISSING')
    from .coding_standards_policy import AcceptedStandardsPolicy
    return isinstance(context['policy'], AcceptedStandardsPolicy)


def final_gate_standards_context(config, root, context=None):
    """Observe enrollment independently; caller context only supplies evidence."""
    from .coding_standards_host import (StandardsHost, observe_admission,
                                        require_observation)
    driver_ref = context.get('_admission_driver') if isinstance(context, dict) else None
    driver = driver_ref() if callable(driver_ref) else None
    host = None
    if type(driver) is StandardsHost:
        host = driver
    elif type(driver) is AdmissionDriver:
        host = (driver.config.get(driver.registration_key)
                if driver.registration_key is not None else driver.host)
    # The metadata observer retains the registered host's protected history;
    # a claimed policy in a dormant consistency fixture cannot establish it.
    enabled, observation = observe_admission(host, root, config, reviewed_default=True)
    if not enabled:
        return context
    if not _enrolled_standards(context):
        raise ValidationError('CODING_STANDARDS_EVIDENCE_MISSING')
    if type(host) is not StandardsHost:
        raise ValidationError('CODING_STANDARDS_HOST_UNAVAILABLE')
    # Evidence cannot select a different repository/root or an older accepted
    # snapshot. Reuse the live host observation and accepted-byte resolver.
    observe_admission(host, root, config)
    from .coding_standards_policy import resolve_policy
    if resolve_policy(root, config, previously_enabled=True) != context['policy']:
        raise ValidationError('CODING_STANDARDS_POLICY_CHANGED')

    def revalidate():
        require_observation(observation, host, root, config, previously_enabled=True)
        observe_admission(host, root, config, previously_enabled=True)
        require_current_admission(context)

    revalidate()
    return dict(context, _revalidate_admission=revalidate)


def validate_standards_review(context, *, role, binding, run_id, paths, findings=()):
    """Check supplied standards evidence only for an enrolled snapshot.

    This dormant seam neither resolves policy nor authenticates delivery. The
    host supplies the slice-2 accepted policy, snapshot, explicit limits and
    lint enrollment (commands and dependency digests), plus read/report sidecars
    indexed by run ID. No live catalog or adapter is enrolled here. Limits must
    fit the existing record ceilings; this function approves no owner choice.
    Deviations retain existing finding authority and never create a boundary.
    """
    from .coding_standards_host import AdmissionDriver, require_current_admission
    require_current_admission(context)
    if not _enrolled_standards(context):
        return
    valid = False
    try:
        _standards_review(context, role, binding, run_id, paths, findings)
        valid = True
    except (ValidationError, KeyError, TypeError, ValueError, AttributeError,
            UnicodeError, RecursionError):
        pass
    if not valid:
        # Do not expose owner standards text, parser errors or rejected paths.
        raise ValidationError('CODING_STANDARDS_REVIEW_INVALID')


def _standards_review(context, role, binding, run_id, paths, findings):
    from .canonical import load_yaml
    from .coding_standards import Admission, inspect_blob
    from .coding_standards_schema import MAX_RECORD_BYTES, validate_document
    from .safeio import relative_parts

    def require(condition):
        if not condition:
            raise ValidationError('CODING_STANDARDS_REVIEW_INVALID')

    policy, snapshot = context['policy'], context['snapshot']
    require(policy.admission is Admission.REQUIRE_ACCEPTED)
    validate_document('coding-standards-snapshot', snapshot)
    standard = inspect_blob(policy.standard.path, '100644', policy.standard.raw)
    require(standard == policy.standard)
    for key in ('default_branch_ref', 'default_branch_commit', 'config_sha256',
                'workflow_sha256', 'policy_sha256', 'project_instructions_sha256', 'blob_oid'):
        require(snapshot[key] == getattr(policy, key))
    for key in ('path', 'content_sha256', 'byte_count', 'word_count'):
        require(snapshot[key] == getattr(standard, key))
    for field in ('config', 'workflow', 'project_instructions'):
        raw, digest = getattr(policy, field + '_raw'), getattr(policy, field + '_sha256')
        require((raw is None and digest is None and field == 'project_instructions')
                or (type(raw) is bytes and sha256(raw) == digest))
    accepted = load_yaml(policy.config_raw)
    require(policy.policy_sha256 == fingerprint('policy', {
        'config': accepted, 'workflow': load_yaml(policy.workflow_raw)}))
    require(snapshot['project_id'] == binding['project_id'] == accepted['project']['id'])
    require(snapshot['repository_id'] == binding['repository_id'] == accepted['github']['repository_id'])
    require(snapshot['policy_sha256'] == binding['policy_hash'])
    limits = context['limits']
    for key, ceiling in (('max_bytes', 32768), ('max_words', 4000), ('max_path_chars', 512)):
        require(type(limits[key]) is int and 1 <= limits[key] <= ceiling)
    require(standard.byte_count <= limits['max_bytes'] and standard.word_count <= limits['max_words'])
    require(len(standard.path) <= limits['max_path_chars'])
    require(isinstance(paths, (list, tuple, set)) and len(paths) == len(set(paths)))
    for path in paths:
        require(bool(relative_parts(path)) and len(path) <= limits['max_path_chars'])

    enrollment = context['lint_enrollment']
    require(isinstance(enrollment, dict) and set(enrollment) == {'commands', 'dependencies'})
    require(len(canonical(enrollment)) <= MAX_RECORD_BYTES)
    require(fingerprint('coding-standards-lint', enrollment) == snapshot['lint_declarations_sha256'])
    require(isinstance(enrollment['dependencies'], dict))
    for path, digest in enrollment['dependencies'].items():
        require(bool(relative_parts(path)) and len(path) <= limits['max_path_chars'])
        require(isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest) is not None)
    require(isinstance(enrollment['commands'], list) and len(enrollment['commands']) <= 32)
    commands = {}
    for command in enrollment['commands']:
        require(isinstance(command, dict) and set(command) == {
            'command_index', 'command_sha256', 'covered_paths'})
        index = command['command_index']
        require(type(index) is int and 0 <= index <= 255 and index not in commands)
        require(index < len(accepted['validation']['commands']))
        require(command['command_sha256'] == sha256(accepted['validation']['commands'][index].encode('utf-8')))
        covered = command['covered_paths']
        require(isinstance(covered, list) and len(covered) <= 4096 and len(covered) == len(set(covered)))
        for path in covered:
            require(bool(relative_parts(path)) and len(path) <= limits['max_path_chars'])
        commands[index] = command

    record = context['records'][run_id]
    read, report = record['read'], record['report']
    validate_document('coding-standards-read', read)
    validate_document('coding-standards-report', report)
    require(role in ('worker', 'amendment', 'critic', 'specialist'))
    phase = 'BEFORE_WRITE' if role in ('worker', 'amendment') else 'BEFORE_REVIEW'
    require(read['role'] == role and read['phase'] == report['read_phase'] == phase)
    require(read['run_id'] == run_id and read['binding'] == binding)
    require(timestamp(read['delivered_at']) <= timestamp(read['acknowledged_at'])
            <= timestamp(read['created_at']))
    require(read['snapshot_sha256'] == report['snapshot_sha256'] == fingerprint('coding-standards', snapshot))
    require(read['read_content_sha256'] == report['read_content_sha256'] == sha256(standard.raw))
    require('urn:awf:coding-standards-read:' + sha256(canonical(read)) in report['read_evidence'])
    require(report['status'] != 'UNVERIFIED' and set(report['assessed_paths']) == set(paths))
    require(report['status'] != 'NOT_APPLICABLE' or not paths)
    finding_ids = {finding['id'] for finding in findings}
    for deviation in report['deviations']:
        require(deviation['path'] in paths)
        require(deviation['finding_id'] is None or deviation['finding_id'] in finding_ids)
    lint = {item['command_index']: item for item in report['lint']}
    require(len(lint) == len(report['lint']) and set(lint) == set(commands))
    for index, command in commands.items():
        item = lint[index]
        expected = set(command['covered_paths']) & set(paths)
        require(item['command_sha256'] == command['command_sha256'])
        require(set(item['covered_paths']) == expected)
        require(item['status'] == 'PASS' or (not expected and item['status'] == 'NOT_APPLICABLE'))


def validate_batch_candidate(generation, candidate, config):
    """Bind a batch to the reviewed provider and frozen construction target.

    The generation is construction evidence, never publication or merge authority.
    Runtime observers, rather than candidate records, supply live truth.
    """
    from .merge_train import _validate_generation, _require, _sha, _positive
    _validate_generation(generation)
    _require(isinstance(candidate, dict), "Batch candidate must be an object")
    identity = generation["provider_identity"]
    for key in ("host", "repository", "repository_id"):
        _require(candidate.get(key) == identity[key] == config["github"].get(key),
                 f"Batch candidate {key} differs from reviewed provider identity")
    _positive(candidate.get("pr_number"), "batch PR number")
    _require(candidate["pr_number"] not in {s["pr_number"] for s in generation["sources"]},
             "Batch PR cannot be a constituent source PR")
    for key in ("head_sha", "head_tree_sha", "target_base_sha"):
        _sha(candidate.get(key), f"batch {key}")
    _require(candidate.get("target_base_branch") == generation["target_branch"]
             == config["github"].get("base_branch")
             and candidate["target_base_sha"] == generation["target_sha"],
             "Batch candidate differs from the frozen target")


def evaluate_batch_final_gate(config, workflow, bundle, contracts, now, *,
                              generation, observer_id, observer_registry,
                              posting_collector_registry=None, repository=None,
                              accepted_policy_root=None, standards_context=None):
    """Layer full-batch CI observation over the unchanged normal final gate.

    This library-only record introduces no schema, provider mutation or permit.
    The host supplies the registered observer and the protected frozen review
    submission. Normal findings, provenance and review barriers remain mandatory.
    """
    from .merge_train import _registered_observation, _require
    validate_batch_candidate(generation, bundle["candidate"], config)
    final_gate = require_current_admission(None, None, effect=lambda: evaluate(config, workflow, bundle, contracts, now,
                          posting_collector_registry=posting_collector_registry,
                          repository=repository, accepted_policy_root=accepted_policy_root,
                          standards_context=standards_context))
    _require(final_gate["conclusion"] == "READY_FOR_OWNER_AUTHORIZATION",
             "Batch requires a passing normal final gate")
    _require(all(check.get("tested_commit_sha") == bundle["candidate"]["head_sha"]
                 for check in bundle["ci"]["checks"]),
             "Every batch CI check must test the exact batch head")
    request = {
        "operation": "BATCH_FINAL_GATE",
        "provider_identity": deepcopy(generation["provider_identity"]),
        "generation_id": generation["generation_id"],
        "candidate": deepcopy(bundle["candidate"]),
        "configuration_sha256": fingerprint("batch_configuration", config),
        "gate_sha256": fingerprint("gate", final_gate),
        "review_submission_sha256": fingerprint("batch_reviews", final_gate["review_submission"]),
        "ci_sha256": fingerprint("batch_ci", bundle["ci"]),
    }
    result, _, observation = _registered_observation(
        observer_registry, observer_id, request, now=now,
        max_age_seconds=config["validation"]["max_evidence_age_seconds"])
    expected = {key: deepcopy(request[key]) for key in (
        "candidate", "generation_id", "gate_sha256", "review_submission_sha256", "ci_sha256")}
    expected["ci_scope"] = "FULL"
    _require(result == expected, "Batch gate requires full exact-head CI and frozen reviews")
    record = {
        "format": "awf-batch-final-gate-1", "generation_id": generation["generation_id"],
        "final_gate": final_gate, "request": request, "observation": observation,
        "observer_id": observer_id, "conclusion": "READY_FOR_OWNER_AUTHORIZATION",
        "execution_authority": False,
    }
    record["batch_gate_id"] = fingerprint("batch_final_gate", record)
    return record


def validate_batch_final_gate(record, generation, candidate, config, contracts,
                              observer_registry, *, now, reference_reader=None):
    """Recheck retained normal-gate bytes and registered full-batch observation."""
    from .merge_train import _require, _validate_registered_observation
    from .review_completion import validate_ready_gate_completion
    validate_batch_candidate(generation, candidate, config)
    fields = {"format", "generation_id", "final_gate", "request", "observation",
              "observer_id", "conclusion", "execution_authority", "batch_gate_id"}
    _require(isinstance(record, dict) and set(record) == fields,
             "Batch final gate has an invalid shape")
    _require(record["format"] == "awf-batch-final-gate-1"
             and record["generation_id"] == generation["generation_id"]
             and record["execution_authority"] is False
             and record["conclusion"] == "READY_FOR_OWNER_AUTHORIZATION"
             and record["batch_gate_id"] == fingerprint("batch_final_gate", {
                 k: v for k, v in record.items() if k != "batch_gate_id"}),
             "Batch gate identity or authority differs")
    gate = record["final_gate"]
    contracts.validate("final-gate", gate)
    validate_ready_gate_completion(gate, reference_reader=reference_reader)
    _require(gate["candidate"] == candidate
             and all(g["result"] in {"PASS", "N_A"} for g in gate["gates"].values()),
             "Batch final gate is failed or belongs to a different candidate")
    _require(timestamp(gate["created_at"]) <= timestamp(now) < timestamp(gate["expires_at"]),
             "Batch final gate is expired or from the future")
    request = record["request"]
    expected = {
        "operation": "BATCH_FINAL_GATE", "provider_identity": generation["provider_identity"],
        "generation_id": generation["generation_id"], "candidate": candidate,
        "configuration_sha256": fingerprint("batch_configuration", config),
        "gate_sha256": fingerprint("gate", gate),
        "review_submission_sha256": fingerprint("batch_reviews", gate["review_submission"]),
        "ci_sha256": request.get("ci_sha256"),
    }
    _require(request == expected and isinstance(request["ci_sha256"], str)
             and re.fullmatch(r"[0-9a-f]{64}", request["ci_sha256"]),
             "Batch final gate request binding differs")
    registration = observer_registry.get(record["observer_id"], {})
    result, _ = _validate_registered_observation(
        registration, record["observer_id"], request, record["observation"], now=now,
        max_age_seconds=config["validation"]["max_evidence_age_seconds"])
    expected_result = {k: request[k] for k in (
        "candidate", "generation_id", "gate_sha256", "review_submission_sha256", "ci_sha256")}
    _require(result == dict(expected_result, ci_scope="FULL"),
             "Batch gate observation is not full exact-batch evidence")
    return record["batch_gate_id"]


def decode_base64_bytes(value, field):
    """Decode one canonical base64 envelope without changing the bound bytes."""
    if (not isinstance(value, dict) or set(value) != {"encoding", "data"}
            or value.get("encoding") != "base64" or not isinstance(value.get("data"), str)):
        raise ValidationError(f"{field} must be an exact base64 envelope")
    encoded = value["data"]
    try:
        raw = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (UnicodeError, ValueError, binascii.Error) as exc:
        raise ValidationError(f"{field} is not strict base64") from exc
    if base64.b64encode(raw).decode("ascii") != encoded:
        raise ValidationError(f"{field} is not canonical base64")
    return raw


def owner_approval_evidence_matches(owner, terminal_verdict, candidate):
    """Require the owner record to carry the terminal registered GitHub approval."""
    if not isinstance(owner, dict) or not isinstance(terminal_verdict, dict):
        return False
    observation = owner.get("posting_observation")
    if observation != terminal_verdict.get("posting_observation"):
        return False
    try:
        raw = decode_base64_bytes(
            observation.get("provider_response_bytes"), "provider_response_bytes"
        )
        provider = loads(raw.decode("utf-8"))
    except (AttributeError, UnicodeError, ValidationError):
        return False
    if canonical(provider) != raw:
        return False
    approval = provider.get("owner_approval") if isinstance(provider, dict) else None
    if (not isinstance(approval, dict)
            or set(approval) != {
                "id", "html_url", "state", "commit_id", "user", "candidate"
            }
            or type(approval.get("id")) is not int or approval["id"] <= 0
            or approval.get("state") != "APPROVED"
            or approval.get("commit_id") != candidate.get("head_sha")
            or approval.get("user") != {"id": owner.get("owner_id")}
            or approval.get("candidate") != owner.get("candidate_binding")):
        return False
    prefix = (
        f"{candidate.get('host')}/{candidate.get('repository')}/pull/"
        f"{candidate.get('pr_number')}"
    )
    expected_url = f"{prefix}#pullrequestreview-{approval['id']}"
    return (approval.get("html_url") == expected_url
            and owner.get("pr_comment_url") == expected_url)


def owner_review_registry_uri(owner):
    """Return the stable registry identity for one exact owner-review record."""
    record_id = owner.get("record_id") if isinstance(owner, dict) else None
    if not isinstance(record_id, str) or not record_id:
        raise ValidationError("Owner review needs a record_id before registration")
    return f"urn:awf:owner-review:{record_id}"


def owner_review_record_sha256(owner):
    """Content address the complete canonical owner-review record."""
    if not isinstance(owner, dict):
        raise ValidationError("Owner review must be an object")
    return sha256(canonical(owner))


def resource_overlaps(runs, limits):
    """Concurrent COMPLETE runs from different contexts exceeding a named resource's slots.

    Undeclared resources are treated as one exclusive slot. Records within one
    bundle share a ticket binding; cross-ticket overlap is the broker's ledger.
    """
    held = []
    for run in runs:
        for item in run.get("resources_held", []):
            held.append((item["name"], timestamp(item["from"]), timestamp(item["until"]), item["slots"], run["record_id"], run["context_id"]))
    overlaps = []
    for index, first in enumerate(held):
        for second in held[index + 1:]:
            if first[0] != second[0] or first[5] == second[5] or not (first[1] < second[2] and second[1] < first[2]):
                continue
            if first[3] + second[3] > limits.get(first[0], 1):
                overlaps.append((first[0], first[4], second[4]))
    return overlaps


def local_ci_parity(config, contract, worker, ci):
    """Each required check's executed count equals its matching local command's count,
    or the contract declares the platform distinction with a regression test."""
    distinction = contract["validation"].get("platform_distinction")
    if distinction is not None:
        return True, [f"declared platform distinction: {distinction['reason']} (regression test {distinction['regression_test_id']})"]
    local = {command["command"]: command["tests_executed"] for command in worker["validation"]}
    mismatches = []
    checks = {check["name"]: check for check in ci["checks"]}
    for index, required in enumerate(config["validation"]["required_ci_checks"]):
        check = checks.get(required["name"])
        if check is None:
            mismatches.append(f"{required['name']}: no CI evidence")
            continue
        # The matching command: an explicit local_command, else the contract's command at the same index, else its first.
        commands = contract["validation"]["commands"]
        command = required.get("local_command") or (commands[index] if index < len(commands) else commands[0])
        if command not in local:
            mismatches.append(f"{required['name']}: local command {command!r} has no validation entry")
        elif check["tests_executed"] != local[command]:
            mismatches.append(f"{required['name']}: CI executed {check['tests_executed']} tests, local {command!r} executed {local[command]}")
    return not mismatches, mismatches


def candidate_workflow_blob_sha(repository, integration_tree_sha, workflow_path):
    """Resolve one regular file blob from the recorded candidate tree.

    The PR manifest deliberately contains only changed files, so it cannot
    establish an unchanged workflow's content.  Resolve the path from the
    integration tree itself with read-only Git plumbing.  Any missing object,
    malformed output, non-blob entry, or unsafe path returns no evidence.
    """
    if not valid_workflow_blob_sha(integration_tree_sha):
        return None
    try:
        safe_path(workflow_path)
        raw = require_current_admission(None, AdmissionDriver(repository, {}), effect=lambda: git(repository, "ls-tree", "-z", "--full-tree",
                  integration_tree_sha, "--", workflow_path, binary=True))
    except (OSError, TypeError, UnicodeError, ValueError, ValidationError):
        return None
    records = raw.split(b"\0")
    if len(records) != 2 or records[1] or b"\t" not in records[0]:
        return None
    metadata, raw_path = records[0].split(b"\t", 1)
    try:
        mode, kind, blob_sha = metadata.decode("ascii").split(" ")
        path = raw_path.decode("utf-8")
    except (UnicodeError, ValueError):
        return None
    if (mode not in {"100644", "100755"} or kind != "blob"
            or path != workflow_path or not valid_workflow_blob_sha(blob_sha)):
        return None
    return blob_sha


def ci_workflow_provenance_matches(required, observed, candidate_blob_sha):
    """Match one CI check to a reviewed commit or workflow-content pin.

    A present ``workflow_blob_sha`` selects content-bound mode.  The PR file
    is resolved independently from the recorded candidate integration tree and
    compared directly with the reviewed object.  Because Git blob IDs depend
    only on file bytes, merge commit identity is irrelevant.  Missing or
    malformed tree evidence and content pins never fall back to the legacy
    commit pin.
    """
    if any(observed.get(key) != required.get(key)
           for key in ("name", "app_id", "workflow_path")):
        return False
    if "workflow_blob_sha" not in required:
        workflow_sha = required.get("workflow_sha")
        return (valid_workflow_blob_sha(workflow_sha)
                and observed.get("workflow_sha") == workflow_sha)
    workflow_blob_sha = required.get("workflow_blob_sha")
    if not valid_workflow_blob_sha(workflow_blob_sha):
        return False
    return (valid_workflow_blob_sha(candidate_blob_sha)
            and candidate_blob_sha == workflow_blob_sha)


def verified_owner_records(config, contracts, bundle, binding, runs, excluded_contexts,
                           excluded_producers, now, *, assignment_record=None,
                           accepted_policy_root=None):
    """Validate owner dispositions before any of them can change a gate."""
    from .authorization import (verify_owner_record, _authorization_owner_policy,
                                _recheck_authorization_policy)
    legacy_unsigned = (isinstance(bundle, dict) and not bundle.get("finding_dispositions")
                       and bundle.get("cap_disposition") is None)
    policy = (_authorization_owner_policy(config, accepted_policy_root, identity_optional=True,
                                          legacy_unsigned=legacy_unsigned)
              if accepted_policy_root is not None else {})
    head = bundle["candidate"]["head_sha"]
    dispositions, comments, request_ids, review_records = [], set(), set(), []
    records = [("finding-disposition", r) for r in bundle.get("finding_dispositions", [])]
    cap = bundle.get("cap_disposition")
    if cap is not None:
        records.append(("review-cap-disposition", cap))
    for schema, record in records:
        verify_owner_record(record, schema, config, contracts, now, head_sha=head, binding=binding,
                            runs=runs, excluded_contexts=excluded_contexts,
                            excluded_producers=excluded_producers,
                            allow_historical_finding=True,
                            accepted_policy_root=accepted_policy_root)
        if schema == "review-cap-disposition" and record["record_id"] != cap_disposition_record_id(record):
            raise ValidationError(
                "Review cap disposition record ID does not authenticate its critic artifact and verdict binding")
        comment = record["owner_source"]["comment_id"]
        if comment in comments:
            raise ValidationError(f"{schema}: owner comment {comment} already signs another record")
        comments.add(comment)
        request_id = record["authorization_request_id"]
        if request_id in request_ids:
            raise ValidationError(
                f"{schema}: authorization request {request_id} already signs another record"
            )
        request_ids.add(request_id)
        review_records.append((schema, record))
        if schema == "finding-disposition":
            dispositions.append(record)
    if cap is not None:
        if assignment_record is None:
            raise ValidationError(
                "Review cap disposition requires a verified per-ticket intake assignment")
        from .review_tiers import round_cap
        limit = round_cap(assignment_record["tier"],
                          assignment_record=assignment_record)
        if cap["cycles"] < limit:
            raise ValidationError(f"Cap disposition at cycles {cap['cycles']} precedes the cap ({limit}); present REVIEW_CAP_REACHED first")
        if cap["cap_extensions"] > config["execution"].get("max_cap_extensions", 2):
            raise ValidationError("Cap disposition records more extensions than $.execution.max_cap_extensions allows")
    verdicts = bundle.get("review_verdicts", [])
    for schema, record in review_records:
        if schema == "finding-disposition" and record.get("decision") in {
                "ACCEPT_RISK", "NOT_A_DEFECT"}:
            finding = next((item for item in bundle["critic"]["findings"]
                            if item["id"] == record.get("finding_id")), None)
            if finding is not None and is_boundary(finding):
                raise ValidationError(
                    f"Finding {finding['id']} is a mandatory boundary and cannot be dispositioned"
                )
        if schema == "finding-disposition" and record.get("head_sha") != head:
            # Historical finding dispositions are verified above, then voided by
            # HEAD_CHANGED semantics; they are not consumed for this candidate.
            continue
        if schema == "review-cap-disposition":
            matching_verdicts = [
                verdict for verdict in verdicts
                if verdict.get("record_id") == record.get("review_verdict_record_id")
            ]
        else:
            matching_verdicts = [
                verdict for verdict in verdicts
                if verdict.get("binding") == record.get("binding")
                and verdict.get("head_sha") == record.get("head_sha")
            ]
            if matching_verdicts:
                terminal_round = max(verdict.get("round", 0) for verdict in matching_verdicts)
                matching_verdicts = [
                    verdict for verdict in matching_verdicts
                    if verdict.get("round") == terminal_round
                ]
        if len(matching_verdicts) != 1:
            raise ValidationError(
                f"{schema}: disposition must select exactly one retained AWF review-verdict"
            )
        verify_disposition_review_binding(
            record, schema, matching_verdicts[0], contracts, record.get("head_sha", head),
            expected_binding=binding, config=config,
            assignment_record=assignment_record,
            expected_policy_hash=binding["policy_hash"],
            expected_ticket_key=bundle["contract"]["ticket"],
            candidate=bundle["candidate"],
        )
    if accepted_policy_root is not None:
        _recheck_authorization_policy(config, accepted_policy_root, policy, identity_optional=True,
                                      legacy_unsigned=legacy_unsigned)
    return dispositions, cap


def expected_binding(config, workflow, bundle):
    from .policy import policy_hash
    return {"project_id": config["project"]["id"], "repository_id": config["github"]["repository_id"],
            "issue_id": bundle["snapshot"]["issue_id"], "requirements_hash": fingerprint("requirements", bundle["snapshot"]),
            "contract_hash": fingerprint("contract", bundle["contract"]), "policy_hash": policy_hash(config, workflow),
            "candidate_id": candidate_id(bundle["candidate"])}


def publication_receipt_consistent(publication):
    """Validate semantic counts and PASS/BLOCKED classification, beyond JSON shape."""
    findings = publication["findings"]
    blocking = sum(item["classification"] == "BLOCKING" for item in findings)
    pre_existing = sum(item["classification"] == "PRE_EXISTING" for item in findings)
    blocked = bool(blocking or publication["unscanned"])
    return (publication["total_findings"] == len(findings)
            and publication["blocking_findings"] == blocking
            and publication["pre_existing_findings"] == pre_existing
            and publication["total_findings"] == blocking + pre_existing
            and publication["unscanned_count"] == len(publication["unscanned"])
            and publication["status"] == ("BLOCKED" if blocked else "PASS"))


def critic_artifact_receipt_sha256(verdict):
    """Legacy helper retained for migration diagnostics, never gate trust."""
    receipt = verdict["critic_review"]
    return fingerprint("critic-review-artifact-receipt", {
        "record_id": receipt["record_id"], "run_id": verdict["run_id"],
        "producer_id": verdict["producer_id"], "binding": verdict["binding"],
        "created_at": verdict["created_at"], "round": verdict["round"],
        "head_sha": verdict["head_sha"], "verdict": receipt["verdict"],
        "findings_sha256": receipt["findings_sha256"],
    })


def review_verdict_json(verdict):
    """Canonical retained verdict bytes; provider observation is separate."""
    return canonical({key: value for key, value in verdict.items()
                      if key != "posting_observation"}).decode("utf-8")


def verify_disposition_review_binding(
        record, schema, verdict, contracts, head_sha, *, expected_binding=None,
        config=None, assignment_record=None, expected_policy_hash=None,
        expected_ticket_key=None, candidate=None):
    """Bind a critic-driven owner disposition to one native review verdict."""
    if schema not in {"finding-disposition", "review-cap-disposition"}:
        raise ValidationError("This owner disposition type is not driven by a critic verdict")
    contracts.validate("review-verdict", verdict)
    if (not isinstance(expected_binding, dict)
            or not isinstance(config, dict)
            or not isinstance(assignment_record, dict)
            or not isinstance(expected_policy_hash, str)
            or not isinstance(expected_ticket_key, str)
            or not isinstance(candidate, dict)):
        raise ValidationError(
            "Disposition review verification requires trusted candidate context, "
            "configuration, assignment, and policy"
        )
    binding = verdict.get("binding")
    if record.get("binding") != binding or binding != expected_binding:
        raise ValidationError(
            "Disposition and review verdict must bind the same candidate context"
        )
    try:
        from .canonical import candidate_id
        trusted_identity = {
            "project_id": config["project"]["id"],
            "repository_id": config["github"]["repository_id"],
            "issue_id": expected_binding["issue_id"],
            "policy_hash": expected_policy_hash,
            "candidate_id": candidate_id(candidate),
        }
        trusted_candidate_binding = {
            "repository_id": config["github"]["repository_id"],
            "pr_number": candidate["pr_number"],
            "base_sha": candidate["target_base_sha"],
            "head_sha": candidate["head_sha"],
        }
    except (KeyError, TypeError) as exc:
        raise ValidationError(
            "Disposition trusted configuration or assignment identity is incomplete"
        ) from exc
    if (assignment_record.get("ticket_key") != expected_ticket_key
            or expected_binding.get("candidate_id") != trusted_identity["candidate_id"]
            or candidate.get("repository_id") != trusted_identity["repository_id"]
            or any(binding.get(field) != value
                   for field, value in trusted_identity.items())):
        raise ValidationError(
            "Disposition review verdict project, ticket, repository, policy, or "
            "candidate identity differs from the trusted selected context"
        )
    artifact = verdict.get("critic_artifact_binding")
    candidate_binding = verdict.get("candidate_binding")
    critic_review = verdict.get("critic_review")
    if (any(field not in verdict
            for field in ("owner_review", "head_sha", "run_id", "round", "verdict"))
            or not isinstance(artifact, dict)
            or not isinstance(candidate_binding, dict)
            or not isinstance(critic_review, dict)
            or any(field not in artifact
                   for field in ("critic_run_id", "result_sha256", "head_sha", "round"))
            or any(field not in candidate_binding
                   for field in ("repository_id", "pr_number", "base_sha", "head_sha"))
            or any(field not in critic_review
                   for field in ("record_id", "run_id", "round", "head_sha",
                                 "verdict", "findings_sha256"))):
        raise ValidationError(
            "Disposition review-verdict is missing candidate_binding or critic_review fields"
        )
    review_tuple_consistent = not (
            verdict["owner_review"] is not False
            or verdict["head_sha"] != head_sha
            or artifact["critic_run_id"] != verdict["run_id"]
            or artifact["head_sha"] != verdict["head_sha"]
            or artifact["round"] != verdict["round"]
            or candidate_binding != trusted_candidate_binding
            or verdict["head_sha"] != trusted_candidate_binding["head_sha"]
            or critic_review["run_id"] != verdict["run_id"]
            or critic_review["head_sha"] != verdict["head_sha"]
            or critic_review["round"] != verdict["round"])
    if not review_tuple_consistent:
        raise ValidationError(
            "Disposition requires the exact AWF review-verdict for the exact candidate "
            "head; candidate_binding and critic_review must match the top-level "
            "verdict/artifact head, run, and round"
        )
    if schema == "review-cap-disposition":
        from .authorization import cap_disposition_record_id
        expected_sha256 = sha256(review_verdict_json(verdict).encode("utf-8"))
        if (record.get("critic_artifact_binding") != artifact
                or record.get("review_verdict_record_id") != verdict["record_id"]
                or record.get("review_verdict_sha256") != expected_sha256
                or record.get("record_id") != cap_disposition_record_id(record)):
            raise ValidationError(
                "Review cap disposition does not bind the exact AWF review-verdict and critic artifact"
            )
    return {
        "review_verdict_record_id": verdict["record_id"],
        "review_verdict_sha256": sha256(review_verdict_json(verdict).encode("utf-8")),
        "critic_artifact_binding": artifact,
        "head_sha": head_sha,
        "execution_authority": False,
    }


def posting_collector_receipt_sha256(observation, observation_binding_sha256, registration):
    """Digest provider bytes and the complete runtime-owned posting binding."""
    payload = {
        "collector_id": observation["producer_id"],
        "collector_run_id": observation["run_id"],
        "provider_kind": registration["provider_kind"],
        "implementation_sha256": registration["implementation_sha256"],
        "release_sha256": registration["release_sha256"],
        "repository_id": observation["repository_id"],
        "pr_number": observation["pr_number"],
        "provider_response_sha256": observation["provider_response_sha256"],
        "posting_binding_sha256": observation_binding_sha256,
        "critic_artifact_binding": observation["critic_artifact_binding"],
        "review_verdict_record_id": observation["review_verdict_record_id"],
        "review_verdict_sha256": observation["review_verdict_sha256"],
        "comment_id": observation["comment_id"],
        "comment_url": observation["comment_url"],
        "comment_sha256": observation["comment_sha256"],
        "body_link": observation["body_link"],
        "body_sha256": observation["body_sha256"],
        "observed_at": observation["observed_at"],
    }
    return fingerprint("production-posting-collector-receipt", payload)


def overcap_approval_collector_receipt_sha256(observation, observation_binding_sha256,
                                              registration):
    """Bind one fetched owner comment and the runtime-observed round start."""
    payload = {
        "collector_id": observation["producer_id"],
        "collector_run_id": observation["run_id"],
        "provider_kind": registration["provider_kind"],
        "implementation_sha256": registration["implementation_sha256"],
        "release_sha256": registration["release_sha256"],
        "repository_id": observation["repository_id"],
        "pr_number": observation["pr_number"],
        "provider_response_sha256": observation["provider_response_sha256"],
        "observation_binding_sha256": observation_binding_sha256,
        "comment_id": observation["comment_id"],
        "comment_url": observation["comment_url"],
        "actor_id": observation["actor_id"],
        "created_at": observation["created_at"],
        "updated_at": observation["updated_at"],
        "body_sha256": sha256(observation["raw_body"].encode("utf-8")),
        "round_started_at": observation["round_started_at"],
        "observed_at": observation["observed_at"],
    }
    return fingerprint("overcap-approval-collector-receipt", payload)


def verified_overcap_approvals(config, approvals, candidate, runs,
                               trusted_posting_collectors, *, accepted_policy_root=None):
    """Authenticate approval fields and admission time through a registered collector."""
    from .authorization import (_authorization_owner_policy, _retained_authorization_policy,
                                _recheck_authorization_policy)
    from .shared_owner_policy import configured_shared_owner_actor_id
    from .shared_owner_policy import (_detach_legacy_record, _distinct_legacy_signer,
                                      _legacy_owner_overlap, _require_detached_unchanged)
    # Only the well-formed default-off overlap is detached: every signer is
    # checked, authenticated and returned from bytes a policy read cannot
    # replace. Other modes keep the caller's records and validation order.
    supplied, approvals = approvals, _detach_legacy_record(config, approvals)
    legacy_signer = None
    if (_legacy_owner_overlap(config) and isinstance(approvals, (list, tuple)) and approvals
            and all(isinstance(approval, dict)
                    and _distinct_legacy_signer(config, approval.get("actor_id"))
                    for approval in approvals)):
        legacy_signer = approvals[0]["actor_id"]
    # Legacy profile-only observations remain ordinary offline evidence. They
    # cannot enable an opt-out; configured numeric overlap still uses the
    # unchanged public separation validator through authorization's path.
    profile_only = (accepted_policy_root is None
                    and config.get("github", {}).get("expected_actor_id") is None)
    if profile_only:
        configured_shared_owner_actor_id(config)
    policy = (_authorization_owner_policy(config, accepted_policy_root, identity_optional=True,
                                          legacy_signer=legacy_signer,
                                          legacy_unsigned=not approvals)
              if not profile_only and (approvals or accepted_policy_root is not None) else {})
    configured_collectors = set(config["merge_gate"].get(
        "production_posting_collector_ids", []))
    verified = []
    for approval in approvals:
        _retained_authorization_policy(approval, policy, approval.get("actor_id"))
        if (type(approval.get("actor_id")) is not int
                or approval["actor_id"] not in config["merge_gate"]["trusted_owner_ids"]):
            raise ValidationError(
                "Tier 3 over-cap approval lacks a matching authenticated provider observation")
        run = runs.get(approval.get("run_id"))
        registration = trusted_posting_collectors.get(approval.get("producer_id"))
        registration_shape_ok = (isinstance(registration, dict)
            and set(registration) == {"provider_kind", "implementation_sha256",
                                      "release_sha256", "repository_ids", "receipts"}
            and registration.get("provider_kind") == approval.get("provider_kind")
            and re.fullmatch(r"[0-9a-f]{64}", registration.get("implementation_sha256", ""))
            and re.fullmatch(r"[0-9a-f]{64}", registration.get("release_sha256", ""))
            and candidate["repository_id"] in registration.get("repository_ids", [])
            and isinstance(registration.get("receipts"), dict))
        try:
            provider_bytes = decode_base64_bytes(
                approval.get("provider_response_bytes"), "provider_response_bytes")
            provider = loads(provider_bytes.decode("utf-8"))
            timestamp(approval.get("observed_at"))
            timestamp(approval.get("round_started_at"))
        except (UnicodeError, ValidationError):
            provider = None
            provider_bytes = b""
        basis = dict(approval)
        basis["collector_receipt_sha256"] = "0" * 64
        binding_sha256 = sha256(canonical(basis))
        expected_receipt = (overcap_approval_collector_receipt_sha256(
            approval, binding_sha256, registration)
            if registration_shape_ok else None)
        expected_url = (
            f"{candidate['host']}/{candidate['repository']}/pull/"
            f"{candidate['pr_number']}#issuecomment-{approval.get('comment_id')}"
        )
        expected_provider = {
            "id": approval.get("comment_id"),
            "html_url": expected_url,
            "user": {"id": approval.get("actor_id")},
            "created_at": approval.get("created_at"),
            "updated_at": approval.get("updated_at"),
            "body": approval.get("raw_body"),
            "head_sha": candidate["head_sha"],
        }
        if (approval.get("source") != "host_observation"
                or run is None or run.get("role") != "collector"
                or run.get("producer_id") != approval.get("producer_id")
                or run.get("created_at") != approval.get("observed_at")
                or not registration_shape_ok
                or (configured_collectors
                    and approval.get("producer_id") not in configured_collectors)
                or registration["receipts"].get(approval.get("run_id")) != expected_receipt
                or approval.get("collector_receipt_sha256") != expected_receipt
                or approval.get("repository_id") != candidate["repository_id"]
                or approval.get("pr_number") != candidate["pr_number"]
                or approval.get("comment_url") != expected_url
                or approval.get("provider_response_sha256") != sha256(provider_bytes)
                or provider is None or canonical(provider) != provider_bytes
                or provider != expected_provider):
            raise ValidationError(
                "Tier 3 over-cap approval lacks a matching authenticated provider observation"
            )
        verified.append(approval)
    if profile_only:
        configured_shared_owner_actor_id(config)
        if config.get("github", {}).get("expected_actor_id") is not None:
            _authorization_owner_policy(config, None)
    elif approvals or accepted_policy_root is not None:
        _recheck_authorization_policy(config, accepted_policy_root, policy, identity_optional=True,
                                      legacy_signer=legacy_signer,
                                      legacy_unsigned=not approvals)
        _require_detached_unchanged(supplied, approvals)
    return verified


def review_round_receipt_sha256(receipt):
    """Hash the exact canonical retained round receipt bytes."""
    return sha256(canonical(receipt))


def cap_disposition_record_id(record):
    """Content-address cap binding fields through the signed owner record ID."""
    from .authorization import cap_disposition_record_id as authorization_record_id
    return authorization_record_id(record)


def evaluate(config, workflow, bundle, contracts, now, *, posting_collector_registry=None,
             repository=None, accepted_policy_root=None, standards_context=None):
    # Production intentionally has no built-in collector registration.  Only a
    # runtime adapter may pass a registry.  Configuration and environment data
    # can narrow that registry but can never create membership.
    trusted_posting_collectors = posting_collector_registry or {}
    # A rootless queue evaluation scopes its registered accepted-policy
    # observation in provenance. Never substitute the installed library root
    # (the later commit-provenance fallback) for owner identity.
    round_policy_root = accepted_policy_root or repository
    standards_context = final_gate_standards_context(config, round_policy_root, standards_context)
    validate_config(config, workflow, contracts, accepted_policy_root=accepted_policy_root)
    from .authorization import (_authorization_owner_policy, _retained_authorization_policy,
                                _recheck_authorization_policy)
    policy = (_authorization_owner_policy(config, accepted_policy_root, identity_optional=True)
              if accepted_policy_root is not None else {})
    # A rootless evaluation still names its host repository; it can only refuse.
    from .shared_owner_policy import _refuse_hidden_opt_out
    if accepted_policy_root is None:
        _refuse_hidden_opt_out(config, repository)
    if config["jira"].get("enabled", True) is False:
        raise ValidationError("Jira is disabled; this Jira evidence evaluator requires Jira scope. Continue provisional local planning through the native host.")
    if not config["merge_gate"]["trusted_owner_ids"]:
        raise ValidationError("$.merge_gate.trusted_owner_ids: configure actual trusted owner IDs before merge authorization")
    reject_git_sha_candidate_ids(bundle)
    contracts.validate("evidence-bundle", bundle)
    from .review_completion import validate_gate_submission
    review_submission = validate_gate_submission(
        bundle["review_submission"], bundle["candidate"], bundle["contract"],
        bundle["critic"], bundle["specialists"])
    timestamp(now)
    binding = expected_binding(config, workflow, bundle)
    candidate, contract, snapshot = bundle["candidate"], bundle["contract"], bundle["snapshot"]
    from .review_tiers import runtime_assignment
    assignment_record = runtime_assignment(config, ticket_key=contract["ticket"])
    for name, expected in [("host", config["github"]["host"]), ("repository_id", config["github"]["repository_id"]),
                           ("repository", config["github"]["repository"]), ("target_base_branch", config["github"]["base_branch"]),
                           ("merge_method", config["github"]["merge_method"])]:
        if candidate[name] != expected:
            raise ValidationError(f"Candidate {name} does not match trusted project policy")
    for name in ["project_id", "repository_id", "issue_id", "requirements_hash", "policy_hash"]:
        if contract[name] != binding[name]:
            raise ValidationError(f"Contract binding mismatch: {name}")
    if contract["target_base_branch"] != candidate["target_base_branch"]:
        raise ValidationError("Contract targets a different branch")
    if contract["acceptance_criteria"] != snapshot["acceptance_criteria"] or contract["dependencies"] != snapshot["dependencies"]:
        raise ValidationError("Contract omitted or altered snapshot requirements/dependencies")
    from .jira_lifecycle import owner_closure_required
    if owner_closure_required(config, snapshot) and not contract["owner_closure_required"]:
        raise ValidationError("Snapshot summary/labels match jira.owner_closure_keywords; the contract must set owner_closure_required")
    criteria = unique(contract["acceptance_criteria"], "id", "contract acceptance criterion")
    verdicts = bundle.get("review_verdicts", [])
    terminal_round_hint = max((v["round"] for v in verdicts), default=0)
    historical_review_run_ids = {v["run_id"] for v in verdicts if v["round"] != terminal_round_hint}
    records = ([bundle[k] for k in ["dispatch", "worker", "critic", "ci", "pr"]]
               + bundle["specialists"] + bundle["runs"])
    if bundle.get("owner_review") is not None:
        records.append(bundle["owner_review"])
    records += bundle.get("finding_dispositions", []) + ([bundle["cap_disposition"]] if bundle.get("cap_disposition") else [])
    unique(records, "record_id", "record ID")
    for record in records:
        historical_review_record = (record.get("run_id") in historical_review_run_ids
                                    and record in bundle.get("runs", []))
        historical_finding_record = (
            record in bundle.get("finding_dispositions", [])
            and record.get("head_sha") != candidate["head_sha"]
            and all(record["binding"].get(key) == value
                    for key, value in binding.items() if key != "candidate_id")
        )
        if (not historical_review_record and not historical_finding_record
                and record["binding"] != binding):
            raise ValidationError(f"Cross-record binding mismatch: {record['record_id']}")
        if not historical_review_record and not historical_finding_record:
            fresh(record["created_at"], now, config["validation"]["max_evidence_age_seconds"])
    unique(bundle["runs"], "run_id", "run ID")
    runs = {run["run_id"]: run for run in bundle["runs"]}
    for run in runs.values():
        if not set(run["capabilities"]).issubset(CAPABILITIES[run["role"]]):
            raise ValidationError("Run attestation grants capabilities outside its role")
        if run["status"] != "COMPLETE":
            raise ValidationError("Incomplete run cannot provide gate evidence")
        if run["role"] in config["execution"]["roles"] and run["model"] not in config["execution"]["roles"][run["role"]]["approved_model_ids"]:
            raise ValidationError("Run model not approved for this role")
    for name, role in [("dispatch", "controller"), ("worker", "worker"), ("critic", "critic"), ("ci", "collector"), ("pr", "collector")]:
        record = bundle[name]
        run = runs.get(record["run_id"])
        if not run or run["role"] != role or run["producer_id"] != record["producer_id"]:
            raise ValidationError(f"Unregistered/wrong-role producer for {name}")
        if name in {"ci", "pr"} and record["collector_attestation_id"] != run["record_id"]:
            raise ValidationError("Collector attestation reference mismatch")
    worker_run, critic_run = runs[bundle["worker"]["run_id"]], runs[bundle["critic"]["run_id"]]
    if worker_run["context_id"] == critic_run["context_id"] or worker_run["producer_id"] == critic_run["producer_id"]:
        raise ValidationError("Critic is not independent of implementation")
    dispositions, cap_disposition = verified_owner_records(config, contracts, bundle, binding, runs,
                                                            {worker_run["context_id"], critic_run["context_id"]},
                                                            {worker_run["producer_id"], critic_run["producer_id"]}, now,
                                                            assignment_record=assignment_record,
                                                            accepted_policy_root=accepted_policy_root)
    if bundle["worker"]["dispatch_id"] != bundle["dispatch"]["record_id"]:
        raise ValidationError("Worker result references a different dispatch")
    dispatch = bundle["dispatch"]
    if dispatch["disposition"] != "PERMITTED" or dispatch["collision_check"] != "PASS":
        raise ValidationError("Worker evidence has no permitted, collision-checked dispatch")
    if dispatch["lease"]["required"] and timestamp(dispatch["lease"]["expires_at"]) <= timestamp(dispatch["created_at"]):
        raise ValidationError("Dispatch lease was already expired when dispatch was recorded")
    if config["execution"]["host_broker"]["enabled"] and not dispatch["lease"]["required"]:
        raise ValidationError("Configured host broker requires a dispatch lease")
    if dispatch["contract_id"] != contract["contract_id"] or dispatch["contract_version"] != contract["contract_version"]:
        raise ValidationError("Dispatch references the wrong contract version")
    if sorted(dispatch.get("required_resources", [])) != sorted(contract["validation"].get("required_resources", [])):
        raise ValidationError("Dispatch did not copy the contract's required_resources")
    evidence_ids = unique(bundle["evidence_registry"], "uri", "evidence URI")
    for entry in bundle["evidence_registry"]:
        if timestamp(entry["retained_until"]) <= timestamp(now):
            raise ValidationError("Evidence retention has expired")
    def check_refs(value, field=""):
        if isinstance(value, dict):
            for key, child in value.items():
                check_refs(child, key)
        elif isinstance(value, list):
            if field in {"evidence", "evidence_checked", "attestation_evidence", "trigger_evidence", "resolution_evidence", "collision_evidence"}:
                if not set(value).issubset(evidence_ids):
                    raise ValidationError("Unresolved evidence reference")
            else:
                for child in value:
                    check_refs(child)
    check_refs(records)
    check_refs(bundle["prior_findings"])
    check_refs(contract["dependencies"])
    for name in ["worker", "critic"]:
        if unique(bundle[name]["acceptance_criteria"], "id", name + " acceptance criterion") != criteria:
            raise ValidationError("Acceptance-criterion coverage is incomplete")
    pr, critic, worker, ci = bundle["pr"], bundle["critic"], bundle["worker"], bundle["ci"]
    publication = bundle["publication_scan"]
    file_paths = unique(pr["file_manifest"], "path", "candidate file")
    if len({p.casefold() for p in file_paths}) != len(file_paths):
        raise ValidationError("Candidate contains case-colliding paths")
    for path in file_paths:
        safe_path(path)
    if set(worker["files_changed"]) != file_paths:
        raise ValidationError("Worker changed-file manifest does not match PR")
    standards_records = [('worker', worker), ('critic', critic)] + [
        ('specialist', item) for item in bundle['specialists']]
    for role, record in standards_records:
        require_current_admission(standards_context, None, effect=lambda: validate_standards_review(standards_context, role=role, binding=binding,
                                 run_id=record['run_id'], paths=file_paths,
                                 findings=record.get('findings', ())))
    tier = check_tier_declaration(config, contract, file_paths)
    classification = classify(config, file_paths,
                              risk_flags=[key for key, value in contract.get("risk_flags", {}).items() if value])
    # The declaration check remains authoritative for legacy records; only a
    # separately observed Tier 3 signal can raise the computed classification.
    if classification["tier"] != 3:
        classification["tier"] = tier
    if classification["tier"] != tier:
        raise ValidationError(f"Contract risk_tier {tier} does not match highest observed tier {classification['tier']}")
    declared_classification = contract.get("risk_classification")
    if declared_classification is None:
        raise ValidationError("Contract risk_classification is required for a current contract")
    durable_classification = classification
    bundle_classification = bundle.get("tier_classification")
    if declared_classification != durable_classification:
        raise ValidationError("Contract risk_classification does not match observed paths and risk evidence")
    if bundle_classification != durable_classification:
        raise ValidationError("Evidence bundle tier_classification is missing or stale")
    if assignment_record is not None:
        from .review_tiers import round_cap
        round_cap(tier, assignment_record=assignment_record)
    if not verdicts:
        raise ValidationError("Every consumed review round needs a current posted verdict record")
    overcap_approvals = bundle.get("overcap_approvals", [])
    unique(overcap_approvals, "comment_id", "Tier 3 over-cap approval comment")
    overcap_approvals = verified_overcap_approvals(
        config, overcap_approvals, candidate, runs, trusted_posting_collectors,
        accepted_policy_root=accepted_policy_root)
    unique(verdicts, "round", "review verdict round")
    expected_rounds = set(range(1, max(v["round"] for v in verdicts) + 1))
    if {v["round"] for v in verdicts} != expected_rounds:
        raise ValidationError("Review verdicts must cover every consumed round without gaps")
    terminal_round = max(v["round"] for v in verdicts)
    if (assignment_record is None
            and bundle.get("provenance_mode") == "production_observation"):
        raise ValidationError(
            f"No verified runtime review assignment for {contract['ticket']}; gate cap evaluation fails closed")
    critic_run_ids = set()
    completion_cycle_ids = set()
    critic_artifacts_ok = True
    critic_artifact_verdicts_match = True
    posting_evidence_ok = True
    verified_artifact_bindings = []
    round_receipts = bundle.get("review_round_receipts", [])
    receipt_rounds = [item["critic_artifact_binding"]["round"] for item in round_receipts]
    if len(round_receipts) != len(verdicts) or len(receipt_rounds) != len(set(receipt_rounds)):
        critic_artifacts_ok = False
    receipts_by_round = {item["critic_artifact_binding"]["round"]: item
                         for item in round_receipts}
    if set(receipts_by_round) != expected_rounds:
        critic_artifacts_ok = False
    for verdict in sorted(verdicts, key=lambda item: item["round"]):
        # Verdicts are retained review records. Their candidate identity and
        # freshness are current-gate requirements, while the contract hash
        # may legitimately reflect the contract revision that the round
        # reviewed (legacy 1.9.3 records retain that hash).
        if (verdict["binding"]["project_id"] != binding["project_id"]
                or verdict["binding"]["repository_id"] != binding["repository_id"]
                or verdict["binding"]["issue_id"] != binding["issue_id"]
                or verdict["binding"]["requirements_hash"] != binding["requirements_hash"]
                or verdict["binding"]["policy_hash"] != binding["policy_hash"]
                or (verdict["round"] == terminal_round and verdict["binding"]["candidate_id"] != binding["candidate_id"])):
            raise ValidationError("Review verdict binding is stale for the evaluated candidate")
        if verdict["round"] == terminal_round:
            fresh(verdict["created_at"], now, config["validation"]["max_evidence_age_seconds"])
        if verdict["round"] == terminal_round and verdict["head_sha"] != candidate["head_sha"]:
            raise ValidationError("Review verdict is stale for the candidate head")
        if verdict["round"] == terminal_round and verdict["tier"] != tier:
            raise ValidationError("Review verdict tier does not match the recomputed contract tier")
        from .review_tiers import validate_round
        # The persisted runtime map intentionally exposes only the current
        # assignment.  Apply it to the terminal/new round; retained rounds
        # remain bound to their own tier evidence and mandatory policy ceiling.
        round_kwargs = {}
        if verdict["round"] == terminal_round:
            round_kwargs = ({"assignment_record": assignment_record}
                            if assignment_record is not None else {"config": config})
        round_started_at = None
        matching_approvals = []
        if verdict["tier"] == 3:
            from .policy import parse_overcap_approval
            for approval in overcap_approvals:
                try:
                    parsed_approval = parse_overcap_approval(approval["raw_body"])
                except ValidationError:
                    continue
                if parsed_approval["round"] == verdict["round"]:
                    matching_approvals.append(approval)
            if len(matching_approvals) > 1:
                raise ValidationError(
                    "Tier 3 review round has multiple authenticated over-cap approvals"
                )
            if matching_approvals:
                round_started_at = matching_approvals[0]["round_started_at"]
                if timestamp(round_started_at) >= timestamp(verdict["created_at"]):
                    raise ValidationError(
                        "Authenticated Tier 3 round start must precede its verdict"
                    )
        validate_round(verdict["tier"], verdict["round"],
                       owner_cap_disposition=bundle.get("cap_disposition"),
                       overcap_approvals=overcap_approvals,
                       trusted_owner_ids=config["merge_gate"]["trusted_owner_ids"],
                       round_started_at=round_started_at,
                       repository_id=candidate["repository_id"],
                       pr_number=candidate["pr_number"],
                       accepted_policy_root=round_policy_root,
                       **round_kwargs)
        artifact_binding = verdict["critic_artifact_binding"]
        receipt = receipts_by_round.get(verdict["round"])
        critic_receipt = verdict.get("critic_review")
        run = runs.get(verdict["run_id"])
        if verdict["run_id"] in critic_run_ids:
            raise ValidationError("Each consumed review round needs a distinct independent critic run")
        if receipt is None:
            critic_artifacts_ok = False
            posting_evidence_ok = False
            if not run or run["producer_id"] != verdict["producer_id"]:
                raise ValidationError("Review verdict has no matching registered review run")
            critic_run_ids.add(verdict["run_id"])
            continue
        retained_result_json = receipt.get("result_json", "")
        result_bytes = retained_result_json.encode("utf-8")
        result_sha256 = sha256(result_bytes)
        observation_bytes = b""
        try:
            result = loads(retained_result_json)
            completion_snapshot = loads(receipt["completion_snapshot_json"])
            retained_verdict = loads(receipt["review_verdict_json"])
            observation_bytes = decode_base64_bytes(
                receipt["posting_observation_json"], "posting_observation_json")
            retained_observation = loads(observation_bytes.decode("utf-8"))
        except (ValidationError, UnicodeError):
            critic_artifacts_ok = False
            posting_evidence_ok = False
            result = completion_snapshot = retained_verdict = retained_observation = {}
        result_findings_valid = False
        if (isinstance(result, dict) and isinstance(result.get("findings"), list)
                and all(isinstance(item, dict) for item in result["findings"])):
            try:
                validate_findings(result["findings"], bundle["prior_findings"],
                                  [item["id"] for item in contract["acceptance_criteria"]])
            except ValidationError:
                pass
            else:
                result_findings_valid = True
        canonical_result = (isinstance(result, dict)
                            and set(result) == {"reviewer", "verdict", "findings"}
                            and result.get("reviewer") == verdict["reviewer_id"]
                            and result.get("verdict") in {"APPROVE", "REQUEST_CHANGES"}
                            and result_findings_valid
                            and canonical(result).decode("utf-8") == retained_result_json)
        completion_results = completion_snapshot.get("results", []) if isinstance(completion_snapshot, dict) else []
        completion_rows = [row for row in completion_results
                           if isinstance(row, dict) and row.get("reviewer_id") == verdict["reviewer_id"]]
        completion_tuple = completion_snapshot.get("tuple", {}) if isinstance(completion_snapshot, dict) else {}
        completion_bound = (
            isinstance(completion_snapshot, dict)
            and canonical(completion_snapshot).decode("utf-8") == receipt["completion_snapshot_json"]
            and fingerprint("review-completion", completion_snapshot) == receipt["completion_snapshot_sha256"]
            and completion_snapshot.get("cycle_id") == receipt["completion_cycle_id"]
            and completion_snapshot.get("tuple_sha256") == receipt["completion_tuple_sha256"]
            and completion_snapshot.get("reviewer_set_sha256") == receipt["completion_reviewer_set_sha256"]
            and fingerprint("review-tuple", completion_tuple) == receipt["completion_tuple_sha256"]
            and completion_tuple.get("head_sha") == verdict["head_sha"]
            and len(completion_rows) == 1
            and completion_rows[0].get("state") == "ACCEPTABLE"
            and completion_rows[0].get("result_sha256") == result_sha256
        )
        verdict_bytes = receipt["review_verdict_json"].encode("utf-8")
        expected_verdict_json = review_verdict_json(verdict)
        retained_records_bound = (
            retained_verdict == loads(expected_verdict_json)
            and receipt["review_verdict_json"] == expected_verdict_json
            and receipt["review_verdict_sha256"] == sha256(verdict_bytes)
            and retained_observation == verdict.get("posting_observation")
            and (isinstance(retained_observation, dict)
                 and canonical(retained_observation) == observation_bytes)
            and receipt["posting_observation_sha256"] == sha256(observation_bytes)
        )
        run_binding_matches = run is not None and run.get("binding") == verdict["binding"]
        # The carrier is explicit provider text, retained with this round's
        # observation. Never manufacture it from an already-present UUID.
        observation = verdict.get("posting_observation")
        carrier_bound = False
        try:
            provenance.validate_critic_run_binding({
                **verdict,
                "result_sha256": result_sha256,
                "critic_run_carrier": (observation.get("comment_bytes")
                                       if isinstance(observation, dict) else None),
            }, reviewed_head=verdict["head_sha"])
        except ValidationError:
            pass
        else:
            carrier_bound = True
        posting_evidence_ok = posting_evidence_ok and carrier_bound
        artifact_bound = (
            canonical_result
            and carrier_bound
            and artifact_binding == receipt["critic_artifact_binding"]
            and artifact_binding == {
                "critic_run_id": verdict["run_id"],
                "result_sha256": result_sha256,
                "head_sha": verdict["head_sha"],
                "round": verdict["round"],
            }
            and isinstance(critic_receipt, dict)
            and run is not None
            and run_binding_matches
            and (run.get("created_at") == verdict["created_at"]
                 or (len(matching_approvals) == 1
                     and run.get("created_at") == round_started_at
                     and timestamp(run.get("created_at"))
                         < timestamp(verdict["created_at"])))
            and critic_receipt.get("run_id") == verdict["run_id"]
            and critic_receipt.get("round") == verdict["round"]
            and critic_receipt.get("head_sha") == verdict["head_sha"]
            and verdict["candidate_binding"]["repository_id"] == candidate["repository_id"]
            and verdict["candidate_binding"]["pr_number"] == candidate["pr_number"]
            and verdict["candidate_binding"]["head_sha"] == verdict["head_sha"]
            and (verdict["round"] != terminal_round
                 or verdict["candidate_binding"]["base_sha"] == candidate["target_base_sha"])
            and critic_receipt.get("verdict") == result.get("verdict")
            and critic_receipt.get("findings_sha256")
                == fingerprint("critic-findings", result.get("findings"))
            and result.get("verdict")
                == ("APPROVE" if verdict["verdict"] == "PASS" else "REQUEST_CHANGES")
            and completion_bound
            and retained_records_bound
        )
        critic_artifacts_ok = critic_artifacts_ok and artifact_bound
        if artifact_bound:
            if receipt["completion_cycle_id"] in completion_cycle_ids:
                critic_artifacts_ok = False
            completion_cycle_ids.add(receipt["completion_cycle_id"])
            receipt_uri = f"urn:awf:review-round-receipt:{verdict['round']}"
            receipt_entries = [entry for entry in bundle["evidence_registry"]
                               if entry["uri"] == receipt_uri]
            critic_artifacts_ok = critic_artifacts_ok and bool(receipt_entries) and all(
                entry["sha256"] == review_round_receipt_sha256(receipt)
                and entry["producer_id"] == verdict["producer_id"]
                for entry in receipt_entries
            )
            verified_artifact_bindings.append(artifact_binding)
        if verdict["round"] == terminal_round:
            terminal_findings_match = (
                result.get("findings") == critic["findings"]
            )
            critic_artifacts_ok = (critic_artifacts_ok
                                   and critic_receipt["record_id"] == critic["record_id"]
                                   and terminal_findings_match
                                   and completion_snapshot == review_submission["completion_snapshot"]
                                   and receipt["completion_snapshot_sha256"]
                                       == review_submission["completion_snapshot_sha256"])
            critic_artifact_verdicts_match = critic_artifact_verdicts_match and (
                result.get("verdict") == critic.get("verdict")
                and critic.get("run_id") == verdict["run_id"]
                and critic.get("producer_id") == verdict["producer_id"]
                and critic.get("binding") == verdict["binding"]
                and critic.get("created_at") == verdict["created_at"]
            )
        if not verdict["pr_comment_url"] or not verdict["pr_body_link"]:
            raise ValidationError("Review verdict must carry PR comment and body-link evidence")
        observation = verdict.get("posting_observation")
        if not isinstance(observation, dict) or observation.get("source") != "host_observation":
            posting_evidence_ok = False
        else:
            observation_run = runs.get(observation.get("run_id"))
            registration = trusted_posting_collectors.get(observation.get("producer_id"))
            configured_collectors = set(config["merge_gate"].get(
                "production_posting_collector_ids", []))
            candidate_prefix = (
                f"{candidate['host']}/{candidate['repository']}/pull/{candidate['pr_number']}"
            )
            expected_comment_url = f"{candidate_prefix}#issuecomment-{observation['comment_id']}"
            expected_body_link = (f"{candidate_prefix}#review-verdict-{verdict['round']}-"
                                  f"{verdict['record_id']}")
            registration_shape_ok = (isinstance(registration, dict)
                and set(registration) == {"provider_kind", "implementation_sha256",
                                          "release_sha256", "repository_ids", "receipts"}
                and registration.get("provider_kind") == observation.get("provider_kind")
                and re.fullmatch(r"[0-9a-f]{64}", registration.get("implementation_sha256", ""))
                and re.fullmatch(r"[0-9a-f]{64}", registration.get("release_sha256", ""))
                and candidate["repository_id"] in registration.get("repository_ids", [])
                and isinstance(registration.get("receipts"), dict))
            observation_receipt_basis = dict(observation)
            observation_receipt_basis["collector_receipt_sha256"] = "0" * 64
            observation_binding_sha256 = sha256(canonical(observation_receipt_basis))
            try:
                provider_response_bytes = decode_base64_bytes(
                    observation.get("provider_response_bytes"), "provider_response_bytes")
            except ValidationError:
                provider_response_matches = False
            else:
                provider_response_matches = (
                    observation.get("provider_response_sha256")
                    == sha256(provider_response_bytes))
            expected_collector_receipt = (posting_collector_receipt_sha256(
                observation, observation_binding_sha256, registration)
                if registration_shape_ok else None)
            if (bundle.get("provenance_mode") != "production_observation"
                    or observation_run is None or observation_run["role"] != "collector"
                    or observation_run["producer_id"] != observation.get("producer_id")
                    or not registration_shape_ok
                    or (configured_collectors
                        and observation.get("producer_id") not in configured_collectors)
                    or registration["receipts"].get(observation.get("run_id"))
                        != expected_collector_receipt
                    or observation.get("collector_receipt_sha256") != expected_collector_receipt
                    or observation.get("critic_artifact_binding") != artifact_binding
                    or observation.get("review_verdict_record_id") != verdict["record_id"]
                    or observation.get("review_verdict_sha256") != receipt["review_verdict_sha256"]
                    or observation.get("repository_id") != candidate["repository_id"]
                    or observation.get("pr_number") != candidate["pr_number"]
                    or observation.get("comment_url") != verdict["pr_comment_url"]
                    or observation.get("body_link") != verdict["pr_body_link"]
                    or observation.get("comment_url") != expected_comment_url
                    or observation.get("body_link") != expected_body_link
                    or observation.get("comment_sha256")
                        != sha256(observation.get("comment_bytes", "").encode("utf-8"))
                    or receipt["review_verdict_json"] not in observation.get("comment_bytes", "")
                    or observation.get("body_sha256")
                        != sha256(observation.get("body_bytes", "").encode("utf-8"))
                    or (f"review-verdict:{verdict['round']}:{verdict['record_id']}:"
                        f"{receipt['review_verdict_sha256']}" not in observation.get("body_bytes", ""))
                    or not provider_response_matches):
                posting_evidence_ok = False
        if verdict["round"] == terminal_round:
            if isinstance(observation, dict):
                fresh(observation["observed_at"], now, config["validation"]["max_evidence_age_seconds"])
                posting_evidence_ok = posting_evidence_ok and (
                    observation.get("body_sha256") == pr["body_sha256"])
        run = runs.get(verdict["run_id"])
        if not run or run["producer_id"] != verdict["producer_id"]:
            raise ValidationError("Review verdict has no matching registered review run")
        if verdict["owner_review"]:
            raise ValidationError("Owner/verifier assertions do not consume numbered critic review rounds")
        if run["role"] != "critic" or run["producer_id"] != verdict["reviewer_id"]:
            raise ValidationError("Review verdict must be bound to its independent critic run")
        if run["context_id"] == worker_run["context_id"] or run["producer_id"] == worker_run["producer_id"]:
            raise ValidationError("Review verdict critic run is not independent of the worker")
        if verdict["run_id"] in critic_run_ids:
            raise ValidationError("Each consumed review round needs a distinct independent critic run")
        critic_run_ids.add(verdict["run_id"])
        if not verdict["evidence"] or not set(verdict["evidence"]).issubset(evidence_ids):
            raise ValidationError("Review verdict evidence must resolve through the evidence registry")
    lane_critic_run_id = critic["run_id"]
    if lane_critic_run_id not in critic_run_ids:
        raise ValidationError(
            "Every lane critic run must emit one AWF-native review-verdict "
            "with a critic_artifact_binding; missing verdicts for "
            f"{[lane_critic_run_id]}"
        )
    if critic["coverage"]["file_manifest_sha256"] != fingerprint("file-manifest", pr["file_manifest"]):
        raise ValidationError("Critic file manifest does not match PR")
    required_domains = tier1_specialist_domains(config, tier, specialist_domains(config, contract, file_paths,
            snapshot["summary"] + "\n" + snapshot["description"], pr["specialist_domains"]))
    unique(bundle["specialists"], "domain", "specialist domain")
    specialist_map = {r["domain"]: r for r in bundle["specialists"]}
    if set(specialist_map) != required_domains:
        raise ValidationError("Specialist coverage differs from required domains")
    for domain, review in specialist_map.items():
        run = runs.get(review["run_id"])
        if not run or run["role"] != "specialist" or run["producer_id"] != review["producer_id"]:
            raise ValidationError("Unregistered specialist run")
        if run["context_id"] == worker_run["context_id"] or run["producer_id"] == worker_run["producer_id"]:
            raise ValidationError("Specialist is not independent")
        if review["reviewer_identity"] != config["specialist_reviews"][domain]["reviewer_identity"]:
            raise ValidationError("Specialist identity is not configured")
    prior = unique(bundle["prior_findings"], "id", "prior finding ID")
    current_findings = critic["findings"] + [f for r in bundle["specialists"] for f in r["findings"]]
    current = unique(current_findings, "id", "current finding ID")
    from .review_tiers import round_cap
    from .review_tiers import _ticketed_finding_ids
    ticketed_p2 = _ticketed_finding_ids(bundle.get("ticketed_p2_records", []))
    open_p2 = {finding["id"] for finding in current_findings
               if finding["status"] != "RESOLVED" and finding["severity"] in {"P2", "MINOR"}}
    p2_ticketing_ok = (tier != 2 or not open_p2
                       or (terminal_round >= round_cap(2, config)
                           and open_p2.issubset(ticketed_p2)))
    if set(critic["prior_finding_ids"]) != prior or not prior.issubset(current):
        raise ValidationError("Prior findings were omitted from review lineage")
    for finding in current_findings:
        if finding["status"] == "RESOLVED" and not finding["resolution_evidence"]:
            raise ValidationError("Resolved finding has no resolution evidence")
    validate_findings(current_findings, bundle["prior_findings"], [c["id"] for c in contract["acceptance_criteria"]])
    for record in dispositions:
        if record["finding_id"] not in current:
            raise ValidationError(f"Finding disposition names an unknown finding: {record['finding_id']}")
    cap_accepted = ()
    if cap_disposition is not None:
        terminal_verdict_record = next(v for v in verdicts if v["round"] == terminal_round)
        terminal_receipt = receipts_by_round.get(terminal_round)
        if terminal_receipt is None:
            critic_artifacts_ok = False
        elif (cap_disposition["critic_artifact_binding"]
                != terminal_verdict_record["critic_artifact_binding"]
                or cap_disposition["review_verdict_record_id"]
                    != terminal_verdict_record["record_id"]
                or cap_disposition["review_verdict_sha256"]
                    != terminal_receipt["review_verdict_sha256"]):
            raise ValidationError(
                "Review cap disposition must bind the exact terminal verdict and critic artifact")
        if cap_disposition["decision"] == "EXTEND_ONE_CYCLE":
            # An authenticated extension is consumed as round-cap evidence;
            # it does not itself accept residual findings into the final gate.
            pass
        elif cap_disposition["decision"] != "MERGE_WITH_NOTES":
            raise ValidationError("Only MERGE_WITH_NOTES or an authenticated EXTEND_ONE_CYCLE cap disposition belongs in a gate bundle")
        else:
            open_ids = {f["id"] for f in current_findings if f["status"] != "RESOLVED"
                        and (f["severity"] in set(config["critic"]["blocking_severities"]) or is_boundary(f))}
            if not open_ids:
                raise ValidationError("MERGE_WITH_NOTES needs open serious findings to carry; with none open, the ordinary gate applies")
            if set(cap_disposition["open_finding_ids"]) != open_ids:
                raise ValidationError(f"Cap disposition lists {sorted(cap_disposition['open_finding_ids'])} but the open serious findings are {sorted(open_ids)}")
            cap_accepted = tuple(cap_disposition["open_finding_ids"])
    open_blocking, accepted = blocking_findings(config, tier, current_findings, dispositions, candidate["head_sha"], cap_accepted)
    no_blockers = not open_blocking
    # An ordinary terminal critic result must approve.  Only an authenticated
    # MERGE_WITH_NOTES cap disposition may carry the same bound artifact's
    # REQUEST_CHANGES result forward.
    lenient = (cap_disposition is not None
               and cap_disposition["decision"] == "MERGE_WITH_NOTES")
    critic_verdicts = [v for v in verdicts if not v["owner_review"]]
    terminal_critic = max(critic_verdicts, key=lambda v: v["round"]) if critic_verdicts else None
    terminal_verdict = next(v for v in verdicts if v["round"] == terminal_round)
    owner = bundle.get("owner_review")
    if owner is not None:
        _retained_authorization_policy(owner, policy, owner.get("owner_id"))
    owner_run = runs.get(owner.get("run_id")) if owner is not None else None
    owner_provider_receipt_uri = f"urn:awf:review-round-receipt:{terminal_round}"
    owner_provider_receipt_entry = next(
        (entry for entry in bundle["evidence_registry"]
         if entry["uri"] == owner_provider_receipt_uri),
        None,
    )
    owner_registry_uri = (owner_review_registry_uri(owner)
                          if isinstance(owner, dict) else None)
    owner_registry_entry = next(
        (entry for entry in bundle["evidence_registry"]
         if entry["uri"] == owner_registry_uri),
        None,
    )
    expected_owner_binding = {
        "repository_id": candidate["repository_id"],
        "pr_number": candidate["pr_number"],
        "base_sha": candidate["target_base_sha"],
        "head_sha": candidate["head_sha"],
    }
    owner_provider_verified = (owner is not None
            and owner.get("owner_review") is True
            and owner.get("verdict") == "PASS"
            and owner.get("head_sha") == candidate["head_sha"]
            and owner_run is not None
            and owner_run["role"] == "verifier"
            and owner_run["producer_id"] == owner.get("producer_id")
            and owner.get("owner_id") in config["merge_gate"]["trusted_owner_ids"]
            and owner.get("binding") == binding
            and owner.get("candidate_binding") == expected_owner_binding
            and owner.get("record_id") in {v.get("record_id") for v in records}
            and owner_provider_receipt_uri in evidence_ids
            and posting_evidence_ok
            and owner_approval_evidence_matches(owner, terminal_verdict, candidate))
    if owner_provider_verified and owner_registry_entry is None:
        owner_registry_entry = {
            "uri": owner_registry_uri,
            "sha256": owner_review_record_sha256(owner),
            "producer_id": owner["producer_id"],
            "retained_until": owner_provider_receipt_entry["retained_until"],
        }
        bundle["evidence_registry"].append(owner_registry_entry)
        evidence_ids.add(owner_registry_uri)
    owner_review_ok = tier != 3 or (
        owner_provider_verified
        and owner_registry_entry is not None
        and owner_registry_entry["sha256"] == owner_review_record_sha256(owner)
        and owner_registry_entry["producer_id"] == owner.get("producer_id")
    )
    terminal_verdict_ok = (terminal_verdict["verdict"] in {"PASS", "REQUEST_CHANGES"}
                           if lenient else terminal_verdict["verdict"] == "PASS")
    critic_ok = (no_blockers and p2_ticketing_ok and critic_artifacts_ok
                 and critic_artifact_verdicts_match
                 and terminal_critic is not None
                 and terminal_verdict is terminal_critic
                 and terminal_verdict_ok
                 and critic["verdict"] in ({"APPROVE", "REQUEST_CHANGES"} if lenient else {"APPROVE"})
                 and owner_review_ok)
    provenance_problems = [f"exclusive resource {name} held by overlapping COMPLETE runs {a} and {b}"
                           for name, a, b in resource_overlaps(bundle["runs"], config["execution"]["host_broker"].get("resources", {}))]
    unique(ci["checks"], "name", "CI check name")
    checks = {check["name"]: check for check in ci["checks"]}
    ci_ok = bool(config["validation"]["required_ci_checks"]) and ci["retrieval_complete"] and candidate["tested_merge_sha"] is not None
    runtime = config.get("_awf_runtime", {})
    runtime_repository = runtime.get("repository") if isinstance(runtime, dict) else None
    repository = repository or runtime_repository or Path(__file__).resolve().parents[3]
    # Recompute from local Git objects; candidate-supplied summaries cannot
    # establish commit provenance. Runtime inputs only narrow the checker and
    # register reviewed reproducers. Overrides still require the checker's
    # digest-bound reviewed owners, provider comment and exact refusing range.
    commit_provenance = None
    try:
        runtime = config.get("_awf_runtime", {})
        context = runtime.get("commit_provenance") if isinstance(runtime, dict) else None
        context_fields = {"reviewed_policy", "provider_observation", "runtime_registry"}
        override_fields = {"override", "override_predecessors", "reviewed_owner_config"}
        if (not isinstance(context, dict)
                or set(context) not in (context_fields, context_fields | override_fields)):
            raise ValidationError("Commit provenance runtime inputs are missing or invalid")
        observation = context["provider_observation"]
        if (not isinstance(context["reviewed_policy"], dict)
                or not isinstance(observation, dict)
                or not isinstance(context["runtime_registry"], dict)):
            raise ValidationError("Commit provenance policy/provider inputs are invalid")
        provenance._validate_reviewed_provenance_policy(context["reviewed_policy"])
        # The legacy three-key form means no override. The extended form is
        # all-or-nothing, with an explicit null/empty/null absence representation.
        override = context.get("override")
        predecessors = context.get("override_predecessors", [])
        reviewed_owners = context.get("reviewed_owner_config")
        if (not isinstance(predecessors, list)
                or (override is None and (predecessors or reviewed_owners is not None))
                or (override is not None and (not isinstance(override, dict)
                                             or not isinstance(reviewed_owners, dict)))):
            raise ValidationError("Commit provenance override runtime inputs are invalid")
        for observed, selected in (("repository_id", "repository_id"), ("pr", "pr_number"),
                                   ("base_ref", "target_base_branch"),
                                   ("base", "target_base_sha"), ("head", "head_sha")):
            if (type(observation.get(observed)) is not type(candidate[selected])
                    or observation.get(observed) != candidate[selected]):
                raise ValidationError("Commit provenance provider observation differs from candidate")
        if observation["base_ref"] != context["reviewed_policy"]["default_ref"].removeprefix("refs/heads/"):
            raise ValidationError("Commit provenance provider default ref differs from reviewed policy")
        commit_provenance = provenance.check_commit_range(
            repository, candidate["merge_base_sha"], candidate["head_sha"],
            reviewed_policy=context["reviewed_policy"],
            provider_observation=observation,
            runtime_registry=context["runtime_registry"],
            override=override,
            override_predecessors=predecessors,
            reviewed_owner_config=reviewed_owners,
        )
        if commit_provenance["status"] != "PASS":
            provenance_problems.extend(
                f"{item['sha']}: {item['reason']}"
                for item in commit_provenance["refusals"])
            if not commit_provenance["refusals"]:
                provenance_problems.append("Commit provenance did not pass")
    except (ValidationError, OSError, subprocess.SubprocessError) as exc:
        provenance_problems.append(f"Commit provenance unavailable: {exc}")
    for required in config["validation"]["required_ci_checks"]:
        check = checks.get(required["name"])
        if not check:
            ci_ok = False
            continue
        candidate_blob_sha = (require_current_admission(standards_context, effect=lambda: candidate_workflow_blob_sha(
            repository, candidate["integration_tree_sha"], required.get("workflow_path")))
            if "workflow_blob_sha" in required else None)
        if not ci_workflow_provenance_matches(required, check, candidate_blob_sha):
            ci_ok = False
        fresh(check["completed_at"], now, config["validation"]["max_evidence_age_seconds"])
        ci_ok = ci_ok and check["conclusion"] == "success" and check["tests_executed"] >= required["min_tests_executed"]
        ci_ok = ci_ok and check["tested_tree_sha"] == candidate["integration_tree_sha"] and check["tested_commit_sha"] == candidate["tested_merge_sha"]
        if required.get("verifies_history") and check["checkout_depth"] != "full":
            provenance_problems.append(f"{required['name']}: verifies_history requires a full-history checkout, observed {check['checkout_depth']}")
    commands = unique(worker["validation"], "command", "validation command")
    commands_ok = set(contract["validation"]["commands"]).issubset(commands) and set(config["validation"]["commands"]).issubset(commands)
    for command in worker["validation"]:
        started, ended = timestamp(command["started_at"]), timestamp(command["finished_at"])
        if ended < started or (ended - started).total_seconds() > config["validation"]["test_timeout_seconds"]:
            raise ValidationError("Validation timing invalid or over budget")
        commands_ok = commands_ok and command["exit_code"] == 0 and command["clean_checkout"] and command["tested_tree_sha"] == candidate["head_tree_sha"]
        # Unevaluable files and undeclared skips are failures, never "zero tests".
        commands_ok = commands_ok and not command["unevaluable_files"]
        commands_ok = commands_ok and command["tests_executed"] >= command["tests_discovered"] - len(command["declared_skips"])
    paths_in_scope = all(any(fnmatch.fnmatchcase(path, pattern) for pattern in
                        contract["scope"]["expected_paths"] + contract["scope"]["allowed_adjacent_paths"]) for path in file_paths)
    protected = any(fnmatch.fnmatchcase(path, pattern) for path in file_paths for pattern in config["scope"]["protected_paths"])
    # Offline reference has no owner-scope-exception verifier: governance changes
    # require human review and are never auto-declared ready by this evaluator.
    scope_ok = paths_in_scope and pr["scope_pass"] and not protected and inside_scope(snapshot, config)
    ac_ok = all(ac["verdict"] == "PASS" for name in ["worker", "critic"] for ac in bundle[name]["acceptance_criteria"])
    ac_ok = ac_ok and closure_met(contract, worker, critic)
    parity_ok, parity_problems = local_ci_parity(config, contract, worker, ci)
    outcomes = {
        "review_completion": True,
        "verdict_posting": posting_evidence_ok and bool(verdicts) and all(
            v["pr_comment_url"].startswith(f"{candidate['host']}/{candidate['repository']}/pull/{candidate['pr_number']}#")
            and v["pr_body_link"].startswith(f"{candidate['host']}/{candidate['repository']}/pull/{candidate['pr_number']}#")
            for v in verdicts if v["round"] == terminal_round),
        "acceptance_criteria": ac_ok and commands_ok and worker["status"] == "COMPLETE" and worker["self_review_complete"] and not worker["blockers"],
        "scope": scope_ok,
        "critic_current_tuple": critic_ok,
        "specialist_reviews": all(r["verdict"] == "PASS" for r in bundle["specialists"]) and no_blockers,
        "required_ci": ci_ok, "ci_candidate_binding": ci_ok,
        "blocking_threads_zero": not any(t["status"] == "OPEN" for t in pr["blocking_threads"]),
        "dependencies": dependencies_satisfied(contract["dependencies"]) and pr["dependency_compatibility_pass"],
        "merge_compatibility": pr["mergeable"] and pr["ruleset_verified"] and pr["state"] == "OPEN" and not pr["draft"],
        "ticket_snapshot_current": contract["disposition"] == "READY",
        "review_coverage": pr["retrieval_complete"] and pr["classification_complete"] and critic["coverage"]["complete"] and not critic["coverage"]["omissions"] and set(critic["coverage"]["reviewed_paths"]) == file_paths,
        "provenance": not provenance_problems,
        "local_ci_parity": parity_ok,
        "publication_safety": publication_receipt_consistent(publication)
            and publication["status"] == "PASS" and publication["blocking_findings"] == 0
            and publication["unscanned_count"] == 0 and publication["base_sha"] == candidate["target_base_sha"]
            and publication["head_sha"] == candidate["head_sha"]
            and publication["pr_body_sha256"] == pr["body_sha256"],
    }
    # These are content-addressed references to the actual evaluated inputs.
    # They prove derivation identity, not the truth of externally supplied data.
    inputs = {
        "review_completion": ["review_submission", "candidate", "contract", "critic", "specialists"],
        "verdict_posting": ["review_verdicts", "pr", "candidate"],
        "acceptance_criteria": ["contract", "worker", "critic"], "scope": ["contract", "snapshot", "pr"],
        "critic_current_tuple": ["critic", "review_verdicts", "runs", "prior_findings"],
        "specialist_reviews": ["contract", "pr", "specialists"],
        "required_ci": ["ci"], "ci_candidate_binding": ["ci", "candidate"], "blocking_threads_zero": ["pr"],
        "dependencies": ["contract", "snapshot", "pr"], "merge_compatibility": ["pr", "candidate"],
        "ticket_snapshot_current": ["contract", "snapshot"], "review_coverage": ["critic", "pr"],
        "provenance": ["runs", "dispatch", "evidence_registry", "ci"],
        "local_ci_parity": ["worker", "ci", "contract"],
        "publication_safety": ["publication_scan", "candidate", "pr"],
    }
    if owner is not None:
        # Preserve the exact verified owner record as a content-addressed final
        # gate input.  Its provider observation remains separately retained in
        # the terminal round receipt from the evidence registry.
        inputs["critic_current_tuple"].append("owner_review")
        inputs["verdict_posting"].append("owner_review")
    refs = {name: ["urn:awf:input:" + key + ":" + fingerprint("gate-input", bundle[key]) for key in keys]
            for name, keys in inputs.items()}
    if _enrolled_standards(standards_context):
        refs['review_coverage'].append('urn:awf:input:coding_standards:' + fingerprint(
            'gate-input', {key: standards_context[key] for key in
                           ('snapshot', 'limits', 'lint_enrollment')} | {
                'records': {record['run_id']: standards_context['records'][record['run_id']]
                            for _, record in standards_records}}))
    if commit_provenance is not None:
        refs["provenance"].append(
            "urn:awf:input:commit_provenance:" + fingerprint("gate-input", commit_provenance))
    refs["critic_current_tuple"].append(
        "urn:awf:input:overcap_approvals:"
        + fingerprint("gate-input", overcap_approvals)
    )
    if tier == 3 and owner_review_ok:
        refs["critic_current_tuple"].append(owner_provider_receipt_uri)
        refs["verdict_posting"].append(owner_provider_receipt_uri)
        refs["critic_current_tuple"].append(owner_registry_uri)
        refs["verdict_posting"].append(owner_registry_uri)
    expires = timestamp(now) + timedelta(seconds=config["merge_gate"]["authorization_ttl_seconds"])
    gate = {"schema_version": 3, "record_id": str(uuid.uuid4()), "created_at": now,
        "producer_id": "offline-reference-evaluator", "run_id": str(uuid.uuid4()), "binding": binding,
        "candidate": candidate, "gates": {key: {"result": "PASS" if ok else "FAIL", "evidence": refs[key]} for key, ok in outcomes.items()},
        "record_ids": [r["record_id"] for r in records], "required_specialist_domains": sorted(required_domains),
        "risk_tier": tier, "tier_justification": contract["tier_justification"],
        "risk_classification": durable_classification,
        "closure_standard": contract["closure_standard"]["kind"],
        "residual_risks": ["Offline records have not been independently fetched from live services; this output grants no execution authority."]
            + [f"Accepted by owner disposition ({item['decision']}): {item['finding_id']} — {item['summary']}; {item['rationale']}" for item in accepted]
            + ([f"{'Extended one cycle' if cap_disposition['decision'] == 'EXTEND_ONE_CYCLE' else 'Merged with notes'} under owner cap disposition {cap_disposition['record_id']}: {item}"
                for item in cap_disposition["open_finding_ids"]]
               if cap_disposition is not None else [])
            + [f"Provenance: {item}" for item in provenance_problems] + [f"Local/CI parity: {item}" for item in parity_problems],
        "accepted_findings": [item["finding_id"] for item in accepted],
        "verified_critic_artifact_bindings": verified_artifact_bindings,
        "review_submission": review_submission,
        "conclusion": "READY_FOR_OWNER_AUTHORIZATION" if all(outcomes.values()) else "NOT_READY",
        "execution_authority": False, "evaluation_mode": "offline_reference", "expires_at": expires.isoformat().replace("+00:00", "Z")}
    if not required_domains:
        gate["gates"]["specialist_reviews"]["result"] = "N_A"
    if accepted_policy_root is not None:
        _recheck_authorization_policy(config, accepted_policy_root, policy, identity_optional=True)
        for record in bundle.get("finding_dispositions", []) + (
                [bundle["cap_disposition"]] if bundle.get("cap_disposition") is not None else []):
            _retained_authorization_policy(record, policy, record["owner_source"]["actor_id"])
        for approval in overcap_approvals:
            _retained_authorization_policy(approval, policy, approval["actor_id"])
        if owner is not None:
            _retained_authorization_policy(owner, policy, owner["owner_id"])
        gate.update(deepcopy(policy))
        if policy:
            gate["residual_risks"].extend(
                warning["code"] + ": " + warning["message"]
                for warning in policy["accepted_owner_policy"]["warnings"])
    contracts.validate("final-gate", gate)
    return gate
