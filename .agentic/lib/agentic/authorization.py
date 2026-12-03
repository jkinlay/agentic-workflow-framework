"""Strict offline authorization grammar and authenticated webhook utility.

These functions do not fetch comments, issue execution permits, or call merge.
Source freshness/revocation must be reconciled by a certified external adapter.
"""
from __future__ import annotations
import copy
import hashlib
import hmac
import re
import uuid
from urllib.parse import quote

from . import ValidationError
from .canonical import (fingerprint, fresh, loads, reject_git_sha_candidate_ids,
                        sha256, timestamp)

ORDER = ["request", "gate", "gatehash", "project", "issue", "host", "repoid", "repo", "pr", "branch",
         "head", "base", "tree", "method", "policy", "contract", "requirements", "expires"]


def request_fields(request):
    c, b = request["candidate"], request["binding"]
    return dict(zip(ORDER, [request["request_id"], request["gate_id"], request["gate_hash"], b["project_id"], b["issue_id"],
        c["host"], str(c["repository_id"]), c["repository"], str(c["pr_number"]), c["target_base_branch"],
        c["head_sha"], c["target_base_sha"], c["integration_tree_sha"], c["merge_method"], b["policy_hash"],
        b["contract_hash"], b["requirements_hash"], request["expires_at"]]))


def render_request(request, decision="AUTHORIZE"):
    if decision not in {"AUTHORIZE", "DENY", "REVOKE"}:
        raise ValidationError("Unknown authorization decision")
    fields = request_fields(request)
    if any(not value or any(char.isspace() for char in value) or "=" in value for value in fields.values()):
        raise ValidationError("Authorization field contains unsupported whitespace/delimiter")
    return "AWF1.2 " + decision + " " + " ".join(f"{key}={fields[key]}" for key in ORDER)


def parse_text(raw):
    if not isinstance(raw, str) or len(raw) > 4096 or raw != raw.strip() or "\n" in raw or "\r" in raw:
        raise ValidationError("Authorization must be one exact unquoted line")
    pieces = raw.split(" ")
    if len(pieces) != 2 + len(ORDER) or pieces[0] != "AWF1.2" or pieces[1] not in {"AUTHORIZE", "DENY", "REVOKE"}:
        raise ValidationError("Authorization grammar mismatch")
    values = {}
    for expected, token in zip(ORDER, pieces[2:]):
        key, separator, value = token.partition("=")
        if key != expected or separator != "=" or not value or any(c.isspace() for c in value):
            raise ValidationError("Authorization field order/value mismatch")
        values[key] = value
    return pieces[1], values


def make_request(gate, contracts, now, *, reference_reader=None):
    reject_git_sha_candidate_ids(gate)
    contracts.validate("final-gate", gate)
    from .review_completion import validate_ready_gate_completion
    validate_ready_gate_completion(gate, reference_reader=reference_reader)
    if gate["conclusion"] != "READY_FOR_OWNER_AUTHORIZATION" or timestamp(gate["expires_at"]) <= timestamp(now):
        raise ValidationError("Cannot request authorization for a failed or expired gate")
    request = {key: gate[key] for key in ["schema_version", "binding", "candidate", "expires_at"]}
    request.update(record_id=str(uuid.uuid4()), request_id=str(uuid.uuid4()), gate_id=gate["record_id"],
        gate_hash=fingerprint("gate", gate), created_at=now, producer_id="offline-reference-evaluator", run_id=str(uuid.uuid4()),
        expected_text="pending", decision="REQUEST_ONLY")
    request["expected_text"] = render_request(request)
    contracts.validate("authorization-request", request)
    return request


def verify_record(record, request, gate, config, contracts, now, *, accepted_policy_root=None,
                  delivery_subject=None, verify_source=None, replay_ledger=None,
                  reference_reader=None):
    if delivery_subject is not None:
        return _verify_delivery_record(record, request, config, contracts, now,
            delivery_subject, verify_source, replay_ledger, accepted_policy_root)
    from .policy import validate_config
    from .lifecycle import definition
    # Rootless merge verification keeps its original policy-admission contract,
    # including ordinary profile-only configurations; it enables no opt-out.
    policy = (_authorization_owner_policy(config, accepted_policy_root, identity_optional=True)
              if accepted_policy_root is not None else {})
    current_policy = validate_config(config, definition(), contracts,
                                     accepted_policy_root=accepted_policy_root)
    contracts.validate("owner-authorization", record)
    contracts.validate("authorization-request", request)
    contracts.validate("final-gate", gate)
    from .review_completion import validate_ready_gate_completion
    validate_ready_gate_completion(gate, reference_reader=reference_reader)
    if request["gate_hash"] != fingerprint("gate", gate) or request["gate_id"] != gate["record_id"]:
        raise ValidationError("Authorization request references a different gate")
    if gate["conclusion"] != "READY_FOR_OWNER_AUTHORIZATION":
        raise ValidationError("Gate is not ready")
    if gate["binding"]["policy_hash"] != current_policy or gate["binding"]["project_id"] != config["project"]["id"] or gate["binding"]["repository_id"] != config["github"]["repository_id"]:
        raise ValidationError("Authorization uses a different project or superseded policy")
    if request["expires_at"] != gate["expires_at"] or (timestamp(gate["expires_at"]) - timestamp(gate["created_at"])).total_seconds() > config["merge_gate"]["authorization_ttl_seconds"]:
        raise ValidationError("Authorization expiry exceeds its gate or policy")
    fresh(gate["created_at"], now, config["merge_gate"]["authorization_ttl_seconds"])
    for field in ["request_id", "gate_id", "gate_hash", "candidate", "binding", "expires_at"]:
        if record[field] != request[field]:
            raise ValidationError(f"Authorization binding mismatch: {field}")
    if request["binding"] != gate["binding"] or request["candidate"] != gate["candidate"]:
        raise ValidationError("Gate/request candidate or policy mismatch")
    if request["expected_text"] != render_request(request):
        raise ValidationError("Request render does not match its fields")
    if timestamp(now) >= timestamp(request["expires_at"]) or timestamp(request["created_at"]) < timestamp(gate["created_at"]):
        raise ValidationError("Expired or temporally invalid request")
    source = record["source"]
    evidence = _retained_authorization_policy(record, policy, source["actor_id"])
    if source["actor_id"] not in config["merge_gate"]["trusted_owner_ids"]:
        raise ValidationError("Untrusted numeric owner identity")
    if source["repository_id"] != request["candidate"]["repository_id"] or source["pr_number"] != request["candidate"]["pr_number"]:
        raise ValidationError("Comment came from a different repository or PR")
    if source["created_at"] != source["updated_at"]:
        raise ValidationError("Edited authorization comments are invalid; create a new request")
    if timestamp(source["created_at"]) < timestamp(request["created_at"]):
        raise ValidationError("Comment predates the single-use request")
    fresh(source["updated_at"], now, config["merge_gate"]["authorization_ttl_seconds"])
    if sha256(source["raw_body"].encode("utf-8")) != source["raw_body_sha256"]:
        raise ValidationError("Authorization raw-body digest mismatch")
    decision, fields = parse_text(source["raw_body"])
    if fields != request_fields(request) or decision != record["decision"]:
        raise ValidationError("Raw authorization and recorded fields disagree")
    if record["execution_authority"] is not False:
        raise ValidationError("Offline verification cannot grant execution authority")
    if accepted_policy_root is not None:
        _recheck_authorization_policy(config, accepted_policy_root, policy, identity_optional=True)
    elif validate_config(config, definition(), contracts) != current_policy:
        raise ValidationError("Authorization uses a different project or superseded policy")
    return {"decision": decision, "record_consistent": True, "live_source_verified": False,
            "owner_quorum_verified": False, "execution_authority": False, **evidence}


def _verify_delivery_record(record, request, config, contracts, now, subject,
                            verify_source, replay_ledger, accepted_policy_root):
    """Owner-only delivery sign-off through the authorization verification route.

    All ports are host supplied, never loaded from the retained delivery record.
    The ledger must atomically retain nonce -> request digest, allowing an exact
    recheck but refusing reuse for another subject. No execution permit results.
    """
    from .policy import validate_config
    from .lifecycle import definition
    config = copy.deepcopy(config)
    from .shared_owner_policy import OWNER_EVIDENCE_FIELDS
    from jsonschema import Draft202012Validator
    validate_config(config, definition(), contracts, accepted_policy_root=accepted_policy_root)
    if not callable(verify_source) or not callable(replay_ledger):
        raise ValidationError("UNVERIFIED: immutable owner source and replay ledger required")
    record, request, subject = copy.deepcopy((record, request, subject))
    if (not isinstance(record, dict) or not {"request", "source"} <= set(record)
            or set(record) - {"request", "source", "owner_policy_warnings"} - OWNER_EVIDENCE_FIELDS
            or record["request"] != request or not isinstance(request, dict)
            or set(request) != {"format", "request_id", "subject", "configuration_sha256", "created_at", "expires_at"}
            or request["format"] != "awf-delivery-authorization-1"
            or request["subject"] != subject
            or request["configuration_sha256"] != fingerprint("delivery_configuration", config)):
        raise ValidationError("UNVERIFIED: delivery authorization binding mismatch")
    try:
        if str(uuid.UUID(request["request_id"])) != request["request_id"]:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ValidationError("UNVERIFIED: invalid delivery authorization nonce") from None
    source = record["source"]
    validator = Draft202012Validator(contracts.schemas["owner-authorization"]["properties"]["source"],
                                    registry=contracts.registry, format_checker=contracts.formats)
    if not validator.is_valid(source):
        raise ValidationError("UNVERIFIED: invalid delivery owner source")
    expected = "AWF1.2 AUTHORIZE_DELIVERY digest=" + fingerprint("delivery_authorization_request", request)
    if (type(source["actor_id"]) is not int or source["actor_id"] not in config["merge_gate"]["trusted_owner_ids"]
            or source["repository_id"] != config["github"]["repository_id"]
            or source["created_at"] != source["updated_at"]
            or source["raw_body"] != expected
            or source["raw_body_sha256"] != sha256(expected.encode("utf-8"))):
        raise ValidationError("UNVERIFIED: owner identity or unedited authorization text mismatch")
    issued, expires, current = timestamp(request["created_at"]), timestamp(request["expires_at"]), timestamp(now)
    if (not issued <= timestamp(source["created_at"]) <= current < expires
            or (expires - issued).total_seconds() > config["merge_gate"]["authorization_ttl_seconds"]):
        raise ValidationError("UNVERIFIED: delivery authorization time window mismatch")
    try:
        observed = verify_source(copy.deepcopy(source), copy.deepcopy(request))
    except Exception:
        raise ValidationError("UNVERIFIED: immutable delivery owner source unavailable") from None
    if (not isinstance(observed, dict) or observed.get("status") != "VERIFIED"
            or observed.get("source") != source or observed.get("configuration_status") != "ACCEPTED"
            or observed.get("configuration_sha256") != request["configuration_sha256"]
            or observed.get("trusted_now") != now):
        raise ValidationError("UNVERIFIED: authenticated source, accepted configuration and trusted time required")
    policy = (_authorization_owner_policy(config, accepted_policy_root, identity_optional=True)
              if accepted_policy_root is not None else {})
    _retained_authorization_policy(record, policy, source["actor_id"])
    try:
        retained = replay_ledger(request["request_id"], fingerprint("delivery_authorization_request", request))
    except Exception:
        raise ValidationError("UNVERIFIED: delivery authorization ledger unavailable") from None
    if retained is not True:
        raise ValidationError("UNVERIFIED: delivery authorization replay")
    if accepted_policy_root is not None:
        _recheck_authorization_policy(config, accepted_policy_root, policy, identity_optional=True)
    return {"decision": "AUTHORIZE", "record_consistent": True, "live_source_verified": True,
            "configuration_accepted": True, "trusted_time_verified": True,
            "execution_authority": False}


# Owner records other than merge authorization (1.9.3): finding and cap
# dispositions, tier reassignment and owner closure use the same one-line
# grammar, bound to the record, candidate head, contract and project. A record
# whose raw body does not render exactly from its fields is refused.
OWNER_KINDS = {"finding-disposition": "finding", "review-cap-disposition": "cap",
               "tier-reassignment": "tier", "owner-closure": "closure"}
OWNER_ORDER = ["kind", "record", "request", "decision", "subject", "head", "contract", "project"]
READY_AUTHORIZATION_FORMAT = "awf-pr-ready-authorization-2"
READY_AUTHORIZATION_REQUEST_FORMAT = "awf-pr-ready-authorization-request-1"
READY_AUTHORIZATION_ROLES = {"manager", "owner"}
READY_AUTHORIZATION_ORDER = ["request", "action", "role", "repoid", "pr", "head", "requested", "expires"]


def make_batch_authorization_request(generation, candidate, config, *, action,
                                     request_id, requested_at, expires_at,
                                     gate=None, contracts=None, observer_registry=None,
                                     accepted_policy_root=None):
    """Prepare batch-only owner text; this does not authorize any mutation."""
    from .gates import validate_batch_candidate, validate_batch_final_gate
    from .merge_train import _require, _identifier
    validate_batch_candidate(generation, candidate, config)
    policy = _authorization_owner_policy(config, accepted_policy_root)
    _require(action in {"MARK_READY", "HUMAN_MERGE_HANDOFF"},
             "Unsupported batch authorization action")
    _identifier(request_id, "batch authorization request_id")
    issued, expires = timestamp(requested_at), timestamp(expires_at)
    ttl = config["merge_gate"]["authorization_ttl_seconds"]
    _require(type(ttl) is int and ttl > 0 and issued < expires
             and (expires - issued).total_seconds() <= ttl,
             "Batch authorization has an invalid request window")
    gate_id = None
    if action == "HUMAN_MERGE_HANDOFF":
        _require(gate is not None and contracts is not None
                 and isinstance(observer_registry, dict),
                 "Batch merge handoff requires an exact-head final gate")
        gate_id = validate_batch_final_gate(
            gate, generation, candidate, config, contracts, observer_registry, now=requested_at)
    else:
        _require(gate is None, "Ready authorization cannot be used as batch merge authorization")
    _recheck_authorization_policy(config, accepted_policy_root, policy)
    return {
        "format": "awf-batch-authorization-request-1", "action": action,
        "request_id": request_id, "requested_at": requested_at, "expires_at": expires_at,
        "generation_id": generation["generation_id"], "candidate": copy.deepcopy(candidate),
        "configuration_sha256": fingerprint("batch_configuration", config), "batch_gate_id": gate_id,
        **policy,
    }


def render_batch_authorization(request):
    """Sign every batch request field in a separate, non-source grammar."""
    if (not isinstance(request, dict)
            or request.get("format") != "awf-batch-authorization-request-1"
            or request.get("action") not in {"MARK_READY", "HUMAN_MERGE_HANDOFF"}):
        raise ValidationError("Not a batch authorization request")
    return ("AWF1.2 AUTHORIZE_BATCH action=" + request["action"]
            + " digest=" + fingerprint("batch_authorization_request", request))


def verify_batch_authorization(request, source_id, generation, candidate, config, *,
                               observer_id, observer_registry, now,
                               gate=None, contracts=None, accepted_policy_root=None):
    """Observe fresh immutable batch approval without consuming or merging it.

    The runtime registry is the trust boundary. Source IDs are locators, never
    approval payloads. Neither a source review nor a ready request can stand in
    for the separately signed final-gate-bound human merge handoff.
    """
    from .merge_train import _require, _identifier, _registered_observation
    policy = _authorization_owner_policy(config, accepted_policy_root)
    fields = {"format", "action", "request_id", "requested_at", "expires_at",
              "generation_id", "candidate", "configuration_sha256", "batch_gate_id"}
    _require(isinstance(request, dict) and set(request) == fields | set(policy),
             "Batch authorization request has invalid fields")
    _retained_authorization_policy(request, policy, config["github"]["expected_actor_id"])
    expected = make_batch_authorization_request(
        generation, candidate, config, action=request["action"], request_id=request["request_id"],
        requested_at=request["requested_at"], expires_at=request["expires_at"],
        gate=gate, contracts=contracts, observer_registry=observer_registry,
        accepted_policy_root=accepted_policy_root)
    _retained_authorization_policy(expected, policy, config["github"]["expected_actor_id"])
    _require(request == expected, "Batch authorization request binding differs")
    _identifier(source_id, "batch authorization source_id")
    _require(timestamp(request["requested_at"]) <= timestamp(now) < timestamp(request["expires_at"]),
             "Batch authorization request is expired or from the future")
    if gate is not None:
        from .gates import validate_batch_final_gate
        validate_batch_final_gate(gate, generation, candidate, config, contracts,
                                  observer_registry, now=now)
    observation_request = {
        "operation": "BATCH_AUTHORIZATION", "provider_identity": generation["provider_identity"],
        "generation_id": generation["generation_id"], "candidate": copy.deepcopy(candidate),
        "request": copy.deepcopy(request), "source_id": source_id,
    }
    result, receipt, _ = _registered_observation(
        observer_registry, observer_id, observation_request, now=now,
        max_age_seconds=config["validation"]["max_evidence_age_seconds"])
    result_fields = {"source_id", "actor_id", "created_at", "updated_at", "raw_body",
                     "configuration_sha256", "configuration_status", "candidate", "generation_id"}
    _require(isinstance(result, dict) and set(result) == result_fields,
             "Batch approval observation has invalid fields")
    _require(type(result["actor_id"]) is int and result["actor_id"] in config["merge_gate"]["trusted_owner_ids"],
             "Batch approval actor is not a trusted human owner")
    _require(result["source_id"] == source_id and result["candidate"] == candidate
             and result["generation_id"] == generation["generation_id"]
             and result["configuration_status"] == "ACCEPTED"
             and result["configuration_sha256"] == request["configuration_sha256"]
             and result["raw_body"] == render_batch_authorization(request),
             "Batch approval is not authenticated for the exact request and candidate")
    created = timestamp(result["created_at"])
    _require(result["created_at"] == result["updated_at"]
             and timestamp(request["requested_at"]) <= created <= timestamp(receipt["observed_at"])
             <= timestamp(now), "Batch approval is edited or outside its request window")
    _recheck_authorization_policy(config, accepted_policy_root, policy)
    evidence = _actor_authorization_policy(policy, result["actor_id"])
    return {
        "format": "awf-batch-authorization-1", "decision": "AUTHORIZED",
        "action": request["action"], "request": copy.deepcopy(request),
        "actor_id": result["actor_id"], "source_id": source_id,
        "provider_observation": receipt, "execution_authority": False, "may_merge": False,
        **evidence,
    }


def batch_mark_ready(request, source_id, generation, candidate, config, *,
                     observer_id, observer_registry, now, log_record, mark_ready,
                     accepted_policy_root=None):
    """Log observed approval before a host's conditional exact-head ready call.

    The host must durably log the record and enforce the supplied candidate as
    mutation preconditions. An uncertain mutation/observation raises; it is
    never retried here. This function has no merge or target-ref push operation.
    """
    from .merge_train import _require, _registered_observation
    _require(callable(log_record) and callable(mark_ready),
             "Batch ready requires host logging and conditional mutation adapters")
    try:
        _require(isinstance(request, dict) and request.get("action") == "MARK_READY",
                 "Batch ready requires a separate MARK_READY approval")
        record = verify_batch_authorization(
            request, source_id, generation, candidate, config, observer_id=observer_id,
            observer_registry=observer_registry, now=now, accepted_policy_root=accepted_policy_root)
    except ValidationError as exc:
        record = {"format": "awf-batch-ready-refusal-1", "decision": "REFUSED",
                  "reason": str(exc), "draft": True, "execution_authority": False}
        log_record(copy.deepcopy(record))
        return record
    log_record(copy.deepcopy(record))
    # Logging is a host callback: re-observe after it and before any mutation.
    policy = _authorization_owner_policy(config, accepted_policy_root)
    _retained_authorization_policy(request, policy, config["github"]["expected_actor_id"])
    _retained_authorization_policy(record, policy, record["actor_id"])
    preconditions = {
        "candidate": copy.deepcopy(candidate), "generation_id": generation["generation_id"],
        "authorization_sha256": fingerprint("batch_authorization", record),
    }
    mark_ready(copy.deepcopy(preconditions))
    state_request = dict(preconditions, operation="BATCH_READY_STATE",
                         provider_identity=copy.deepcopy(generation["provider_identity"]))
    result, receipt, _ = _registered_observation(
        observer_registry, observer_id, state_request, now=now,
        max_age_seconds=config["validation"]["max_evidence_age_seconds"])
    _require(result == {"candidate": candidate, "draft": False},
             "Batch mark-ready outcome is unknown or differs from the exact candidate; reconcile without replay")
    return dict(record, status="READY_FOR_CRITIC", draft=False, ready_observation=receipt)


def trusted_owner_ids(config):
    """Return the reviewed numeric owner allowlist or fail closed."""
    try:
        owners = config["merge_gate"]["trusted_owner_ids"]
        automation_actor = config["github"]["expected_actor_id"]
    except (KeyError, TypeError) as exc:
        raise ValidationError(
            "$.merge_gate.trusted_owner_ids and $.github.expected_actor_id: "
            "reviewed owner and automation actor configuration is required"
        ) from exc
    if (not isinstance(owners, list) or not owners
            or any(isinstance(item, bool) or not isinstance(item, int) or item < 1
                   for item in owners)
            or len(owners) != len(set(owners))):
        raise ValidationError(
            "$.merge_gate.trusted_owner_ids: configure unique positive numeric owner IDs"
        )
    if (isinstance(automation_actor, bool) or not isinstance(automation_actor, int)
            or automation_actor < 1):
        raise ValidationError(
            "$.github.expected_actor_id: configure one positive numeric automation actor ID"
        )
    if automation_actor in owners:
        raise ValidationError(
            "The configured automation actor must not be a trusted owner"
        )
    return tuple(owners)


def _authorization_owner_policy(config, accepted_policy_root, *, identity_optional=False,
                                legacy_signer=None, legacy_unsigned=False):
    """A separate rooted path; the public rootless validator is unchanged."""
    from .shared_owner_policy import configured_shared_owner_actor_id, accepted_owner_evidence
    from .shared_owner_policy import _distinct_legacy_signer, _legacy_owner_overlap
    # Only consumers that did not call trusted_owner_ids in the parent opt in:
    # with their distinct signer, or unsigned for an empty collection and for
    # the owner-approved review and queue projections of the owner list. Every
    # other caller keeps its configuration refusal.
    if legacy_unsigned and _legacy_owner_overlap(config):
        return accepted_owner_evidence(accepted_policy_root, config, None,
                                       legacy_unsigned=True)
    if _distinct_legacy_signer(config, legacy_signer):
        return accepted_owner_evidence(accepted_policy_root, config, legacy_signer,
                                       legacy_distinct_signer=True)
    if identity_optional and config.get("github", {}).get("expected_actor_id") is None:
        return accepted_owner_evidence(accepted_policy_root, config, None)
    if accepted_policy_root is None:
        trusted_owner_ids(config)
        configured_shared_owner_actor_id(config)
        return {}
    shared = configured_shared_owner_actor_id(config)
    if shared is None:
        trusted_owner_ids(config)
    return accepted_owner_evidence(accepted_policy_root, config, shared)


def _actor_authorization_policy(policy, actor_id):
    from .shared_owner_policy import SETTING
    if policy and type(actor_id) is int and policy["accepted_owner_policy"][SETTING] == actor_id:
        return copy.deepcopy(policy)
    return {}


def _retained_authorization_policy(record, policy, actor_id):
    from .shared_owner_policy import validate_retained_owner_evidence
    retained = validate_retained_owner_evidence(record, actor_id)
    expected = _actor_authorization_policy(policy, actor_id)
    if retained != expected:
        raise ValidationError("Shared-owner policy changed or retained authorization evidence is missing or altered")
    return expected


def _recheck_authorization_policy(config, accepted_policy_root, policy, *, identity_optional=False,
                                  legacy_signer=None, legacy_unsigned=False):
    if _authorization_owner_policy(config, accepted_policy_root, identity_optional=identity_optional,
                                   legacy_signer=legacy_signer,
                                   legacy_unsigned=legacy_unsigned) != policy:
        raise ValidationError("Shared-owner policy changed before authorization use")


def cap_disposition_record_id(record):
    """Bind a cap disposition identity to its artifact, verdict, and successor."""
    try:
        fields = {
            "critic_artifact_binding": record["critic_artifact_binding"],
            "review_verdict_record_id": record["review_verdict_record_id"],
            "review_verdict_sha256": record["review_verdict_sha256"],
            "successor_ticket": record["successor_ticket"],
        }
    except (KeyError, TypeError) as exc:
        raise ValidationError(
            "Review cap disposition is missing its artifact, verdict, or successor binding"
        ) from exc
    return fingerprint("review-cap-artifact-binding", fields)


def _canonical_uuid(value, field):
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a canonical UUID")
    try:
        parsed = str(uuid.UUID(value))
    except (ValueError, AttributeError) as exc:
        raise ValidationError(f"{field} must be a canonical UUID") from exc
    if parsed != value:
        raise ValidationError(f"{field} must be a canonical UUID")
    return value


def _verify_owner_record_candidate(record, kind, head_sha):
    if kind in {"finding", "cap"}:
        if not isinstance(head_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
            raise ValidationError("Owner disposition candidate head must be a full lowercase Git SHA")
    elif head_sha != "-":
        raise ValidationError("Tier and closure dispositions must use head=-")
    if kind == "finding" and record.get("head_sha") != head_sha:
        raise ValidationError("Finding disposition head differs from the current candidate head")
    elif kind == "cap":
        artifact = record.get("critic_artifact_binding")
        if not isinstance(artifact, dict) or artifact.get("head_sha") != head_sha:
            raise ValidationError("Review cap disposition critic artifact head differs from the current candidate head")
        if record.get("record_id") != cap_disposition_record_id(record):
            raise ValidationError(
                "Review cap disposition record ID does not authenticate its critic artifact and verdict binding"
            )


def make_owner_disposition_request(record, schema, config, *, head_sha,
                                   authorization_request_id=None, accepted_policy_root=None):
    """Render non-authoritative fields for later provider verification."""
    kind = OWNER_KINDS.get(schema)
    if kind is None:
        raise ValidationError("Not an owner disposition record type")
    policy = _authorization_owner_policy(config, accepted_policy_root)
    if not isinstance(record, dict):
        raise ValidationError("Owner disposition request fields must be an object")
    if "owner_source" in record:
        raise ValidationError("A disposition request must precede the owner comment")
    fields = copy.deepcopy(record)
    if policy and fields.get("binding", {}).get("policy_hash") != policy["owner_policy_sha256"]:
        raise ValidationError("Owner disposition request uses a superseded policy")
    from .shared_owner_policy import OWNER_EVIDENCE_FIELDS
    if OWNER_EVIDENCE_FIELDS.intersection(fields):
        _retained_authorization_policy(fields, policy, config["github"]["expected_actor_id"])
    fields.update(copy.deepcopy(policy))
    existing = fields.get("authorization_request_id")
    if existing is not None and authorization_request_id is not None and existing != authorization_request_id:
        raise ValidationError("Disposition authorization request ID conflicts with the supplied request ID")
    request_id = existing or authorization_request_id or str(uuid.uuid4())
    fields["authorization_request_id"] = _canonical_uuid(
        request_id, "authorization_request_id"
    )
    _verify_owner_record_candidate(fields, kind, head_sha)
    expected_text = render_owner_record(fields, kind, head_sha)
    _recheck_authorization_policy(config, accepted_policy_root, policy)
    return {
        "format": "awf-owner-disposition-request-1",
        "record_type": schema,
        "record_id": fields["record_id"],
        "authorization_request_id": request_id,
        "head_sha": head_sha,
        "expected_text": expected_text,
        "disposition_fields": fields,
        "execution_authority": False,
        **copy.deepcopy(policy),
    }


def _ready_request_shape(request):
    required = {"format", "request_id", "role", "action", "repository_id", "pr", "head_sha",
                "requested_at", "expires_at"}
    if not isinstance(request, dict) or set(request) != required:
        raise ValidationError("Ready authorization request has invalid, missing or unexpected fields")
    if (request["format"] != READY_AUTHORIZATION_REQUEST_FORMAT or
            request["role"] not in READY_AUTHORIZATION_ROLES or request["action"] != "MARK_READY"):
        raise ValidationError("Ready authorization request action or role is invalid")
    if (not isinstance(request["request_id"], str) or not request["request_id"].strip() or
            isinstance(request["repository_id"], bool) or not isinstance(request["repository_id"], int) or
            request["repository_id"] < 1 or isinstance(request["pr"], bool) or
            not isinstance(request["pr"], int) or request["pr"] < 1 or
            not isinstance(request["head_sha"], str) or
            not re.fullmatch(r"[0-9a-f]{40}", request["head_sha"])):
        raise ValidationError("Ready authorization request identity or candidate shape is invalid")
    requested = timestamp(request["requested_at"])
    expires = timestamp(request["expires_at"])
    if requested >= expires:
        raise ValidationError("Ready authorization request must expire after it is issued")
    return requested, expires


def make_ready_authorization_request(*, repository_id, pr, head_sha, role, request_id,
                                     requested_at, expires_at):
    """Create the complete owner-signable request before provider publication."""
    request = {
        "format": READY_AUTHORIZATION_REQUEST_FORMAT,
        "request_id": request_id,
        "role": role,
        "action": "MARK_READY",
        "repository_id": repository_id,
        "pr": pr,
        "head_sha": head_sha,
        "requested_at": requested_at,
        "expires_at": expires_at,
    }
    _ready_request_shape(request)
    return request


def ready_authorization_config_sha256(config):
    """Bind host acceptance to the exact configuration supplied for verification."""
    if not isinstance(config, dict):
        raise ValidationError("Ready authorization configuration must be an object")
    return fingerprint("ready_authorization_config", config)


def ready_authorization_fields(request):
    """Return the exact fields signed by a ready-for-review authorization."""
    _ready_request_shape(request)
    return dict(zip(READY_AUTHORIZATION_ORDER, [request["request_id"], request["action"], request["role"],
        str(request["repository_id"]), str(request["pr"]), request["head_sha"], request["requested_at"],
        request["expires_at"]]))


def render_ready_authorization(request):
    fields = ready_authorization_fields(request)
    if any(not isinstance(value, str) or not value or any(char.isspace() for char in value) or "=" in value
           for value in fields.values()):
        raise ValidationError("Ready authorization field contains unsupported whitespace/delimiter")
    return "AWF1.2 AUTHORIZE_READY " + " ".join(f"{key}={fields[key]}" for key in READY_AUTHORIZATION_ORDER)


def parse_ready_authorization(raw):
    if not isinstance(raw, str) or len(raw) > 4096 or raw != raw.strip() or "\n" in raw or "\r" in raw:
        raise ValidationError("Ready authorization must be one exact unquoted line")
    pieces = raw.split(" ")
    if (len(pieces) != 2 + len(READY_AUTHORIZATION_ORDER) or pieces[0] != "AWF1.2" or
            pieces[1] != "AUTHORIZE_READY"):
        raise ValidationError("Ready authorization grammar mismatch")
    values = {}
    for expected, token in zip(READY_AUTHORIZATION_ORDER, pieces[2:]):
        key, separator, value = token.partition("=")
        if key != expected or separator != "=" or not value or any(character.isspace() for character in value):
            raise ValidationError("Ready authorization field order/value mismatch")
        values[key] = value
    return values


def verify_ready_authorization(record, config, *, pr, head_sha, verify_owner_source=None,
                               accepted_policy_root=None):
    """Verify a trusted, fresh owner/manager authorization for one PR head.

    The schema/template for this new record type is generator-owned.  Until it
    is generated, this function performs closed Python shape validation.  A
    host-injected observer must also re-read the immutable provider object and
    bind an accepted configuration and its trusted observation clock.
    """
    from .shared_owner_policy import OWNER_EVIDENCE_FIELDS, configured_shared_owner_actor_id
    retained_fields = OWNER_EVIDENCE_FIELDS.intersection(record) if isinstance(record, dict) else set()
    required = {"format", "request", "owner_source"} | retained_fields
    if not isinstance(record, dict) or set(record) != required:
        raise ValidationError("Ready authorization has invalid, missing or unexpected fields")
    if record["format"] != READY_AUTHORIZATION_FORMAT:
        raise ValidationError("Ready authorization format is invalid")
    request = record["request"]
    requested_at, expires_at = _ready_request_shape(request)

    source = record["owner_source"]
    source_fields = {"channel", "comment_id", "actor_id", "actor_login", "repository_id", "pr_number",
                     "created_at", "updated_at", "raw_body", "raw_body_sha256"}
    if not isinstance(source, dict) or set(source) != source_fields:
        raise ValidationError("Ready authorization source has invalid, missing or unexpected fields")
    if (source["channel"] != "github_pr_comment" or isinstance(source["comment_id"], bool) or
            not isinstance(source["comment_id"], int) or source["comment_id"] < 1 or
            isinstance(source["actor_id"], bool) or not isinstance(source["actor_id"], int) or
            source["actor_id"] < 1 or not isinstance(source["actor_login"], str) or
            not source["actor_login"].strip() or not isinstance(source["raw_body"], str) or
            not isinstance(source["raw_body_sha256"], str) or
            not re.fullmatch(r"[0-9a-f]{64}", source["raw_body_sha256"])):
        raise ValidationError("Ready authorization source identity or integrity shape is invalid")
    timestamp(source["created_at"])
    timestamp(source["updated_at"])

    try:
        repository_id = config["github"]["repository_id"]
        trusted_owner_ids = config["merge_gate"]["trusted_owner_ids"]
        ttl = config["merge_gate"]["authorization_ttl_seconds"]
    except (KeyError, TypeError) as exc:
        raise ValidationError("Ready authorization requires reviewed repository and owner configuration") from exc
    if (isinstance(repository_id, bool) or not isinstance(repository_id, int) or repository_id < 1 or
            not isinstance(trusted_owner_ids, list) or isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1):
        raise ValidationError("Ready authorization configuration is invalid")
    from .shared_owner_policy import _detach_legacy_record, _require_detached_unchanged
    supplied, record = record, _detach_legacy_record(config, record)
    request, source = record["request"], record["owner_source"]
    # Preserve the original shape/configuration refusals before policy admission.
    # Older host configurations without automation identity cannot opt out.
    policy = _authorization_owner_policy(config, accepted_policy_root, identity_optional=True,
                                         legacy_signer=source["actor_id"])
    evidence = _retained_authorization_policy(record, policy, source["actor_id"])
    if source["actor_id"] not in trusted_owner_ids:
        raise ValidationError("Ready authorization uses an untrusted numeric owner/manager identity")
    if request["repository_id"] != repository_id or source["repository_id"] != repository_id:
        raise ValidationError("Ready authorization came from a different repository")
    if request["pr"] != pr or request["head_sha"] != head_sha:
        raise ValidationError("Ready authorization references a different PR or head")
    if source["pr_number"] != pr:
        raise ValidationError("Ready authorization comment came from a different PR")
    if source["created_at"] != source["updated_at"]:
        raise ValidationError("Edited ready authorization comments are invalid; create a new authorization")
    if sha256(source["raw_body"].encode("utf-8")) != source["raw_body_sha256"]:
        raise ValidationError("Ready authorization raw-body digest mismatch")
    if parse_ready_authorization(source["raw_body"]) != ready_authorization_fields(request):
        raise ValidationError("Raw ready authorization and recorded fields disagree")
    created_at = timestamp(source["created_at"])
    if created_at < requested_at or created_at >= expires_at:
        raise ValidationError("Ready authorization comment is outside its pre-issued request window")
    if (expires_at - requested_at).total_seconds() > ttl:
        raise ValidationError("Ready authorization request exceeds the configured authorization lifetime")
    if not callable(verify_owner_source):
        raise ValidationError("Ready authorization requires authenticated provider observation")

    config_sha256 = ready_authorization_config_sha256(config)
    observation_request = {
        "purpose": "MARK_PR_READY",
        "request_id": request["request_id"],
        "repository_id": repository_id,
        "pr": pr,
        "head_sha": head_sha,
        "raw_body_sha256": source["raw_body_sha256"],
        "configuration_sha256": config_sha256,
    }
    try:
        observed = verify_owner_source(copy.deepcopy(source), copy.deepcopy(observation_request))
    except Exception as exc:
        raise ValidationError("Ready authorization provider observation failed") from exc
    expected_observation = {
        "status", "source_id", "actor_id", "actor_login", "repository_id", "pr_number",
        "created_at", "updated_at", "raw_body_sha256", "observed_at", "configuration_status",
        "configuration_sha256",
    }
    if not isinstance(observed, dict) or set(observed) != expected_observation:
        raise ValidationError("Ready authorization provider observation has invalid fields")
    observed = _detach_legacy_record(config, observed)
    for field in ("actor_id", "actor_login", "repository_id", "pr_number", "created_at", "updated_at",
                  "raw_body_sha256"):
        if observed[field] != source[field]:
            raise ValidationError("Ready authorization provider observation differs from the recorded source")
    if (observed["status"] != "VERIFIED" or not isinstance(observed["source_id"], str) or
            not observed["source_id"].strip() or observed["configuration_status"] != "ACCEPTED" or
            observed["configuration_sha256"] != config_sha256):
        raise ValidationError("Ready authorization provider/configuration observation is not accepted")
    observed_at = timestamp(observed["observed_at"])
    if observed_at < timestamp(source["updated_at"]) or observed_at >= expires_at:
        raise ValidationError("Ready authorization trusted observation time is outside the request window")
    if ready_authorization_config_sha256(config) != config_sha256:
        raise ValidationError("Ready authorization configuration changed during provider observation")
    _recheck_authorization_policy(config, accepted_policy_root, policy, identity_optional=True,
                                  legacy_signer=source["actor_id"])
    _require_detached_unchanged(supplied, record)
    return {"action": "MARK_READY", "role": request["role"], "actor_id": source["actor_id"],
            "actor_login": source["actor_login"], "source_id": observed["source_id"],
            "observed_at": observed["observed_at"], "configuration_sha256": config_sha256,
            "raw_body_sha256": source["raw_body_sha256"], "record_consistent": True,
            "live_source_verified": True, "configuration_accepted": True,
            "trusted_time_verified": True, "execution_authority": False, **evidence}


def owner_fields(record, kind, head_sha):
    if kind not in OWNER_KINDS.values():
        raise ValidationError("Unknown owner record kind")
    if kind == "finding":
        decision, subject = record["decision"], record["finding_id"]
        head = record["head_sha"]
    elif kind == "cap":
        ids = sorted(record["open_finding_ids"])
        if any("+" in item or "/" in item or ":" in item for item in ids):
            raise ValidationError("Finding IDs in a cap disposition cannot contain '+', '/' or ':'")
        # Bind the cap answered and any RESCOPE successor into the signed text.
        decision = record["decision"]
        successor = (quote(record["successor_ticket"], safe="")
                     if record["successor_ticket"] is not None else "-")
        subject = (f"{record['cycles']}/{record['cap_extensions']}:"
                   + ("+".join(ids) if ids else "none") + f"/{successor}")
        head = head_sha
    elif kind == "tier":
        decision, subject, head = f"{record['from_tier']}-to-{record['to_tier']}", record["contract_id"], head_sha
    else:
        decision, subject, head = record["closure_kind"], record["merge_result_id"], head_sha
    return dict(zip(OWNER_ORDER, [kind, record["record_id"], record["authorization_request_id"], decision, subject, head,
                                  record["binding"]["contract_hash"], record["binding"]["project_id"]]))


def render_owner_record(record, kind, head_sha):
    fields = owner_fields(record, kind, head_sha)
    if any(not value or any(char.isspace() for char in value) or "=" in value for value in fields.values()):
        raise ValidationError("Owner record field contains unsupported whitespace/delimiter")
    return "AWF1.2 DISPOSE " + " ".join(f"{key}={fields[key]}" for key in OWNER_ORDER)


def parse_owner_text(raw):
    if not isinstance(raw, str) or len(raw) > 4096 or raw != raw.strip() or "\n" in raw or "\r" in raw:
        raise ValidationError("Owner record must be one exact unquoted line")
    pieces = raw.split(" ")
    if len(pieces) != 2 + len(OWNER_ORDER) or pieces[0] != "AWF1.2" or pieces[1] != "DISPOSE":
        raise ValidationError("Owner record grammar mismatch")
    values = {}
    for expected, token in zip(OWNER_ORDER, pieces[2:]):
        key, separator, value = token.partition("=")
        if key != expected or separator != "=" or not value or any(c.isspace() for c in value):
            raise ValidationError("Owner record field order/value mismatch")
        values[key] = value
    return values


def verify_owner_record(record, schema, config, contracts, now, *, head_sha, binding,
                        runs=None, excluded_contexts=(), excluded_producers=(),
                        allow_historical_finding=False, accepted_policy_root=None):
    """Authenticate the shape, digest, grammar, trusted actor and producer of an owner record.

    Offline verification establishes consistency; the trusted host verifies the live comment.
    """
    kind = OWNER_KINDS.get(schema)
    if kind is None:
        raise ValidationError("Not an owner record schema")
    policy = _authorization_owner_policy(config, accepted_policy_root)
    contracts.validate(schema, record)
    historical_finding = (allow_historical_finding and kind == "finding"
                          and record.get("head_sha") != head_sha)
    historical_binding_matches = (historical_finding
        and all(record["binding"].get(key) == value
                for key, value in binding.items() if key != "candidate_id"))
    if record["binding"] != binding and not historical_binding_matches:
        raise ValidationError(f"{schema} binding differs from the evaluated candidate")
    signed_head = head_sha
    if historical_finding:
        # A head change voids a finding disposition; it does not erase the
        # authenticated historical record.  Verify the exact head the owner
        # signed, then let review_policy.effective_dispositions ignore it.
        signed_head = record.get("head_sha")
    _verify_owner_record_candidate(record, kind, signed_head)
    source = record["owner_source"]
    evidence = _retained_authorization_policy(record, policy, source["actor_id"])
    if policy and record["binding"]["policy_hash"] != policy["owner_policy_sha256"]:
        raise ValidationError("Owner disposition uses a superseded policy")
    if source["actor_id"] not in config["merge_gate"]["trusted_owner_ids"]:
        raise ValidationError(f"{schema}: untrusted numeric owner identity {source['actor_id']}")
    if sha256(source["raw_body"].encode("utf-8")) != source["raw_body_sha256"]:
        raise ValidationError(f"{schema}: raw-body digest mismatch")
    fields = parse_owner_text(source["raw_body"])
    if fields != owner_fields(record, kind, signed_head):
        raise ValidationError(f"{schema}: raw owner text and recorded fields disagree")
    if timestamp(source["created_at"]) > timestamp(record["created_at"]):
        raise ValidationError(f"{schema}: comment postdates its record")
    if source.get("updated_at", source["created_at"]) != source["created_at"]:
        raise ValidationError(f"{schema}: edited owner comments are invalid; record a new comment")
    if not historical_finding:
        fresh(record["created_at"], now, config["validation"]["max_evidence_age_seconds"])
    if runs is not None:
        run = runs.get(record["run_id"])
        if run is None or run["role"] != "verifier" or run["producer_id"] != record["producer_id"]:
            raise ValidationError(f"{schema}: producer is not a registered verifier run")
        excluded_contexts, excluded_producers = set(excluded_contexts or ()), set(excluded_producers or ())
        if run["context_id"] in excluded_contexts or run["producer_id"] in excluded_producers:
            raise ValidationError(f"{schema}: verifier shares an implementation or review context or producer")
        # Follow the parent chain: a child of an excluded run is not independent.
        seen, parent = set(), run.get("parent_run_id")
        while parent is not None and parent not in seen:
            seen.add(parent)
            ancestor = runs.get(parent)
            if ancestor is None:
                raise ValidationError(f"{schema}: verifier lineage names an unregistered run")
            if ancestor["context_id"] in excluded_contexts or ancestor["producer_id"] in excluded_producers:
                raise ValidationError(f"{schema}: verifier descends from an implementation or review run")
            parent = ancestor.get("parent_run_id")
    _recheck_authorization_policy(config, accepted_policy_root, policy)
    return {"kind": kind, "decision": fields["decision"], "expected_text": source["raw_body"],
            "authorization_request_id": record["authorization_request_id"],
            "record_consistent": True, "live_source_verified": False,
            "execution_authority": False, **evidence}


def verify_webhook(secret: bytes, body: bytes, signature: str, delivery_id: str):
    if not isinstance(secret, bytes) or len(secret) < 32:
        raise ValidationError("Webhook secret must contain at least 32 bytes")
    if len(body) > 8 * 1024 * 1024:
        raise ValidationError("Webhook exceeds configured size limit")
    if not re.fullmatch(r"sha256=[0-9a-f]{64}", signature or ""):
        raise ValidationError("Missing/invalid webhook signature")
    if str(uuid.UUID(delivery_id)) != delivery_id:
        raise ValidationError("Delivery identity must be a canonical UUID")
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise ValidationError("Webhook signature does not match raw bytes")
    return loads(body.decode("utf-8"))
