"""Environment construction for every AWF child process."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from dataclasses import dataclass
import hashlib
import threading
from types import MappingProxyType


PROVIDER_API_KEY_ENV_VARS = frozenset({
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "AZURE_OPENAI_API_KEY",
    "CODEX_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
})
HOST_AUTH_ENV_VARS = frozenset({"GH_TOKEN", "GITHUB_TOKEN"})
_CREDENTIAL_NAME_MARKERS = ('TOKEN', 'PASSWORD', 'PASSWD', 'SECRET', 'API_KEY',
                            'APIKEY', 'ACCESS_KEY', 'PRIVATE_KEY', 'CREDENTIAL')
_CREDENTIAL_SERVICE_NAMES = ('JIRA', 'ATLASSIAN')


def safe_adapter_env(*credential_envs):
    """Shared adapter/refresh exclusions, retaining checkout Git authentication."""
    result = dict(os.environ)
    excluded = {name.upper() for name in credential_envs if name}
    for key in tuple(result):
        normalized = key.upper()
        if (normalized in excluded
                or any(service in normalized for service in _CREDENTIAL_SERVICE_NAMES)
                or any(marker in normalized for marker in _CREDENTIAL_NAME_MARKERS)):
            result.pop(key, None)
    result['GH_PROMPT_DISABLED'] = '1'
    result['GIT_TERMINAL_PROMPT'] = '0'
    return result


_ENVIRONMENT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MAX_CONFIG_BYTES = 1024 * 1024
_DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "PROJECT_CONFIG.yaml"

_MIB = 1024 * 1024


class ChildProcessPolicyError(ValueError):
    """A closed runner policy or its shared budget was violated."""


@dataclass(frozen=True)
class RunnerPolicy:
    """Immutable resource policy for one class of owned child operation."""

    name: str
    stdin_limit: int
    stdout_limit: int
    stderr_limit: int
    aggregate_output_limit: int
    watched_file_limit: int
    timeout: float
    operation_budget: int

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name:
            raise ChildProcessPolicyError("RUNNER_POLICY: name must be non-empty text")
        integer_values = (
            self.stdin_limit,
            self.stdout_limit,
            self.stderr_limit,
            self.aggregate_output_limit,
            self.watched_file_limit,
            self.operation_budget,
        )
        if any(type(value) is not int or value < 0 for value in integer_values):
            raise ChildProcessPolicyError("RUNNER_POLICY: caps must be non-negative integers")
        if (not isinstance(self.timeout, (int, float)) or isinstance(self.timeout, bool)
                or self.timeout <= 0):
            raise ChildProcessPolicyError("RUNNER_POLICY: timeout must be positive")
        if self.aggregate_output_limit > self.stdout_limit + self.stderr_limit:
            raise ChildProcessPolicyError(
                "RUNNER_POLICY: aggregate cap cannot exceed the channel caps")
        if self.operation_budget < self.aggregate_output_limit:
            raise ChildProcessPolicyError(
                "RUNNER_POLICY: operation budget cannot be smaller than one operation")

    @property
    def operation_budget_limit(self):
        return self.operation_budget

    def make_budget(self, name=None, *, operation_limit=None):
        """Create mutable accounting without making the policy itself mutable."""
        return OperationBudget(
            name or self.name,
            byte_limit=self.operation_budget,
            operation_limit=operation_limit,
        )


GIT_RUNNER_POLICY = RunnerPolicy(
    "git", _MIB, 32 * _MIB, 32 * _MIB, 32 * _MIB, 32 * _MIB, 300, 64 * _MIB)
HOST_PROVIDER_RUNNER_POLICY = RunnerPolicy(
    "host-provider", _MIB, 8 * _MIB, _MIB, 8 * _MIB, 8 * _MIB, 120, 8 * _MIB)
CODEX_LOG_RUNNER_POLICY = RunnerPolicy(
    "codex-log", _MIB, 32 * _MIB, 8 * _MIB, 32 * _MIB, 32 * _MIB, 3600, 64 * _MIB)
STREAMING_RUNNER_POLICY = RunnerPolicy(
    "streaming", _MIB, 8 * _MIB, 8 * _MIB, 8 * _MIB, 8 * _MIB, 300, 64 * _MIB)

# Aliases keep policy selection readable without making the mapping mutable.
GIT_POLICY = GIT_RUNNER_POLICY
HOST_PROVIDER_POLICY = HOST_PROVIDER_RUNNER_POLICY
CODEX_LOG_POLICY = CODEX_LOG_RUNNER_POLICY
STREAMING_POLICY = STREAMING_RUNNER_POLICY
RUNNER_POLICIES = MappingProxyType({
    policy.name: policy for policy in (
        GIT_RUNNER_POLICY,
        HOST_PROVIDER_RUNNER_POLICY,
        CODEX_LOG_RUNNER_POLICY,
        STREAMING_RUNNER_POLICY,
    )
})


class OperationBudget:
    """Thread-safe, non-resettable accounting shared by related operations."""

    def __init__(self, name, *, byte_limit, operation_limit=None):
        if not isinstance(name, str) or not name:
            raise ChildProcessPolicyError("OPERATION_BUDGET: name must be non-empty text")
        if type(byte_limit) is not int or byte_limit < 0:
            raise ChildProcessPolicyError("OPERATION_BUDGET: byte limit is invalid")
        if (operation_limit is not None
                and (type(operation_limit) is not int or operation_limit < 1)):
            raise ChildProcessPolicyError("OPERATION_BUDGET: operation limit is invalid")
        self._name = name
        self._byte_limit = byte_limit
        self._operation_limit = operation_limit
        self._consumed_bytes = 0
        self._operations = 0
        self._lock = threading.Lock()

    @property
    def name(self):
        return self._name

    @property
    def byte_limit(self):
        return self._byte_limit

    @property
    def consumed_bytes(self):
        with self._lock:
            return self._consumed_bytes

    @property
    def remaining_bytes(self):
        with self._lock:
            return self._byte_limit - self._consumed_bytes

    @property
    def operations(self):
        with self._lock:
            return self._operations

    def start_operation(self):
        with self._lock:
            if (self._operation_limit is not None
                    and self._operations >= self._operation_limit):
                raise ChildProcessPolicyError(
                    f"OPERATION_BUDGET: {self._name} operation limit exceeded")
            self._operations += 1

    def consume(self, amount):
        if type(amount) is not int or amount < 0:
            raise ChildProcessPolicyError("OPERATION_BUDGET: debit is invalid")
        with self._lock:
            if amount > self._byte_limit - self._consumed_bytes:
                raise ChildProcessPolicyError(
                    f"OPERATION_BUDGET: {self._name} byte limit exceeded")
            self._consumed_bytes += amount


_SENSITIVE_NAME = (
    r"(?:[a-z0-9]+[_-])*(?:api[_-]?key|access[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|private[_-]?token|client[_-]?secret|password|passwd|"
    r"secret|token)(?:[_-][a-z0-9]+)*"
)
_QUOTED_CREDENTIAL_VALUE = (
    r'"(?:\\[^\r\n]|[^"\\\r\n])*"'
    r"|'(?:\\[^\r\n]|[^'\\\r\n])*'"
)
# Detection and every redactor share token boundaries and glued-token minima.
# Delimited short forms retain their existing credential treatment.
_GITHUB_TOKEN_PATTERN = (
    r"(?:(?<![A-Za-z0-9])(?:gh[pousr]_|github_pat_)[A-Za-z0-9_-]+|"
    r"gh[pousr]_[A-Za-z0-9_-]{36,}|github_pat_[A-Za-z0-9_-]{22,})"
    r"(?![A-Za-z0-9_-])"
)
_SLACK_TOKEN_PATTERN = (
    r"(?:(?<![A-Za-z0-9])xox[bpas]-[A-Za-z0-9-]+|"
    r"xox[bpas]-[A-Za-z0-9-]{20,})(?![A-Za-z0-9-])"
)
_CREDENTIAL_PATTERNS = (
    re.compile(
        r'''(?i)(\bauthorization\s*:\s*(?:bearer|token|basic)\s+)'''
        r'''(?:''' + _QUOTED_CREDENTIAL_VALUE + r'''|[^\s,;]+)'''),
    re.compile(
        r"(?i)((?<![a-z0-9_])[\"']?" + _SENSITIVE_NAME +
        r'''["']?\s*[=:]\s*)(?:''' + _QUOTED_CREDENTIAL_VALUE +
        r'''|[^\s,;&"']+)'''),
    re.compile(
        r"(?i)((?<![a-z0-9_])--" + _SENSITIVE_NAME + r'''(?:=|\s+))'''
        r'''(?:''' + _QUOTED_CREDENTIAL_VALUE + r'''|[^\s,;&"']+)'''),
    re.compile(r"(?i)(https?://)[^/@\s]+@"),
    re.compile(_GITHUB_TOKEN_PATTERN, re.IGNORECASE),
    re.compile(_SLACK_TOKEN_PATTERN),
    # Underscores and non-word separators delimit sk- tokens; letters and
    # digits (including Unicode word characters) cannot precede that format.
    re.compile(r"(?i)(?<![^\W_])sk-[A-Za-z0-9_-]+"),
)
_LOCAL_PATH_PATTERNS = (
    re.compile(
        r'''(?i)(?:"(?:\\\\|[A-Z]:[\\/]|/(?!/))[^"\r\n]*"'''
        r'''|'(?:\\\\|[A-Z]:[\\/]|/(?!/))[^'\r\n]*')'''),
    re.compile(
        r'''\\\\[^\\\s]+\\[^\x00-\x1f<>:"/\\|?*]+'''
        r'''(?:\\[^\x00-\x1f<>:"/\\|?*]*)*'''),
    re.compile(r'''(?i)\b[A-Z]:[\\/][^\r\n:;,"'\[\]{}()]*'''),
    re.compile(r'''(?<![:/\w])/(?!/)[^\r\n:;,"'\[\]{}()]*'''),
)


def _diagnostic_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if not isinstance(value, str):
        return str(value)
    return value


_RETENTION_CREDENTIAL_PATTERNS = _CREDENTIAL_PATTERNS + (
    # Preserve the host diagnostic policy's broader header/bare-token grammar.
    re.compile(r"(?i)(\bauthorization\s*:\s*)[^\r\n]*"),
    re.compile(r"(?i)(\b(?:bearer|token)\s+)[^\s,;]+"),
)


_MACHINE_LOG_CREDENTIAL_PATTERNS = (
    # Boundary-delimited tokens retain the original short-token refusal.
    # Minimum lengths only disambiguate formats glued to preceding letters.
    re.compile(_GITHUB_TOKEN_PATTERN),
    re.compile(r"(?<![^\W_])sk-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"),
    re.compile(_SLACK_TOKEN_PATTERN),
    re.compile(
        r"(?i)\bauthorization\s*:\s*(?:bearer|token|basic)\s+"
        r"[a-z0-9._~+/=-]{16,}(?![a-z0-9._~+/=-])"),
    re.compile(r'''(?i:\bhttps?)://[^\s/:@"',{}?#]+:[^\s/@"',{}?#]+@'''),
)


_VALIDATION_CREDENTIAL_PATTERNS = _CREDENTIAL_PATTERNS + (
    _RETENTION_CREDENTIAL_PATTERNS[len(_CREDENTIAL_PATTERNS)],
) + _MACHINE_LOG_CREDENTIAL_PATTERNS

_VALIDATION_REDACTION_PLACEHOLDERS = re.compile(
    r"<redacted-credential> sha256:[0-9a-fA-F]{12}|<redacted-credential>|"
    r"<redacted-path>|<redacted>|\[REDACTED\]|\*\*\*")


def _validation_credential_spans(text, patterns):
    # Whitespace cannot itself supply a credential value. Preserve offsets so
    # hashes and span replacements still refer to the original diagnostic.
    masked = _VALIDATION_REDACTION_PLACEHOLDERS.sub(
        lambda match: " " * len(match.group()), text)

    def has_value(pattern, match):
        if match is None:
            return False
        if _VALIDATION_REDACTION_PLACEHOLDERS.search(text, match.start(), match.end()) is None:
            return True
        if not pattern.groups:
            return True
        value = masked[match.end(1):match.end()].strip()
        if pattern is _RETENTION_CREDENTIAL_PATTERNS[len(_CREDENTIAL_PATTERNS)]:
            if not value:
                return False
            if value.lower() in ("bearer", "basic", "token"):
                original_value = text[match.start():match.end()].split(":", 1)[1].lstrip()
                # A scheme can precede a placeholder-only value. After or
                # attached to a placeholder it is additional, unredacted text.
                return re.match(r"(?i)(?:bearer|basic|token)\s+", original_value) is None
            return True
        if not value:
            return False
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            original_value = text[match.end(1):match.end()].strip()
            # Remove only the grammar's outer quotes. Nested quotes and empty
            # quotes following a placeholder remain real matching value text.
            if (not value[1:-1].strip()
                    and _VALIDATION_REDACTION_PLACEHOLDERS.search(original_value[1:-1])):
                return False
        return True

    for pattern in patterns:
        offset = 0
        while (match := pattern.search(masked, offset)) is not None:
            # Masking a placeholder-only value must not turn the next line's
            # prose into its value. Unmasked multiline credentials still match.
            newline = re.search(r"[\r\n]", masked[match.start():match.end()])
            if newline is not None:
                end = match.start() + newline.start()
                if (_VALIDATION_REDACTION_PLACEHOLDERS.search(text, match.start(), end)
                        and not has_value(pattern, pattern.match(masked, match.start(), end))):
                    offset = end + 1
                    continue
            if has_value(pattern, match):
                # Masking must not leave an unquoted value's suffix visible
                # when a placeholder splits its original matching span.
                original = pattern.match(text, match.start())
                end = max(match.end(), original.end() if original else match.end())
                yield match.start(), end
            offset = max(match.end(), match.start() + 1)

    # URI userinfo cannot contain whitespace, so masking can split a real
    # credential that the original grammar matched. Keep that original span
    # only when real user/password text remains after removing placeholders.
    for match in _CREDENTIAL_PATTERNS[3].finditer(text):
        userinfo = text[match.end(1):match.end() - 1]
        if (_VALIDATION_REDACTION_PLACEHOLDERS.search(userinfo)
                and any(_VALIDATION_REDACTION_PLACEHOLDERS.sub("", part).strip()
                        for part in userinfo.split(":", 1))):
            yield match.start(), match.end()


def contains_machine_log_credentials(value, *, credentials=()):
    """Detect only the approved high-confidence machine-log secret formats.

    This deliberately excludes the broader diagnostic redaction grammar. Exact
    nonempty credential values and the finite patterns above are the complete
    refusal boundary; this is not universal secret detection.
    """
    text = _diagnostic_text(value)
    return (any(isinstance(credential, (str, bytes)) and credential
                and _diagnostic_text(credential) in text for credential in credentials)
            or any(pattern.search(text) for pattern in _MACHINE_LOG_CREDENTIAL_PATTERNS))


def contains_credentials(value, *, credentials=()):
    """Detect the finite diagnostic/host credential grammar, without rendering.

    Paths and controls alone are not credentials. Inspect complete text and
    separately decoded JSON strings/keys at the machine-evidence boundary.
    This is pattern and exact-value coverage, not universal secret detection.
    """
    text = _diagnostic_text(value)
    return (any(isinstance(credential, (str, bytes)) and credential
                and _diagnostic_text(credential) in text for credential in credentials)
            or any(pattern.search(text) for pattern in _RETENTION_CREDENTIAL_PATTERNS))


def sanitize_validation_message(value, *, preserve_context=False):
    """Keep safe diagnostics byte-identical; retain only a hash of secret text.

    Check specific credential grammars before escaping or truncation can disguise
    a match; bare token/bearer prose is safe. Never retain rejected secret text.
    Diagnostic actions use the full retention grammar with span redaction to
    preserve surrounding prose, including ordinary bare token/bearer messages.
    """
    text = _diagnostic_text(value)
    if preserve_context:
        # Merge all masked-text detector spans before changing original bytes.
        spans = sorted(_validation_credential_spans(
            text, _RETENTION_CREDENTIAL_PATTERNS + _MACHINE_LOG_CREDENTIAL_PATTERNS))
        merged = []
        for start, end in spans:
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        parts, offset = [], 0
        for start, end in merged:
            parts.append(text[offset:start])
            digest = hashlib.sha256(text[start:end].encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
            parts.append("<redacted-credential> sha256:" + digest)
            offset = end
        return "".join(parts) + text[offset:]
    if next(_validation_credential_spans(text, _VALIDATION_CREDENTIAL_PATTERNS), None) is not None:
        digest = hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
        return "<redacted-credential> sha256:" + digest
    return text


def redact_retention_credentials(value, *, credentials=()):
    """Remove the retention detector's credentials before diagnostic rendering."""
    text = _diagnostic_text(value)
    for credential in sorted(
            (value for value in credentials if isinstance(value, (str, bytes)) and value),
            key=len, reverse=True):
        text = text.replace(_diagnostic_text(credential), "<redacted-credential>")
    for pattern in _RETENTION_CREDENTIAL_PATTERNS:
        text = pattern.sub(
            lambda match: (match.group(1) if pattern.groups else "") + "<redacted-credential>",
            text,
        )
    return text


def render_diagnostic(value, *, credentials=(), paths=()):
    """Render untrusted diagnostics without credentials, local paths, or controls."""
    text = _diagnostic_text(value)
    for credential in credentials:
        if isinstance(credential, bytes):
            credential = credential.decode("utf-8", errors="replace")
        if isinstance(credential, str) and credential:
            text = text.replace(credential, "<redacted-credential>")
    for pattern in _CREDENTIAL_PATTERNS:
        if pattern.groups:
            text = pattern.sub(lambda match: match.group(1) + "<redacted-credential>", text)
        else:
            text = pattern.sub("<redacted-credential>", text)
    for path in paths:
        rendered_path = os.fspath(path)
        if isinstance(rendered_path, bytes):
            rendered_path = rendered_path.decode("utf-8", errors="replace")
        if rendered_path:
            text = text.replace(rendered_path, "<redacted-path>")
            other_separator_path = rendered_path.translate({ord("/"): "\\", ord("\\"): "/"})
            text = text.replace(other_separator_path, "<redacted-path>")
    for pattern in _LOCAL_PATH_PATTERNS:
        text = pattern.sub("<redacted-path>", text)
    rendered = []
    for character in text:
        codepoint = ord(character)
        if codepoint < 0x20 or 0x7F <= codepoint <= 0x9F:
            rendered.append(f"\\x{codepoint:02x}")
        else:
            rendered.append(character)
    return "".join(rendered)


def render_bounded_diagnostic(value, *, code, credentials=(), paths=()):
    """Render a framed diagnostic within 4,096 UTF-8 bytes, inclusively.

    Trusted codes are 1-64 ASCII uppercase letters, digits or underscores,
    beginning with a letter. Invalid codes raise ValueError. Detail follows
    render_diagnostic's redaction/escaping semantics; malformed UTF-8 bytes
    and each surrogate code point become U+FFFD. Only oversized output gains
    <truncated>; truncation retains complete characters and \\xHH escapes.
    This bounds output, not the memory or time needed to redact the input.
    """
    if not isinstance(code, str) or re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code) is None:
        raise ValueError("DIAGNOSTIC_CODE: expected 1-64 uppercase ASCII code characters")
    frame = code + ": "
    detail = render_diagnostic(sanitize_validation_message(value, preserve_context=True),
                               credentials=credentials, paths=paths)
    detail = re.sub(r"[\ud800-\udfff]", "\ufffd", detail)
    maximum = 4096
    if len(frame) + len(detail.encode("utf-8")) <= maximum:
        return frame + detail
    marker = "<truncated>"
    remaining = maximum - len(frame) - len(marker)
    retained = []
    # The renderer emits controls as four ASCII characters. Treat literal
    # escape-looking text atomically too, so no ambiguous partial escape ends
    # the retained detail. Other tokens are single Unicode scalar values.
    for match in re.finditer(r"\\x[0-9a-f]{2}|[\s\S]", detail):
        token = match.group()
        size = len(token.encode("utf-8"))
        if size > remaining:
            break
        retained.append(token)
        remaining -= size
    return frame + "".join(retained) + marker


def diagnostic_digest(value):
    """Return a digest of raw diagnostic bytes without retaining those bytes."""
    raw = (value if isinstance(value, bytes)
           else _diagnostic_text(value).encode("utf-8", errors="replace"))
    return hashlib.sha256(raw).hexdigest()

ISOLATED_GIT_ENV = {
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
}


class ChildEnvironmentError(ValueError):
    """A configured child-environment exclusion is unsafe or ambiguous."""


def validate_child_env_strip_extra(value):
    """Return case-insensitive configured exclusions after strict validation."""
    if not isinstance(value, list):
        raise ChildEnvironmentError("execution.child_env_strip_extra must be an array")
    normalized = []
    seen = set()
    for index, name in enumerate(value):
        if not isinstance(name, str) or not name or not name.strip():
            raise ChildEnvironmentError(
                f"execution.child_env_strip_extra[{index}] must be a non-empty environment name")
        if name != name.strip() or not _ENVIRONMENT_NAME.fullmatch(name):
            raise ChildEnvironmentError(
                f"execution.child_env_strip_extra[{index}] is not a valid environment name")
        folded = name.upper()
        if folded in HOST_AUTH_ENV_VARS:
            raise ChildEnvironmentError(
                f"execution.child_env_strip_extra[{index}] may not name {folded}")
        if folded in seen:
            raise ChildEnvironmentError(
                "execution.child_env_strip_extra contains a case-insensitive duplicate")
        seen.add(folded)
        normalized.append(folded)
    return frozenset(normalized)


def configured_child_env_strip_extra(config_path=None):
    """Read the reviewed project exclusions; malformed configured policy fails closed."""
    path = Path(config_path) if config_path is not None else _DEFAULT_CONFIG
    if not path.exists():
        return frozenset()
    raw = path.read_bytes()
    if len(raw) > _MAX_CONFIG_BYTES:
        raise ChildEnvironmentError("PROJECT_CONFIG.yaml exceeds the child-environment bound")
    try:
        text = raw.decode("utf-8")
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            # PROJECT_CONFIG.yaml is JSON-shaped YAML; owner comments are
            # supported and preserved by upgrades, so read it as strict YAML.
            from .canonical import load_yaml
            value = load_yaml(raw)
        configured = value.get("execution", {}).get("child_env_strip_extra", [])
    except Exception as exc:
        raise ChildEnvironmentError(
            "PROJECT_CONFIG.yaml cannot supply child-environment exclusions") from exc
    return validate_child_env_strip_extra(configured)


def _excluded_environment_names(strip_extra=None, config_path=None):
    configured = (configured_child_env_strip_extra(config_path)
                  if strip_extra is None else validate_child_env_strip_extra(strip_extra))
    return PROVIDER_API_KEY_ENV_VARS | configured


def scrub_process_env(*, strip_extra=None, config_path=None):
    """Remove provider API keys from this process environment."""
    excluded = _excluded_environment_names(strip_extra, config_path)
    for key in list(os.environ):
        if key.upper() in excluded:
            os.environ.pop(key, None)


def child_env(base=None, *, extra=None, strip_extra=None, config_path=None):
    """Copy a child environment and remove provider API keys.

    ``base=None`` copies the current process environment. Optional additions are
    applied before filtering so callers cannot accidentally restore a key.
    """
    excluded = _excluded_environment_names(strip_extra, config_path)
    environment = dict(os.environ if base is None else base)
    if extra is not None:
        environment.update(extra)
    for key in list(environment):
        if key.upper() in excluded:
            environment.pop(key)
    return environment


def isolated_git_env(base=None, *, extra=None):
    """Build a Git child environment without inherited ``GIT_*`` controls.

    Git treats environment names case-insensitively on some supported hosts, so
    filtering is case-insensitive everywhere.  Controlled values are added only
    after the inherited namespace has been removed; callers may then add an
    explicit, operation-specific value such as a fixed author date.
    """
    environment = child_env(base)
    for key in list(environment):
        if key.upper().startswith("GIT_") or key.upper() in {"PYTHONHOME", "PYTHONPATH"}:
            environment.pop(key)
    environment.update(ISOLATED_GIT_ENV)
    if extra:
        environment.update(extra)
    return child_env(environment)
