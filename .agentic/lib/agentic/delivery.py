"""Offline delivery terminals. Readers and replay bindings grant no execution.

Revision 4 contracts are new intake. Absent delivery_path in revision 3 means
software_change, without mutating or rehashing the legacy contract.
"""
from copy import deepcopy

from . import ValidationError
from .canonical import canonical, fingerprint, loads, timestamp
from . import references

PATHS = ("software_change", "design_procedure", "operational_acceptance")


def delivery_path(contract):
    path = contract.get("delivery_path", "software_change")
    if not isinstance(path, str) or path not in PATHS:
        raise ValidationError("Declare one delivery_path; split mixed work into ordered linked tickets")
    if "delivery_path" not in contract and contract.get("schema_version", 3) != 3:
        raise ValidationError("New contract requires delivery_path")
    return path


def validate_intake_contract(contract, contracts):
    """Every newly authored contract declares its path, even a legacy-format input."""
    contracts.validate("ticket-contract", contract)
    if "delivery_path" not in contract:
        raise ValidationError("New contract requires delivery_path at intake")
    return delivery_path(contract)


def require_accepted_contract(contract, accepted_contract_hash):
    if accepted_contract_hash != fingerprint("contract", contract):
        raise ValidationError("UNVERIFIED: contract differs from accepted intake digest")


def intake_delivery(config, ticket_key=None):
    """Read a sealed intake path binding; a supplied digest cannot create one."""
    from .review_tiers import runtime_assignment
    runtime = (config or {}).get('_awf_runtime', {}) or {}
    if not isinstance(runtime, dict):
        raise ValidationError('AWF runtime configuration context must be an object')
    assignments = runtime.get('intake_assignments', {})
    if ticket_key is not None and isinstance(assignments, dict) and ticket_key not in assignments:
        return None
    assignment = runtime_assignment(config, ticket_key=ticket_key)
    if assignment is None or 'delivery' not in assignment:
        return None
    value = assignment['delivery']
    import re
    if (not isinstance(value, dict) or set(value) != {'delivery_path', 'contract_hash'}
            or value['delivery_path'] not in PATHS
            or not isinstance(value['contract_hash'], str)
            or re.fullmatch(r'[0-9a-f]{64}', value['contract_hash']) is None):
        raise ValidationError('UNVERIFIED: malformed accepted intake delivery record')
    return deepcopy(value)


def resolved_delivery_path(config, contract, *, ticket_key=None):
    """A reduced lifecycle contract cannot hide an accepted non-software path."""
    intake = intake_delivery(config, ticket_key or contract.get('ticket') or contract.get('issue_id'))
    path = delivery_path(contract)
    if intake is None:
        return path
    if 'delivery_path' in contract and path != intake['delivery_path']:
        raise ValidationError('UNVERIFIED: delivery path differs from accepted intake')
    if 'contract_id' in contract:
        require_accepted_contract(contract, intake['contract_hash'])
    return intake['delivery_path']


def _authorize(reference, role, identity, terminal, contract, contracts, authorization):
    from .authorization import verify_record
    if not isinstance(authorization, dict):
        raise ValidationError("UNVERIFIED: delivery owner authorization required")
    subject = {"contract_hash": fingerprint("contract", contract), "delivery_path": delivery_path(contract),
               "role": role, "identity": identity, "record": deepcopy(reference), "terminal": deepcopy(terminal)}
    key = fingerprint("delivery_subject", subject)
    records = authorization.get("records")
    if not isinstance(records, dict):
        raise ValidationError("UNVERIFIED: delivery authorization records unavailable")
    record = records.get(key)
    if not isinstance(record, dict):
        raise ValidationError("UNVERIFIED: exact delivery sign-off lacks owner authorization")
    try:
        result = verify_record(record, record.get("request"), None, authorization["config"], contracts,
            authorization["now"], delivery_subject=subject, verify_source=authorization.get("verify_source"),
            replay_ledger=authorization.get("replay_ledger"),
            accepted_policy_root=authorization.get("accepted_policy_root"))
    except (KeyError, TypeError):
        raise ValidationError("UNVERIFIED: delivery authorization context unavailable") from None
    if result.get("live_source_verified") is not True or result.get("decision") != "AUTHORIZE":
        raise ValidationError("UNVERIFIED: delivery authorization not verified")


def _same(left, right, reason):
    if canonical(left) != canonical(right):
        raise ValidationError(reason)


def _retained(reference, reader, contracts, schema):
    # Capture the same read that require_verified checks; never read unchecked
    # payload bytes a second time (a mutable reader could change between calls).
    observed = []
    def capture(ref):
        value = deepcopy(reader(ref))
        observed.append(value)
        return deepcopy(value)
    references.require_verified([reference], capture)
    if reference["system"] not in {"awf_state", "evidence"}:
        raise ValidationError("Delivery decision requires retained record bytes")
    try:
        value = loads(observed[0]["content"].decode("utf-8"))
    except (ValueError, TypeError, AttributeError, UnicodeError):
        raise ValidationError("Delivery decision record is unreadable") from None
    try:
        contracts.validate(schema, value)
    except ValidationError:
        raise ValidationError("Invalid retained " + schema + " record") from None
    return value


def _current_document(document, observer):
    try:
        current = deepcopy(observer(deepcopy(document)))
    except Exception:
        raise ValidationError("Current document revision unavailable") from None
    references.validate(current)
    return current


def validate_delivery_closeout(record, contract, contracts, reader, current_document=None, *,
                               accepted_contract_hash=None, authorization=None):
    """Verify a published approval or human acceptance; never execute a scenario.

    current_document is a host-injected read-only latest-revision observer. A
    pinned historical read alone cannot prove no edit followed an agreement.
    """
    if contracts is None or not callable(reader) or not isinstance(contract, dict):
        raise ValidationError("Delivery closeout requires contract, schemas and read-only reader")
    contract, record = deepcopy(contract), deepcopy(record)
    require_accepted_contract(contract, accepted_contract_hash)
    contracts.validate("ticket-contract", contract)
    contracts.validate("delivery-closeout", record)
    path = delivery_path(contract)
    if path == "software_change" or path != record["delivery_path"]:
        raise ValidationError("Closeout delivery_path differs from the contract")
    if contract["disposition"] != "READY":
        raise ValidationError("Delivery closeout requires a READY contract")
    if (contract["closure_standard"]["kind"] == "DECLARED_LIMITATIONS"
            and not contract["closure_standard"]["accepted_limitations"]):
        raise ValidationError("Closure requires attributed limitations")
    for key in ("project_id", "repository_id", "issue_id", "requirements_hash", "policy_hash"):
        _same(record["binding"][key], contract[key], "Delivery contract binding mismatch")
    contract_hash = fingerprint("contract", contract)
    _same(record["binding"]["contract_hash"], contract_hash, "Delivery contract hash mismatch")
    if path == "design_procedure":
        document = record["document"]
        references.require_verified([document], reader)
        if not callable(current_document):
            raise ValidationError("Document closeout needs a fresh current-revision observation")
        current = _current_document(document, current_document)
        _same(current, document, "Later document revision voids agreement")
        reviewers, agreements = [], []
        for ref in record["agreements"]:
            agreement = _retained(ref, reader, contracts, "document-agreement")
            _same(agreement["contract_hash"], contract_hash, "Agreement contract mismatch")
            _same(agreement["document"], document, "Document edit voids agreement")
            _authorize(ref, "reviewer", agreement["reviewer"], document, contract, contracts, authorization)
            reviewers.append(agreement["reviewer"])
            agreements.append(agreement)
        if sorted(reviewers) != sorted(contract["responsible_reviewers"]):
            raise ValidationError("Exact responsible reviewers must agree once each")
        publication = _retained(record["publication"], reader, contracts, "document-publication")
        _same(publication["contract_hash"], contract_hash, "Publication contract mismatch")
        _same(publication["document"], document, "Published revision differs from agreed revision")
        _authorize(record["publication"], "publisher", publication["publisher"], document, contract, contracts, authorization)
        for agreement in agreements:
            if timestamp(agreement["agreed_at"]) > timestamp(publication["published_at"]):
                raise ValidationError("Publication precedes responsible agreement")
        # Re-observe after all reads to refuse an edit during verification.
        _same(_current_document(document, current_document), document, "Document changed during closeout")
        terminal = record["publication"]
    else:
        acceptance = _retained(record["acceptance"], reader, contracts, "acceptance-decision")
        references.validate_acceptance(acceptance)
        if acceptance["decision"] != "ACCEPT":
            raise ValidationError("Acceptance decision must ACCEPT")
        for key in ("build", "environment", "scenario", "decider"):
            _same(acceptance[key], contract["acceptance_scope"][key], "Acceptance scope mismatch")
        run = _retained(record["human_run"], reader, contracts, "human-run")
        _authorize(record["human_run"], "operator", run["operator"], record["acceptance"], contract, contracts, authorization)
        _authorize(record["acceptance"], "decider", acceptance["decider"], record["acceptance"], contract, contracts, authorization)
        _same(run["contract_hash"], contract_hash, "Human run contract mismatch")
        for key in ("build", "environment", "scenario", "evidence"):
            _same(run[key], acceptance[key], "Human run acceptance binding mismatch")
        ids = [item["id"] for item in run["acceptance_criteria"]]
        if len(ids) != len(set(ids)) or sorted(ids) != sorted(ac["id"] for ac in contract["acceptance_criteria"]):
            raise ValidationError("Human run must resolve every acceptance criterion")
        if timestamp(run["executed_at"]) > timestamp(acceptance["decided_at"]):
            raise ValidationError("Acceptance precedes human execution")
        references.require_verified([acceptance["build"], acceptance["scenario"], *acceptance["evidence"]], reader)
        terminal = record["acceptance"]
    return {"record_id": record["record_id"], "delivery_path": path, "status": "VALID",
            "terminal_event": deepcopy(terminal), "working_tree_read": False, "execution_authority": False}
