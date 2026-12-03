"""Offline revision-pinned references. Readers supply observations, never authority.

The injected read-only reader receives a detached validated reference and returns
None (missing) or exactly {identity, revision, content}. Identity is the native
adopted_key when present. No target bytes or reader diagnostics enter results.
"""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
from typing import Protocol

from . import ValidationError
from .canonical import canonical, loads, sha256
from .contracts import Contracts


def snapshot(record):
    """Detach ordinary JSON from callers through immutable canonical bytes.

    Consumers retain this private copy across verification and subsequent use;
    neither caller aliases nor the separately detached reader request can edit it.
    """
    try:
        # canonical() already validates the JSON values. This is an internal
        # round trip, not document ingestion: loads() would impose its file-size
        # limit again after callers have augmented an accepted input record.
        return json.loads(canonical(record))
    except (ValueError, TypeError, RecursionError):
        pass
    raise ValidationError("Reference consumer requires canonical JSON") from None


def validate_metadata(record):
    """Refuse the existing host credential grammars in decoded metadata."""
    from .child_process import (contains_credentials, contains_machine_log_credentials,
                                sanitize_validation_message)
    def check(value):
        if isinstance(value, str):
            if contains_credentials(value) or contains_machine_log_credentials(value):
                raise ValidationError("Reference metadata contains refused credentials: " +
                                      sanitize_validation_message(value))
        elif isinstance(value, dict):
            for key, child in value.items():
                check(key)
                check(child)
        elif isinstance(value, list):
            for child in value:
                check(child)
    check(record)


def precheck_nested_metadata(record):
    """Check references at every depth before an enclosing schema can echo them.

    Containers need not be schema-valid to reach this refusal boundary. The
    canonical value check bounds nesting before this walker is called.
    """
    if isinstance(record, dict):
        if "system" in record and ("identity" in record or "revision" in record):
            validate_metadata(record)
        for key, child in record.items():
            if key == "references":
                validate_metadata(child)
            precheck_nested_metadata(child)
    elif isinstance(record, list):
        for child in record:
            precheck_nested_metadata(child)


class Reader(Protocol):
    """Trusted host port: read only at the supplied identity and pinned revision."""

    def __call__(self, record: dict) -> dict | None: ...


@lru_cache(maxsize=1)
def _contracts():
    return Contracts(Path(__file__).resolve().parents[2] / "schemas")


def _shape(name, record):
    try:
        _contracts().validate(name, record)
    except (ValidationError, ValueError, TypeError, RecursionError):
        pass
    else:
        return
    raise ValidationError("Invalid " + name + "; required binding or safe form refused") from None


def validate(record):
    """Refuse incomplete/unsafe forms; validation is not source verification."""
    _shape("reference-record", record)
    if record["system"] in {"evidence", "awf_state"}:
        if record["revision"]["sha256"] != record["digest_sha256"]:
            raise ValidationError("Revision digest differs from content digest")
    return record


def validate_acceptance(record):
    """Require adopted bindings and distinct evidence; confer no authority."""
    _shape("acceptance-decision", record)
    for reference in [record["build"], record["scenario"], *record["evidence"]]:
        validate(reference)
    return record


def jira_digest(field_set, fields):
    """SHA-256 of AWF-C14N-1 JSON for exactly the named field projection."""
    if (not isinstance(field_set, list) or not field_set or
            any(not isinstance(name, str) for name in field_set) or
            len(set(field_set)) != len(field_set) or not isinstance(fields, dict) or
            any(name not in fields for name in field_set)):
        raise ValidationError("Jira digest needs every named field exactly once")
    return sha256(canonical({name: fields[name] for name in field_set}))


def _bytes_digest(content):
    if not isinstance(content, bytes):
        raise ValidationError("Content must be exact bytes")
    return sha256(content)


def document_digest(content):
    """SHA-256 over exact versioned document bytes; no newline normalization."""
    return _bytes_digest(content)


def evidence_digest(content):
    """SHA-256 over exact artifact bytes."""
    return _bytes_digest(content)


def git_digest(content):
    """SHA-256 of AWF-C14N-1 {commit, tree}, both full lowercase SHA-1 IDs."""
    import re
    if (not isinstance(content, dict) or set(content) != {"commit", "tree"} or
            any(not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{40}", value) is None
                for value in content.values())):
        raise ValidationError("Git content requires full commit and tree IDs")
    return sha256(canonical(content))


def state_digest(content):
    """SHA-256 of AWF-C14N-1 JSON parsed from protected state record bytes."""
    if not isinstance(content, bytes):
        raise ValidationError("State content must be JSON bytes")
    text = None
    try:
        text = content.decode("utf-8")
    except UnicodeError:
        pass
    if text is None:
        raise ValidationError("Invalid UTF-8 state record") from None
    return sha256(canonical(loads(text)))


def content_digest(record, content):
    """Compute the per-system canonical digest without dereferencing anything."""
    system = record["system"]
    if system == "jira":
        return jira_digest(record["revision"]["field_set"], content)
    helpers = {"document": document_digest, "git": git_digest,
               "evidence": evidence_digest, "awf_state": state_digest}
    if system not in helpers:
        raise ValidationError("Unknown reference system")
    return helpers[system](content)


def _result(reason=None):
    return {"status": "UNVERIFIED" if reason else "VERIFIED",
            "reason_code": reason, "execution_authority": False}


def verify(record, reader: Reader):
    """Re-read a pinned revision through the port; fail closed without copying."""
    record = validate(snapshot(record))
    if record["provisional"] and "adopted_key" not in record:
        return _result("PROVISIONAL_UNADOPTED")
    try:
        observed = reader(deepcopy(record))
        if observed is None:
            return _result("TARGET_MISSING")
        if not isinstance(observed, dict) or set(observed) != {"identity", "revision", "content"}:
            return _result("UNREADABLE")
        identity = record.get("adopted_key", record["identity"])
        if (canonical(observed["identity"]) != canonical(identity) or
                canonical(observed["revision"]) != canonical(record["revision"])):
            return _result("REVISION_CHANGED")
        if content_digest(record, observed["content"]) != record["digest_sha256"]:
            return _result("DIGEST_MISMATCH")
        if record["system"] == "git" and observed["content"] != record["revision"]:
            return _result("REVISION_CHANGED")
    except FileNotFoundError:
        return _result("TARGET_MISSING")
    except Exception:
        # Private reader exceptions and malformed content never escape to records.
        return _result("UNREADABLE")
    return _result()


def require_verified(records, reader: Reader):
    """Block the dependent step if any reference fails; empty input also refuses."""
    records = [snapshot(record) for record in records]
    if not records:
        raise ValidationError("Dependent step requires verified references")
    results = [verify(record, reader) for record in records]
    if any(result["status"] != "VERIFIED" for result in results):
        raise ValidationError("Dependent step blocked by UNVERIFIED reference")
    return results


def validate_record_references(name, record):
    """Optional citations must preserve the enclosing record's existing bindings."""
    if "references" not in record:
        return record
    records = record["references"]
    if not isinstance(records, list) or not records:
        raise ValidationError("Present references require a nonempty list")
    for item in records:
        validate(item)
        if name == "closeout-record":
            if item["system"] == "git":
                if item["revision"] != {"commit": record["merge_commit_sha"], "tree": record["merge_tree_sha"]}:
                    raise ValidationError("Reference differs from closeout Git binding")
            elif item["digest_sha256"] not in {bound["sha256"] for bound in record["bound_files"]}:
                raise ValidationError("Reference differs from closeout content digest binding")
        elif name == "final-gate":
            if item["digest_sha256"] not in {
                    bound["result_sha256"] for bound in record["verified_critic_artifact_bindings"]}:
                raise ValidationError("Reference differs from final-gate critic digest binding")
        elif name == "comment-digest-input":
            # This input has no document, artifact or state digest/revision
            # fields. Such citations cannot acquire a binding from the reader.
            identity = item.get("adopted_key", item["identity"])
            if item["system"] == "git":
                if item["revision"] != {"commit": record.get("head_sha"), "tree": record.get("tree_sha")}:
                    raise ValidationError("Reference differs from comment-digest-input Git binding")
                if "repository" in record and identity.get("repository") != record["repository"]:
                    raise ValidationError("Reference differs from comment-digest-input repository binding")
            elif item["system"] == "jira":
                if identity.get("key") != record.get("ticket"):
                    raise ValidationError("Reference differs from comment-digest-input ticket binding")
            else:
                raise ValidationError("Reference has no comment-digest-input binding")
    return record


def require_record_references(name, record, reader: Reader):
    """Re-read optional citations before use; absent citations keep the legacy path."""
    record = snapshot(record)
    if isinstance(record, dict) and "references" in record:
        validate_record_references(name, record)
        require_verified(record["references"], reader)
    return record


def citation_lines(record):
    """Render already verified identities/revisions, never source content."""
    record = snapshot(record)
    for item in record.get("references", []):
        validate(item)
    return ["Reference: " + item["system"] + " " + canonical(item["identity"]).decode("utf-8")
            + " revision=" + canonical(item["revision"]).decode("utf-8")
            + " sha256=" + item["digest_sha256"] for item in record.get("references", [])]


def adopt(provisional, adopted_key, observed_record):
    """Attach an explicit native identity, retaining the original local identity.

    Adoption binds the same revision/digest. It asserts no live verification;
    callers must subsequently use require_verified with their trusted reader.
    """
    validate(provisional)
    validate(observed_record)
    if (not provisional["provisional"] or "adopted_key" in provisional or
            observed_record["provisional"] or "adopted_key" in observed_record or
            observed_record["identity"] != adopted_key or
            any(provisional[key] != observed_record[key]
                for key in ("system", "revision", "digest_sha256"))):
        raise ValidationError("Adoption requires a native observation of the same revision and digest")
    adopted = deepcopy(provisional)
    adopted.update(adopted_key=deepcopy(adopted_key), retrieved_at=observed_record["retrieved_at"],
                   observer=observed_record["observer"])
    return validate(adopted)
