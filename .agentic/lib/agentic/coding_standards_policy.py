"""Dormant coding-standards observations from the locally fetched default branch.

The host supplies the project root and protected enrollment history. This module
neither persists that history nor authenticates a host, refreshes Git, validates
the complete project configuration, or grants execution authority. No production
caller is enrolled. All Git operations reuse the independent accepted readers.
"""
from dataclasses import dataclass
import re

from . import ValidationError, shared_owner_policy as _accepted
from .canonical import load_yaml, sha256
from .coding_standards import (AcceptedState, Admission, CodingStandardsError,
                               Standard, configured_path, inspect_blob)
from .policy import policy_hash


_CONFIG = '.agentic/PROJECT_CONFIG.yaml'
_WORKFLOW = '.agentic/workflow.yaml'
_INSTRUCTIONS = 'PROJECT_INSTRUCTIONS.md'
_OID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})\Z')
# Do not fall back to protected_settings or an older shared-owner implementation.
_READER_APIS = ('_known_root', '_git', '_default_ref', '_blob', '_origin_url',
                '_origin_matches', '_enclosing_checkouts', '_invoked_projects',
                'require_whole_repository', 'independent_policy_read')


def _refuse(code, path=None):
    raise CodingStandardsError('CODING_STANDARDS_' + code, path)


@dataclass(frozen=True)
class AcceptedStandardsPolicy:
    """Pinned raw evidence; its consistency is not a host authentication claim."""
    admission: Admission = Admission.LEGACY_UNOBSERVED
    accepted_state: AcceptedState = AcceptedState.UNOBSERVED
    standard: Standard | None = None
    default_branch_ref: str | None = None
    default_branch_commit: str | None = None
    config_raw: bytes | None = None
    workflow_raw: bytes | None = None
    project_instructions_raw: bytes | None = None
    config_sha256: str | None = None
    workflow_sha256: str | None = None
    project_instructions_sha256: str | None = None
    policy_sha256: str | None = None
    blob_oid: str | None = None
    execution_authority: bool = False


def _unobserved(needed, code='UNOBSERVED'):
    if needed:
        _refuse(code)
    return AcceptedStandardsPolicy()


def _accepted_yaml(raw):
    try:
        return load_yaml(raw)
    except (ValidationError, ArithmeticError, AttributeError, LookupError, TypeError, ValueError):
        # Match the shared-owner probe: malformed bytes are no usable policy.
        return None


def _commit(root, ref):
    commit = _accepted._git(root, 'rev-parse', '--verify', ref + '^{commit}').decode('ascii').strip()
    if not _OID.fullmatch(commit):
        raise ValidationError('Invalid accepted commit')
    return commit


def _regular_blob(root, commit, path, *, standard=False):
    """Verify exact names and tree ancestors before the imported raw blob read."""
    parts = path.split('/')
    oid = None
    for index in range(len(parts)):
        name = '/'.join(parts[:index + 1])
        raw = _accepted._git(root, 'ls-tree', '-z', commit, '--', name)
        if not raw:
            return None, None
        entries = raw.split(b'\0')
        if len(entries) != 2 or entries[-1] != b'':
            _refuse('NONREGULAR', path)
        header, separator, spelling = entries[0].partition(b'\t')
        fields = header.split(b' ')
        leaf = index == len(parts) - 1
        expected = [b'100644', b'blob'] if leaf else [b'040000', b'tree']
        if (not separator or spelling != name.encode('utf-8') or len(fields) != 3
                or fields[:2] != expected):
            _refuse('NONREGULAR', path)
        oid = fields[2].decode('ascii')
        if not _OID.fullmatch(oid):
            _refuse('NONREGULAR', path)
    if standard:
        # Use the imported independent object reader directly: its older blob
        # convenience helper cannot parse every permitted filename. Enforce the
        # standards-specific bound before requesting bytes, without forking the
        # reader's executable, environment or repository-isolation mechanics.
        size = int(_accepted._git(root, 'cat-file', '-s', oid, maximum=64).strip())
        if size < 0:
            _refuse('INVALID', path)
        if size > 32768:
            _refuse('TOO_LARGE', path)
        raw = _accepted._git(root, 'cat-file', 'blob', oid, maximum=32768)
        if len(raw) != size:
            _refuse('CHANGED', path)
        return raw, oid
    return _accepted._blob(root, commit, path), oid


def _identity(config, accepted, ref, origin):
    """Compare with the host's project context, never a candidate-selected root."""
    github = accepted.get('github')
    proposed = config.get('github')
    project = accepted.get('project')
    if (not isinstance(github, dict) or not isinstance(proposed, dict)
            or not isinstance(project, dict) or not isinstance(config.get('project'), dict)
            or not isinstance(project.get('id'), str) or not project['id']
            or project['id'] != config['project'].get('id')
            or type(github.get('repository_id')) is not int or github['repository_id'] < 1
            or any(not isinstance(github.get(key), str) or not github[key]
                   for key in ('host', 'repository', 'base_branch'))
            or any(github.get(key) != proposed.get(key) for key in
                   ('host', 'repository', 'repository_id', 'base_branch'))
            or type(proposed.get('repository_id')) is not int
            or ref != 'refs/remotes/origin/' + github['base_branch']):
        _refuse('IDENTITY')
    try:
        matches = origin is not None and _accepted._origin_matches(origin, github)
    except (ValueError, TypeError, AttributeError):
        matches = False
    if not matches:
        _refuse('IDENTITY')


def _invoked_enrollment(roots):
    """Probe only actual invoking projects, never unrelated enclosing projects.

    A script/library link must not discard the project that the host invoked.
    This probe can require a refusal, never enable use or clear host history.
    """
    for root in roots:
        try:
            ref, _ = _accepted._default_ref(root)
            if ref is None:
                continue
            commit = _commit(root, ref)
            raw, _ = _regular_blob(root, commit, _CONFIG)
            value = _accepted_yaml(raw) if raw is not None else None
        except ValidationError:
            continue
        if isinstance(value, dict) and value.get('coding_standards_file') is not None:
            return True
    return False


def _resolve(root, config, proposed, previously_enabled):
    needed = proposed is not None or previously_enabled
    if root is None:
        return _unobserved(needed)
    if any(not callable(getattr(_accepted, name, None)) for name in _READER_APIS):
        return _unobserved(needed, 'READER_UNAVAILABLE')
    root = _accepted._known_root(root)
    invoked = tuple(_accepted._known_root(item)
                    for item in _accepted._invoked_projects(root.resolve()))
    if invoked:
        with _accepted.independent_policy_read(root, *invoked, *_accepted._enclosing_checkouts(root)):
            needed = needed or _invoked_enrollment(invoked)
        return _unobserved(needed, 'SCOPE')
    try:
        _accepted.require_whole_repository(root)
    except ValidationError:
        return _unobserved(needed, 'SCOPE')
    # Outer exclusions preserve the host's invoking context around every object,
    # ref and origin operation. The imported readers also exclude enclosing trees.
    with _accepted.independent_policy_read(root, *_accepted._enclosing_checkouts(root), *invoked):
        try:
            ref, _ = _accepted._default_ref(root)
            if ref is None:
                return _unobserved(needed)
            commit = _commit(root, ref)
            raw_config, _ = _regular_blob(root, commit, _CONFIG)
            if raw_config is None:
                return _unobserved(needed)
            accepted = _accepted_yaml(raw_config)
            if not isinstance(accepted, dict):
                return _unobserved(needed)
        except ValidationError:
            return _unobserved(needed)
        # An observable named accepted setting cannot be hidden by the proposal.
        path = configured_path(accepted)
        needed = needed or path is not None
        try:
            origin = _accepted._origin_url(root)
            _identity(config, accepted, ref, origin)
            raw_workflow, _ = _regular_blob(root, commit, _WORKFLOW)
            raw_instructions, _ = _regular_blob(root, commit, _INSTRUCTIONS)
            if raw_workflow is None:
                return _unobserved(needed)
            workflow = _accepted_yaml(raw_workflow)
            if not isinstance(workflow, dict):
                return _unobserved(needed)
            if raw_instructions is not None:
                raw_instructions.decode('utf-8', errors='strict')
            standard = oid = None
            if path is not None:
                raw, oid = _regular_blob(root, commit, path, standard=True)
                if raw is None:
                    _refuse('MISSING', path)
                standard = inspect_blob(path, '100644', raw)
            if (_accepted._default_ref(root)[0] != ref or _commit(root, ref) != commit
                    or _accepted._origin_url(root) != origin):
                _refuse('CHANGED')
        except CodingStandardsError:
            if needed:
                raise
            return _unobserved(False)
        except (ValidationError, UnicodeError):
            return _unobserved(needed)
    return AcceptedStandardsPolicy(
        admission=Admission.REQUIRE_ACCEPTED if path is not None else Admission.LEGACY,
        accepted_state=AcceptedState.ENABLED if path is not None else AcceptedState.DISABLED,
        standard=standard, default_branch_ref=ref, default_branch_commit=commit,
        config_raw=raw_config, workflow_raw=raw_workflow,
        project_instructions_raw=raw_instructions, config_sha256=sha256(raw_config),
        workflow_sha256=sha256(raw_workflow),
        project_instructions_sha256=sha256(raw_instructions) if raw_instructions is not None else None,
        policy_sha256=policy_hash(accepted, workflow), blob_oid=oid)


def resolve_policy(root, config, *, previously_enabled=False):
    """Resolve accepted enrollment; unavailable reads preserve unenrolled legacy.

    ``previously_enabled`` is protected host history for this registered project,
    not candidate data. Only an identity-matched, freshly rechecked accepted
    removal returns DISABLED. With no root, no setting and no history this API
    performs no I/O. A known root permits a bounded hidden-removal probe; losing
    both history and observable accepted policy remains a detection limitation.
    """
    proposed = configured_path(config)
    if type(previously_enabled) is not bool:
        _refuse('INVALID')
    failure = None
    try:
        return _resolve(root, config, proposed, previously_enabled)
    except CodingStandardsError as exc:
        failure = (exc.code.removeprefix('CODING_STANDARDS_'), exc.path)
    except Exception:
        # Unexpected failures are never an authenticated disabled observation.
        failure = ('READ_FAILED', None)
    # Raise outside parser/Git exception context: no owner text or source cause.
    _refuse(*failure)
