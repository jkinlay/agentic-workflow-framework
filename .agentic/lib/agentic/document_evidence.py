"""Provider-neutral document/decision and evidence ports (AWF-323).

Only the controller apply closure issues transient capabilities. Host callbacks
are trusted dependencies, never candidate fields: accepted default-branch policy,
authenticated immutable source observation, system time and durable atomic state.
No transport, credential resolution, filesystem state or automatic retry lives here.
"""
from copy import deepcopy
from typing import Protocol
from weakref import WeakKeyDictionary

from . import ValidationError
from .canonical import canonical, loads, sha256, timestamp
from . import references


class PreSendRefused(ValidationError):
    """Pure adapter preflight refusal; valid only before capability consumption.

    Ports must consume the capability immediately before ANY backend/effect.
    Only a refusal issued by core capability preflight proves NOT_SENT. An
    adapter-raised exception alone cannot prove that no backend was accessed.
    """


class DocumentPort(Protocol):
    def read(self, reference: dict) -> dict | None: ...
    def write(self, request: dict, content: bytes, *, capability: object) -> dict: ...


class EvidencePort(Protocol):
    def read(self, reference: dict) -> dict | None: ...
    def write(self, request: dict, content: bytes, *, capability: object) -> dict: ...


class Journal(Protocol):
    """Protected host state; methods must be durable, atomic and fail closed.

    begin refuses any prior in-flight/stopped operation in scope; an identical
    OBSERVED operation returns its retained result. finish changes only an INTENT;
    NOT_SENT closes a pure refusal and permits another attempt without a fence.
    consume_signoff atomically claims BOTH request and source IDs, once forever.
    A process crash after begin leaves INTENT, blocking the whole adapter scope.
    """
    def begin(self, operation_id: str, scope: str, intent: dict) -> dict | None: ...
    def finish(self, operation_id: str, status: str, result: dict) -> None: ...
    def consume_signoff(self, request_id: str, source_id: str, evidence: dict) -> bool: ...


def _require(condition, reason):
    if not condition:
        raise ValidationError(reason)


def _snapshot(value):
    return loads(canonical(value).decode("utf-8"))


def _result(reason=None, **extra):
    return dict(status="UNVERIFIED" if reason else "VERIFIED", reason_code=reason,
                execution_authority=False, **extra)


def validate_metadata(record):
    """Apply the existing shared credential grammar to decoded port metadata."""
    from .child_process import contains_credentials, contains_machine_log_credentials

    def check(value):
        if isinstance(value, str):
            if contains_credentials(value) or contains_machine_log_credentials(value):
                raise ValidationError("Reference metadata contains refused credentials")
        elif isinstance(value, dict):
            for key, child in value.items():
                check(key)
                check(child)
        elif isinstance(value, list):
            for child in value:
                check(child)
    check(record)


def settings(config):
    value = _snapshot(config.get("document_evidence", {}))
    defaults = dict(document=dict(enabled=False, adapter_id=None),
        evidence=dict(enabled=False, adapter_id=None), responsible_reviewer_ids=[],
        signoff_ttl_seconds=900)
    _require(isinstance(value, dict) and set(value) <= set(defaults), "Invalid port settings")
    for name in ("document", "evidence"):
        item = value.get(name, defaults[name])
        _require(isinstance(item, dict) and set(item) <= {"enabled", "adapter_id"}
                 and type(item.get("enabled", False)) is bool, "Invalid adapter setting")
        item = dict(defaults[name], **item)
        if item["adapter_id"] is not None:
            validate_metadata(item["adapter_id"])
            import re
            _require(isinstance(item["adapter_id"], str) and
                     re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", item["adapter_id"]),
                     "Adapter identity must be a logical identifier")
        _require(not item["enabled"] or item["adapter_id"] is not None,
                 "Enabled adapter requires reviewed identity")
        defaults[name] = item
    reviewers = value.get("responsible_reviewer_ids", [])
    _require(isinstance(reviewers, list) and all(type(actor) is int and actor > 0 for actor in reviewers)
             and len(set(reviewers)) == len(reviewers), "Invalid responsible reviewer identities")
    ttl = value.get("signoff_ttl_seconds", 900)
    _require(type(ttl) is int and 0 < ttl <= 900, "Invalid sign-off lifetime")
    defaults.update(responsible_reviewer_ids=reviewers, signoff_ttl_seconds=ttl)
    return defaults


def _reference(record):
    record = _snapshot(record)
    references.validate(record)
    validate_metadata(record)
    _require(record["system"] in {"document", "evidence"}, "Unsupported port system")
    return record


def _target(record):
    return {key: record[key] for key in ("system", "revision", "digest_sha256")} | {
        "identity": record.get("adopted_key", record["identity"])}


def operation_id(reference, config):
    """Bind exact approved target/content and accepted configuration bytes."""
    return sha256(canonical(["awf-document-evidence-1", _target(_reference(reference)), config]))


def provisional(reference, local_id):
    record = _reference(reference)
    record.pop("adopted_key", None)
    record.update(identity={"provisional_id": "urn:awf:provisional:" + local_id}, provisional=True)
    return _reference(record)


def read_reference(reference, adapters, config):
    record = _reference(reference)
    if not settings(config)[record["system"]]["enabled"]:
        return _result("ADAPTER_DISABLED")
    adapter = adapters.get(record["system"])
    if adapter is None:
        return _result("ADAPTER_UNAVAILABLE")
    return references.verify(record, adapter.read)


def signoff_request(reference, request_id, config, issued_at, expires_at):
    record = _reference(reference)
    _require(record["system"] == "document" and not record["provisional"],
             "Sign-off requires an exact native document revision")
    request = dict(request_id=request_id, reference=record, issued_at=issued_at,
        expires_at=expires_at, configuration_sha256=sha256(canonical(config)), execution_authority=False)
    references._shape("document-signoff-request", request)
    validate_metadata(request)
    duration = (timestamp(expires_at) - timestamp(issued_at)).total_seconds()
    _require(0 < duration <= settings(config)["signoff_ttl_seconds"], "Invalid sign-off request window")
    return request


def signoff_text(request):
    references._shape("document-signoff-request", request)
    return "AWF1.2 APPROVE_REVISION digest=" + sha256(canonical(request))


def _check_signoff(request, source_id, reference, *, accepted_config, observe, clock):
    """Authenticate exact unedited human approval without consuming its IDs.

    Like authorization.verify_record, bind raw text/digest, identity, revision,
    policy and a pre-issued expiring request. Requires a host-authenticated
    observation and system clock; callers atomically consume the returned claim.
    Candidate-supplied observation/time/acceptance is never read.
    """
    try:
        request, reference = _snapshot(request), _reference(reference)
        config = _snapshot(accepted_config())
        options = settings(config)
        expected = signoff_request(reference, request["request_id"], config,
                                   request["issued_at"], request["expires_at"])
        _require(request == expected, "Sign-off binding differs")
        now = timestamp(clock())
        _require(timestamp(request["issued_at"]) <= now < timestamp(request["expires_at"]),
                 "Sign-off request expired or from future")
        source = _snapshot(observe(source_id))
        references._shape("document-signoff-observation", source)
        validate_metadata(source)
        now = timestamp(clock())
        _require(timestamp(request["issued_at"]) <= now < timestamp(request["expires_at"]),
                 "Sign-off expired during observation")
        owners = config.get("merge_gate", {}).get("trusted_owner_ids", [])
        _require(type(source["actor_id"]) is int and source["actor_id"] in
                 [*owners, *options["responsible_reviewer_ids"]], "Untrusted sign-off actor")
        _require(source["status"] == "VERIFIED" and source["source_id"] == source_id and
                 source["configuration_sha256"] == request["configuration_sha256"],
                 "Sign-off source or accepted configuration differs")
        _require(source["created_at"] == source["updated_at"] and
                 timestamp(request["issued_at"]) <= timestamp(source["created_at"]) <= now,
                 "Sign-off record edited or time invalid")
        _require(source["raw_body"] == signoff_text(request) and
                 sha256(source["raw_body"].encode("utf-8")) == source["raw_body_sha256"],
                 "Sign-off raw text differs")
        _require(_snapshot(accepted_config()) == config, "Accepted sign-off configuration changed")
        # Source identity is provider/configuration-bound; request IDs remain global
        # to prevent moving a consumed request between configured adapters.
        source_key = sha256(canonical([options["document"]["adapter_id"], source_id]))
        claim = (request["request_id"], source_key,
                 dict(request=request, source=source, observed_at=now.isoformat()))
        return _result(request_id=request["request_id"], source_id=source_id,
                       actor_id=source["actor_id"], reference=reference,
                       configuration_sha256=request["configuration_sha256"],
                       expires_at=request["expires_at"], observed_at=now.isoformat()), claim
    except Exception:
        return _result("SIGNOFF_UNVERIFIED"), None


def verify_signoff(request, source_id, reference, *, accepted_config, observe, clock, journal):
    """Authenticate and atomically consume both IDs; no execution authority."""
    verified, claim = _check_signoff(request, source_id, reference,
        accepted_config=accepted_config, observe=observe, clock=clock)
    try:
        _require(claim is not None and journal.consume_signoff(*claim) is True,
                 "Sign-off replay refused")
        return verified
    except Exception:
        return _result("SIGNOFF_UNVERIFIED")


_CAPABILITIES = WeakKeyDictionary()


class _Capability:
    pass


def require_write_capability(capability, request, content, *, system=None):
    try:
        binding = _CAPABILITIES.get(capability)
    except TypeError:
        binding = None
    def refuse():
        error = PreSendRefused("VALIDATION_REFUSED")
        if binding is not None:
            # Retain the exact core-issued exception, not an adapter assertion.
            # Doc 57 requires pure checks before the effect boundary below.
            binding[3] = error
        raise error from None

    if not (binding is not None and binding[0] == canonical(request)
            and binding[1] == sha256(content)
            and (system is None or request["reference"]["system"] == system)):
        refuse()
    # Pure adapter checks and journal admission precede the single-use claim.
    # A replay refusal leaves this capability unconsumed and closes NOT_SENT.
    if binding[2] is not None:
        try:
            _require(binding[2]() is True, "Sign-off replay refused")
        except Exception:
            refuse()
    # The one-way effect boundary: adapters perform all pure checks first and
    # cannot classify a backend exception as a pre-send refusal after this pop.
    _CAPABILITIES.pop(capability)


def build_controller_apply(adapters, journal: Journal, *, accepted_config, clock,
                           approve, observe_signoff):
    """Bind trusted controller dependencies; expose no capability issuer.

    approve(operation_id, approval_locator) must independently admit this exact
    operation under accepted governance. A truthy candidate record is insufficient.
    journal must live outside workers and fence the whole configured adapter scope.
    Reference MemoryJournal is for offline tests only, not durable live execution.
    """
    adapters = dict(adapters)

    def apply(reference, content, approval_locator, *, signoff=None, source_id=None):
        record = _reference(reference)
        try:
            config = _snapshot(accepted_config())
        except OSError:
            return _result("VALIDATION_REFUSED")
        system = record["system"]
        option = settings(config)[system]
        _require(type(content) is bytes and sha256(content) == record["digest_sha256"],
                 "Write content differs from approved digest")
        if not option["enabled"] or system not in adapters:
            local = provisional(record, operation_id(record, config))
            return dict(status="PROVISIONAL", reference=local, execution_authority=False)
        _require(not record["provisional"], "Adopt provisional record explicitly before publication")
        identity = operation_id(record, config)
        scope = sha256(canonical([system, option["adapter_id"]]))
        try:
            _require(adapters[system].system == system, "Wrong write adapter")
            _require(approve(identity, approval_locator) is True, "Controller approval not verified")
            _require(_snapshot(accepted_config()) == config, "Accepted write configuration changed")
            request = dict(operation_id=identity, reference=record)
            references._shape("document-evidence-write", request)
            if system == "document":
                verified, claim = _check_signoff(signoff, source_id, record,
                    accepted_config=accepted_config, observe=observe_signoff, clock=clock)
                _require(verified["status"] == "VERIFIED", "Document sign-off UNVERIFIED")
            _require(_snapshot(accepted_config()) == config, "Accepted write configuration changed")
            _require(approve(identity, approval_locator) is True, "Controller approval revoked")
            if system == "document":
                _require(timestamp(clock()) < timestamp(verified["expires_at"]),
                         "Sign-off expired before publication")
        except Exception:
            # No backend call or retained intent exists: a later valid approval
            # can proceed. Only post-send uncertainty fences the adapter scope.
            return _result("VALIDATION_REFUSED")
        intent = dict(operation_id=identity, scope=scope, reference=record, status="INTENT")
        try:
            cached = journal.begin(identity, scope, _snapshot(intent))
        except ValidationError:
            return _result("VALIDATION_REFUSED")
        except OSError:
            # Preserve the admission exception API without host diagnostics.
            # No capability has been issued and no backend can have been called.
            raise OSError("VALIDATION_REFUSED") from None
        if cached is not None:
            return _snapshot(cached)
        capability = _Capability()
        observed = False
        sent = False
        try:
            consume = (lambda: journal.consume_signoff(*claim)) if system == "document" else None
            _CAPABILITIES[capability] = [canonical(request), sha256(content), consume, None]
            sent = True
            receipt = adapters[system].write(deepcopy(request), content, capability=capability)
            _require(capability not in _CAPABILITIES, "Adapter did not consume write capability")
            expected_receipt = {key: record[key] for key in ("identity", "revision", "digest_sha256")}
            matched = canonical(receipt) == canonical(expected_receipt)
            result = references.verify(record, adapters[system].read)
            observed = True
            if not matched or result["status"] != "VERIFIED":
                result = _result("READBACK_MISMATCH")
            else:
                result = _result(reference=record)
                if system == "evidence":
                    result.update(uri=record["identity"]["uri"], sha256=record["digest_sha256"])
            journal.finish(identity, "OBSERVED" if result["status"] == "VERIFIED" else "STOPPED", result)
            return _snapshot(result)
        except Exception as error:
            binding = _CAPABILITIES.get(capability)
            if binding is not None and binding[3] is error:
                result = _result("VALIDATION_REFUSED")
                try:
                    journal.finish(identity, "NOT_SENT", result)
                except Exception:
                    # No effect occurred; failed completion leaves INTENT fenced.
                    pass
                return result
            if sent and not observed:
                # Even a throwing write receives a pinned read-back attempt.
                # It remains UNKNOWN regardless of that observation; never retry.
                references.verify(record, adapters[system].read)
            # An INTENT remains a permanent fence even when recording STOPPED
            # itself fails. Raw provider diagnostics/content are never retained.
            result = _result("UNKNOWN_OUTCOME")
            try:
                journal.finish(identity, "STOPPED", result)
            except Exception:
                pass
            return result
        finally:
            _CAPABILITIES.pop(capability, None)
    return apply
