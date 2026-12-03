"""Dormant, pure inspection of supplied coding-standards bytes.

AcceptedState is internal decision data, never proof of authentication or
persistent enrollment. A later trusted-host resolver must establish those facts.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
import hashlib
import re

from . import ValidationError
from .installer import CODEOWNERS, INSTALL_OWNED_PATHS, INSTALL_OWNED_PREFIXES
from .safeio import relative_parts


_MANAGED_LEAVES = frozenset(path.casefold() for path in (
    'AGENTS.md', '.github/PULL_REQUEST_TEMPLATE.md', CODEOWNERS,
))
_OWNED_LEAVES = frozenset(path.casefold() for path in INSTALL_OWNED_PATHS)
_OWNED_PREFIXES = tuple(prefix.casefold() for prefix in INSTALL_OWNED_PREFIXES)
_LFS_SIGNATURE = re.compile(r'\Aversion https://git-lfs.github.com/spec/v1(?:\r?\n|\Z)')


class CodingStandardsError(ValidationError):
    """A stable refusal with bounded, value-free diagnostic text."""

    def __init__(self, code: str, path: str | None):
        self.code = code
        self.path = path
        kind = 'standards value'
        if isinstance(path, str):
            if len(path) > 512:
                kind = 'oversized path value'
            elif any(ord(character) < 32 or ord(character) == 127 for character in path):
                kind = 'control-character path value'
            elif path.startswith(('//', '\\\\')):
                kind = 'network path value'
            elif re.match(r'^[A-Za-z]:', path):
                kind = 'drive-qualified path value'
            elif path.startswith('~'):
                kind = 'home path value'
            elif path.startswith(('/', '\\')):
                kind = 'absolute path value'
            else:
                kind = 'relative path value'
        super().__init__(f'{code[:64]}: refused {kind}')


def _refuse(suffix, path=None):
    raise CodingStandardsError('CODING_STANDARDS_' + suffix, path)


class AcceptedState(Enum):
    UNOBSERVED = 'UNOBSERVED'
    DISABLED = 'DISABLED'
    ENABLED = 'ENABLED'


class Admission(Enum):
    LEGACY = 'LEGACY'
    LEGACY_UNOBSERVED = 'LEGACY_UNOBSERVED'
    REQUIRE_ACCEPTED = 'REQUIRE_ACCEPTED'


@dataclass(frozen=True)
class Standard:
    path: str
    raw: bytes
    text: str
    content_sha256: str
    byte_count: int
    word_count: int


def configured_path(config: Mapping) -> str | None:
    """Read the optional proposal without materializing a default."""
    if not isinstance(config, Mapping):
        _refuse('INVALID_PATH')
    value = config.get('coding_standards_file')
    return None if value is None else validate_path(value)


def validate_path(value: str) -> str:
    """Validate original spelling, including managed-path case aliases."""
    if not isinstance(value, str):
        _refuse('INVALID_PATH')
    if not 1 <= len(value) <= 512 or '\x7f' in value:
        _refuse('INVALID_PATH', value)
    parts = None
    try:
        parts = relative_parts(value)
    except ValidationError:
        pass
    # Raise outside the parser's exception context; diagnostics retain no cause.
    if parts is None:
        _refuse('INVALID_PATH', value)
    folded = value.casefold()
    if (any(part.casefold() == '.git' for part in parts)
            or folded == '.agentic' or folded.startswith('.agentic/')
            or folded in _MANAGED_LEAVES or folded in _OWNED_LEAVES
            or any(folded.startswith(prefix)
                   or folded == prefix.rstrip('/') for prefix in _OWNED_PREFIXES)):
        _refuse('INVALID_PATH', value)
    return value


def inspect_blob(path: str, mode: str, raw: bytes) -> Standard:
    """Inspect an ordinary Git blob, preserving its exact bytes and line ends."""
    path = validate_path(path)
    if mode != '100644':
        _refuse('NONREGULAR', path)
    if type(raw) is not bytes or not raw:
        _refuse('INVALID', path)
    if len(raw) > 32768:
        _refuse('TOO_LARGE', path)
    text = None
    try:
        text = raw.decode('utf-8', errors='strict')
    except UnicodeDecodeError:
        pass
    if (text is None or '\ufeff' in text
            or any((ord(character) < 32 and character not in '\t\r\n')
                   or ord(character) == 127 for character in text)
            or _LFS_SIGNATURE.match(text)):
        _refuse('INVALID', path)
    word_count = len(text.split())
    if word_count == 0:
        _refuse('INVALID', path)
    if word_count > 4000:
        _refuse('TOO_LARGE', path)
    return Standard(path, raw, text, hashlib.sha256(raw).hexdigest(),
                    len(raw), word_count)


def decide_mode(proposed_path: str | None, accepted_state: AcceptedState,
                previously_enabled: bool) -> Admission:
    """Choose admission from host-supplied state, without reading or saving it."""
    if type(accepted_state) is not AcceptedState or type(previously_enabled) is not bool:
        _refuse('INVALID')
    if proposed_path is not None and not isinstance(proposed_path, str):
        _refuse('INVALID_PATH')
    if accepted_state is AcceptedState.ENABLED:
        return Admission.REQUIRE_ACCEPTED
    if accepted_state is AcceptedState.DISABLED:
        return Admission.LEGACY
    if proposed_path is not None or previously_enabled:
        return Admission.REQUIRE_ACCEPTED
    return Admission.LEGACY_UNOBSERVED
