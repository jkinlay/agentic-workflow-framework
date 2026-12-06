"""Strict serialization, timestamp parsing, and domain-separated fingerprints.

AWF-C14N-1 is intentionally not RFC 8785: floating-point JSON numbers are
forbidden. Strings preserve codepoints; requirement normalization is explicit.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from . import ValidationError
from .safeio import snapshot_file

MAX_DOCUMENT_BYTES = 8 * 1024 * 1024


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            from .child_process import sanitize_validation_message
            raise ValidationError("Duplicate mapping key: " + sanitize_validation_message(key))
        result[key] = value
    return result


def validate_value(value: Any, depth=0):
    if depth > 64:
        raise ValidationError("Document nesting exceeds 64 levels")
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValidationError("Mapping keys must be strings")
            validate_value(key, depth + 1)
            validate_value(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            validate_value(child, depth + 1)
    elif isinstance(value, str):
        try:
            value.encode("utf-8", errors="strict")
        except UnicodeError:
            pass
        else:
            return
        # Raising outside the handler drops both the raw cause and context.
        raise ValidationError("Invalid Unicode scalar value") from None
    elif value is None or isinstance(value, bool):
        pass
    elif isinstance(value, int):
        if abs(value) > 2**53 - 1:
            raise ValidationError("Integer exceeds interoperable JSON range")
    else:
        raise ValidationError("Only JSON values with integer numbers are supported")


def _check_json_nesting(text: str):
    # Bound parser recursion independently of the Python JSON implementation.
    # A root container is depth zero; 65 containers can end in an empty leaf.
    depth = 0
    quoted = escaped = False
    for character in text:
        if quoted:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                quoted = False
        elif character == '"':
            quoted = True
        elif character in "[{":
            depth += 1
            if depth > 65:
                raise ValidationError("Document nesting exceeds 64 levels")
        elif character in "]}":
            depth -= 1


def loads(text: str):
    encoded = None
    try:
        encoded = text.encode("utf-8")
    except UnicodeError:
        pass
    if encoded is None:
        raise ValidationError("Invalid Unicode scalar value") from None
    if len(encoded) > MAX_DOCUMENT_BYTES:
        raise ValidationError("Document exceeds 8 MiB")
    _check_json_nesting(text)
    try:
        value = json.loads(text, object_pairs_hook=_pairs)
    except ValidationError:
        raise
    except (ValueError, RecursionError):
        pass
    else:
        validate_value(value)
        return value
    raise ValidationError("Invalid JSON document") from None


def load(path: Path):
    data = snapshot_file(path, maximum=MAX_DOCUMENT_BYTES).data
    if path.suffix.lower() == ".json":
        text = None
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            pass
        if text is None:
            raise ValidationError("Invalid UTF-8 JSON document") from None
        return loads(text)
    return load_yaml(data)


def load_yaml(data):
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ValidationError("Document exceeds 8 MiB")
    import yaml

    class StrictLoader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            if self.check_event(yaml.AliasEvent):
                raise ValidationError("YAML aliases are not supported")
            return super().compose_node(parent, index)

    def mapping(loader, node):
        return _pairs([(loader.construct_object(k), loader.construct_object(v))
                       for k, v in node.value])

    StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        value = yaml.load(data.decode("utf-8"), Loader=StrictLoader)
    except ValidationError:
        raise
    except (yaml.YAMLError, UnicodeError, RecursionError):
        pass
    else:
        validate_value(value)
        return value
    raise ValidationError("Invalid YAML document") from None


def canonical(value) -> bytes:
    validate_value(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def fingerprint(domain: str, value) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", domain):
        raise ValidationError("Invalid hash domain")
    return hashlib.sha256(b"AWF-C14N-1\0" + domain.encode() + b"\0" + canonical(value)).hexdigest()


def candidate_id(candidate) -> str:
    """Return the AWF-C14N-1 ``candidate`` fingerprint for a candidate object."""
    if not isinstance(candidate, dict):
        raise ValidationError("Candidate must be a JSON object")
    return fingerprint("candidate", candidate)


def reject_git_sha_candidate_id(value):
    """Give the actionable diagnostic for a Git SHA used as ``candidate_id``."""
    if isinstance(value, str) and re.fullmatch(r"[0-9A-Fa-f]{40}", value):
        raise ValidationError("candidate_id is the AWF candidate fingerprint, not a Git SHA")


def reject_git_sha_candidate_ids(value):
    """Find the diagnostic case before schema validation obscures its cause."""
    pending = [value]
    seen = set()
    while pending:
        current = pending.pop()
        if not isinstance(current, (dict, list)) or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, dict):
            reject_git_sha_candidate_id(current.get("candidate_id"))
            pending.extend(current.values())
        else:
            pending.extend(current)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", value
    ):
        raise ValidationError("Timestamp must be RFC3339 with explicit timezone")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        pass
    raise ValidationError("Invalid timestamp value") from None


def jira_timestamp(value: str) -> datetime:
    """Parse Jira observation timestamps without relaxing canonical AWF records."""
    if isinstance(value, str) and re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?[+-]\d{4}", value
    ):
        value = value[:-2] + ":" + value[-2:]
    # fromisoformat normalizes invalid offset minutes; reject them explicitly.
    if isinstance(value, str) and re.search(r"[+-]\d{2}:\d{2}$", value):
        if int(value[-5:-3]) > 23 or int(value[-2:]) > 59:
            raise ValidationError("Invalid Jira timestamp offset")
    return timestamp(value)


def now_text():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def fresh(observed: str, now: str, max_age_seconds: int, skew_seconds=30):
    age = (timestamp(now) - timestamp(observed)).total_seconds()
    if age < -skew_seconds or age > max_age_seconds:
        raise ValidationError("Evidence is stale or implausibly future-dated")


def unique(items, key, label):
    values = [item[key] for item in items]
    if len(set(values)) != len(values):
        raise ValidationError(f"Duplicate {label}")
    return set(values)
