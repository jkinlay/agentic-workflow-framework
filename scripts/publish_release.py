#!/usr/bin/env python3
"""Build, draft-publish, or verify a reproducible AWF release.

Release payloads come from raw Git blobs and are byte-identical on Windows and
POSIX.  Git-dependent validation uses ``core.autocrlf=false`` only for the
command that creates its temporary worktree; repository and global Git
configuration are read-only and retain any explicit ``false`` or ``input``
setting.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import NamedTuple
import zipfile

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".agentic/lib"))
sys.path.insert(0, str(ROOT / "scripts"))
from agentic.child_process import child_env, isolated_git_env
from agentic import ValidationError, publication
from agentic import safeio
from agentic.contracts import Contracts
from agentic.safeio import relative_parts
import safe_materialize
from release_modes import write_mode_manifest
from release_self_test import ShardFailure
RECORD_PREFIX = "AWF-RELEASE-RECORD: "
# Reviewed, non-personal publication identity. This reserved .invalid address
# is an attribution label, not a contact mailbox; changing it needs release review.
RELEASE_TAGGER_NAME = "AWF Release"
RELEASE_TAGGER_EMAIL = "release@awf.invalid"
RELEASE_TAGGER = f"{RELEASE_TAGGER_NAME} <{RELEASE_TAGGER_EMAIL}>".encode("ascii")
_TAG_EMAIL = re.compile(r"[A-Za-z0-9_.+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,63}")
_TAG_CREDENTIAL = re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{36,255}\b")
RAW_GIT_ARGUMENTS = ("--no-replace-objects", "-c", "core.useReplaceRefs=false")
RELEASE_TAG = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
GENERATORS = (
    ("scripts/generate_contracts.py",),
    ("scripts/generate_examples.py",),
    ("scripts/generate_rules_activation.py",),
    ("scripts/generate_prompts.py",),
    ("scripts/generate_review_loop.py",),
    ("scripts/generate_interaction.py",),
    ("scripts/build_release.py", "--manifest-only"),
)


class ReleaseError(ValueError):
    pass


class TreeEntry(NamedTuple):
    path: str
    mode: str
    oid: str


class ReleaseTagPushPlan(NamedTuple):
    arguments: tuple[str, ...]
    recovery: str
    environment: dict[str, str]


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run(command, *, cwd, env=None, text=True, input_data=None, failure_message=None):
    result = subprocess.run(command, cwd=cwd, env=child_env(env), input=input_data, capture_output=True,
                            text=text, timeout=3600, check=False)
    if result.returncode:
        if failure_message is not None:
            raise ReleaseError(failure_message)
        stdout = result.stdout if text else result.stdout.decode(errors="replace")
        stderr = result.stderr if text else result.stderr.decode(errors="replace")
        raise ReleaseError(f"Command failed ({result.returncode}): {' '.join(map(str, command))}\n{stdout}{stderr}")
    return result


_ORIGIN_PATTERNS = (
    re.compile(r"^https://(?:[^@/]+@)?(?P<host>[A-Za-z0-9.-]+(?::[0-9]+)?)/(?P<owner>[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+?)(?:\.git)?/?$"),
    re.compile(r"^ssh://(?:[^@/]+@)?(?P<host>[A-Za-z0-9.-]+)(?::[0-9]+)?/(?P<owner>[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+?)(?:\.git)?/?$"),
    re.compile(r"^(?:[^@/:]+@)?(?P<host>[A-Za-z0-9.-]+):(?P<owner>[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+?)(?:\.git)?$"),
)


def _parse_repository_url(url):
    for pattern in _ORIGIN_PATTERNS:
        match = pattern.match(url)
        if match and match["name"] not in {".", ".."} and match["owner"] not in {".", ".."}:
            return f"{match['host']}/{match['owner']}/{match['name']}".casefold()
    return None


def origin_repository(repository):
    """Return HOST/OWNER/REPO for the single repository ``git push origin`` targets.

    ``gh`` otherwise resolves its target from ambient ``GH_REPO``/``GH_HOST`` or
    other remotes. The tag goes to origin's *push* URL, so bind to that, and
    refuse multiple push URLs or a push target that differs from the fetch URL.
    """
    push_urls = [line.strip() for line in
                 git(repository, "remote", "get-url", "--push", "--all", "origin").splitlines() if line.strip()]
    fetch_urls = [line.strip() for line in
                  git(repository, "remote", "get-url", "--all", "origin").splitlines() if line.strip()]
    if len(push_urls) != 1 or len(fetch_urls) != 1:
        raise ReleaseError("origin must have exactly one fetch and one push URL; refusing to infer the release repository")
    push, fetch = _parse_repository_url(push_urls[0]), _parse_repository_url(fetch_urls[0])
    if push is None or fetch is None:
        raise ReleaseError("origin remote is not a recognised HOST/OWNER/REPO URL; refusing to infer the release repository")
    if push != fetch:
        raise ReleaseError("origin push and fetch URLs name different repositories; refusing to publish")
    return push


def origin_push_url(repository):
    """Return the single effective URL used by ``git push origin``."""
    push_urls = [line.strip() for line in
                 git(repository, "remote", "get-url", "--push", "--all", "origin").splitlines()
                 if line.strip()]
    if len(push_urls) != 1:
        raise ReleaseError("origin must have exactly one push URL; refusing to select credentials")
    return push_urls[0]


def git(root, *args, text=True):
    return git_run(root, *args, text=text).stdout


def git_run(root, *args, text=True, input_data=None, failure_message=None, environment=None):
    """Run Git with replacement objects disabled for release identity and bytes."""
    options = {"cwd": root, "env": isolated_git_env() if environment is None else environment,
               "text": text, "input_data": input_data}
    if failure_message is not None:
        options["failure_message"] = failure_message
    return run(["git", *RAW_GIT_ARGUMENTS, *args], **options)


def _https_credential_scope(origin_url):
    """Return an exact HTTPS credential scope without embedded user information."""
    if not _ORIGIN_PATTERNS[0].match(origin_url):
        return None
    authority_and_path = origin_url.removeprefix("https://")
    authority = authority_and_path.split("/", 1)[0]
    if "@" in authority:
        authority_and_path = authority_and_path.split("@", 1)[1]
    return "https://" + authority_and_path


def _repository_http_extra_header_keys(repository, *, environment=None):
    """Return repository-local HTTP extra-header keys without reading their values."""
    names = git_run(
        repository, "config", "--local", "--includes", "--null", "--name-only", "--list",
        environment=environment,
        failure_message=("Unable to inspect repository-local HTTP extraHeader key names; "
                         "fix `git config --local --includes --name-only --list` and retry."),
    ).stdout
    keys = []
    for name in names.split("\0"):
        folded = name.casefold()
        if not name or not (folded == "http.extraheader"
                            or folded.startswith("http.") and folded.endswith(".extraheader")):
            continue
        # These names are repeated in the redacted recovery command. Refuse a
        # name that could carry user information or make that command ambiguous;
        # never inspect or report the corresponding value.
        if not re.fullmatch(r"http(?:\.https://[A-Za-z0-9.-]+(?::[0-9]+)?/"
                            r"[A-Za-z0-9._~!$&'()*+,;=:%/-]+)?\.extraheader",
                            name, re.I):
            raise ReleaseError(
                "A repository-local HTTP extraHeader key cannot be safely isolated. "
                "Inspect `git config --local --includes --name-only --list`, remove every repository-local "
                "`http.*.extraHeader` entry, and retry the release.")
        if name not in keys:
            keys.append(name)
    return keys


def _push_credential_arguments(origin_url, gh, *, local_header_keys=()):
    helper = f"!{shlex.quote(str(gh))} auth git-credential"
    arguments = ["-c", "credential.helper="]
    scope = _https_credential_scope(origin_url)
    if scope is None:
        arguments.extend(("-c", f"credential.helper={helper}"))
    else:
        header_key = f"http.{scope}.extraHeader"
        key = f"credential.{scope}.helper"
        arguments.extend(("-c", "remote.origin.pushurl=", "-c", f"remote.origin.pushurl={scope}"))
        reset_keys = ["http.extraHeader", header_key]
        reset_key_names = {item.casefold() for item in reset_keys}
        for item in local_header_keys:
            if item.casefold() not in reset_key_names:
                reset_keys.append(item)
                reset_key_names.add(item.casefold())
        for reset_key in reset_keys:
            arguments.extend(("-c", f"{reset_key}="))
        arguments.extend(("-c", f"{key}=", "-c", f"{key}={helper}"))
    return arguments, scope


def _refuse_any_http_extra_header(repository, environment):
    """Refuse every HTTP extra-header key visible to the release push."""
    command = ["git", *RAW_GIT_ARGUMENTS, "config", "--show-origin", "--show-scope",
               "--includes", "--name-only", "--get-regexp",
               r"^http\.(extraheader|.*\.extraheader)$"]
    try:
        result = subprocess.run(
            command, cwd=repository, env=child_env(environment), capture_output=True,
            timeout=300, check=False)
    except (subprocess.SubprocessError, OSError):
        raise ReleaseError(
            "Unable to inspect Git configuration for HTTP extraHeader keys. Remove every "
            "`http.extraHeader` and `http.*.extraHeader` key, fix the Git configuration "
            "error, and retry; no release tag was created.") from None
    if result.returncode == 1 and not result.stdout and not result.stderr:
        return
    if result.returncode == 0 and result.stdout and not result.stderr:
        entries = []
        for raw_line in result.stdout.splitlines():
            fields = raw_line.split(b"\t", 2)
            if len(fields) != 3:
                break
            scope, origin, key = (field.decode("utf-8", errors="backslashreplace")
                                  for field in fields)
            folded = key.casefold()
            if folded != "http.extraheader" and not (
                    folded.startswith("http.") and folded.endswith(".extraheader")):
                break
            entries.append((key, scope, origin))
        else:
            details = "\n".join(
                f"- key={json.dumps(key)} scope={json.dumps(scope)} origin={json.dumps(origin)}"
                for key, scope, origin in entries)
            if entries:
                raise ReleaseError(
                    "Git configuration contains `http.extraHeader` keys forbidden during "
                    f"release publication:\n{details}\nRemove every listed key from its "
                    "reported scope/origin and retry the release; no release tag was created.")
    raise ReleaseError(
        "Git could not prove that every HTTP extraHeader key is absent. Remove every "
        "`http.extraHeader` and `http.*.extraHeader` key, fix the Git configuration "
        "error, and retry; no release tag was created.")


def _tag_push_transport_plan(repository, tag, *, gh, origin_url, environment=None):
    """Build the isolated transport/recovery plan for an existing release tag."""
    if environment is None:
        environment = isolated_git_env()
    local_header_keys = _repository_http_extra_header_keys(repository, environment=environment)
    credential_arguments, scope = _push_credential_arguments(
        origin_url, gh, local_header_keys=local_header_keys)
    remote_url = scope or origin_url
    recovery_arguments, _ = _push_credential_arguments(
        remote_url, "gh", local_header_keys=local_header_keys)
    recovery = shlex.join(["git", *recovery_arguments, "push", "origin", f"refs/tags/{tag}"])
    return ReleaseTagPushPlan(tuple(credential_arguments), recovery, environment)


def _release_tag_push_plan(repository, tag, *, gh, origin_url):
    """Validate and freeze the credential-isolated push before tag creation."""
    environment = isolated_git_env()
    _refuse_any_http_extra_header(repository, environment)
    return _tag_push_transport_plan(
        repository, tag, gh=gh, origin_url=origin_url, environment=environment)


def push_release_tag(repository, tag, *, gh, origin_url, plan=None, object_id=None):
    """Push one release tag with the GitHub CLI credential helper only.

    Release Git commands normally cannot see a user's Git configuration.  Keep
    that isolation for the push too, but explicitly provide the same ``gh``
    credential route used by the draft-release command.  For HTTPS, the empty
    helper and requested helper are also bound to the exact, user-free origin
    URL, and the command resets origin's push URL to that validated endpoint.
    Generic, exact-URL and every repository-local HTTP extra-header key are
    emptied on the command line, including request-path-specific keys.  The
    exact helper scope also excludes matching repository-configured URL helpers
    (including username-specific variants) as well as generic helpers.
    """
    if plan is None:
        # This path transports an already-created tag (including recovery). The
        # publication path supplies its pre-tag, blanket-validated frozen plan.
        plan = _tag_push_transport_plan(repository, tag, gh=gh, origin_url=origin_url)
    refspec = f"refs/tags/{tag}" if object_id is None else f"{object_id}:refs/tags/{tag}"
    recovery = plan.recovery.rsplit(" ", 1)[0] + " " + shlex.quote(refspec)
    try:
        git_run(repository, *plan.arguments, "push", "origin", refspec,
                environment=plan.environment)
    except (ReleaseError, subprocess.SubprocessError, OSError):
        raise ReleaseError(
            f"Release tag push failed for refs/tags/{tag}. The local annotated tag remains at "
            f"refs/tags/{tag}; the remote tag status is unknown and no GitHub release was created. "
            "Run `gh auth status`; after fixing authentication, retry exactly:\n"
            f"{recovery}") from None


def _tree_entries(repository, commit):
    """Read and validate the exact raw commit tree before creating any path."""
    resolved = git(repository, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
    raw = git_run(repository, "ls-tree", "-rz", "--full-tree", resolved, text=False).stdout
    entries = []
    aliases = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        try:
            metadata, encoded_path = record.split(b"\t", 1)
            mode, kind, oid = metadata.decode("ascii").split(" ")
            path = encoded_path.decode("utf-8")
        except (UnicodeError, ValueError) as exc:
            raise ReleaseError("Git returned a malformed or non-UTF-8 release-tree entry") from exc
        if kind != "blob" or mode not in {"100644", "100755"} or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
            raise ReleaseError(f"Release tree contains a non-regular entry: {path}")
        try:
            parts = relative_parts(path)
        except ValidationError as exc:
            raise ReleaseError(f"Release tree contains an unsafe or nonportable path: {path}") from exc
        # Check every prefix so Foo/a and foo/b cannot name one directory on a
        # case-insensitive filesystem even though their complete paths differ.
        for index in range(1, len(parts) + 1):
            prefix = "/".join(parts[:index])
            folded = prefix.casefold()
            if folded in aliases and aliases[folded] != prefix:
                raise ReleaseError(
                    f"Release tree contains case-folding aliases: {aliases[folded]} and {prefix}")
            aliases[folded] = prefix
        entries.append(TreeEntry(path, mode, oid))
    if not entries:
        raise ReleaseError("Release tree is empty")
    return entries


def _tree_blobs(repository, entries):
    oids = list(dict.fromkeys(entry.oid for entry in entries))
    request = b"".join(oid.encode("ascii") + b"\n" for oid in oids)
    raw = git_run(repository, "cat-file", "--batch", text=False, input_data=request).stdout
    blobs = {}
    offset = 0
    for requested in oids:
        newline = raw.find(b"\n", offset)
        if newline < 0:
            raise ReleaseError("Git returned a truncated blob batch")
        try:
            actual, kind, raw_size = raw[offset:newline].decode("ascii").split(" ")
            size = int(raw_size)
        except (UnicodeError, ValueError) as exc:
            raise ReleaseError("Git returned malformed blob metadata") from exc
        offset = newline + 1
        end = offset + size
        if actual != requested or kind != "blob" or size < 0 or end >= len(raw) or raw[end:end + 1] != b"\n":
            raise ReleaseError("Git returned inconsistent release blob data")
        blobs[requested] = raw[offset:end]
        offset = end + 1
    if offset != len(raw):
        raise ReleaseError("Git returned trailing release blob data")
    return blobs


def _verify_materialized_tree(destination, entries, blobs, *, ignored_top_level=(), check_modes=True):
    expected = {entry.path: entry for entry in entries}
    expected_directories = {"/".join(entry.path.split("/")[:index])
                            for entry in entries for index in range(1, len(entry.path.split("/")))}
    actual = {}
    actual_directories = set()
    for base, directories, files in os.walk(destination, followlinks=False):
        if Path(base) == Path(destination) and ignored_top_level:
            directories[:] = [name for name in directories if name not in ignored_top_level]
            files = [name for name in files if name not in ignored_top_level]
        for name in directories + files:
            node = Path(base) / name
            relative = node.relative_to(destination).as_posix()
            info = node.lstat()
            if node.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ReleaseError("Materialized release contains a link or reparse point: " + relative)
            if name in directories:
                if not stat.S_ISDIR(info.st_mode):
                    raise ReleaseError("Materialized release contains a non-directory: " + relative)
                actual_directories.add(relative)
            else:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ReleaseError("Materialized release contains a non-regular file: " + relative)
                actual[relative] = info
    if set(actual) != set(expected) or actual_directories != expected_directories:
        raise ReleaseError("Materialized release inventory differs from the raw Git tree")
    for path, entry in expected.items():
        target = destination.joinpath(*path.split("/"))
        if target.read_bytes() != blobs[entry.oid]:
            raise ReleaseError("Materialized release bytes differ from the raw Git tree: " + path)
        if check_modes and os.name != "nt" and stat.S_IMODE(actual[path].st_mode) != int(entry.mode[-3:], 8):
            raise ReleaseError("Materialized release mode differs from the raw Git tree: " + path)


def materialize_commit(repository, commit, destination, *, mode_manifest=None):
    """Project one raw commit tree exactly, without archive attributes or replace refs."""
    destination = Path(destination)
    if destination.exists():
        raise ReleaseError("Release materialization destination already exists")
    entries = _tree_entries(repository, commit)
    blobs = _tree_blobs(repository, entries)
    try:
        safe_materialize.materialize(destination, entries, blobs)
        _verify_materialized_tree(destination, entries, blobs)
        if mode_manifest is not None:
            write_mode_manifest(mode_manifest, entries)
    except BaseException as exc:
        # The exclusive root creation may have lost to another creator after
        # the preflight exists check.  On failure we do not have a pinned
        # identity proving that the pathname still names our directory, so
        # retain it rather than recursively deleting an ambiguous path.
        if isinstance(exc, ReleaseError):
            raise
        raise ReleaseError("No-follow release materialization failed: " + str(exc)) from exc
    return destination


@contextlib.contextmanager
def validation_checkout(repository, commit, destination):
    """Yield a temporary detached Git worktree of exactly ``commit`` for validation.

    Archive validation also runs default and review-pinned self-test shards in
    the Git-less release projection; cases requiring source Git metadata skip
    there. This checkout exercises those cases (HEAD, attributes, the raw tree).
    The worktree shares the release
    repository's objects, must match the raw tree byte for byte with a clean
    status, and is always removed afterwards.  Windows and POSIX use the same
    command-scoped ``core.autocrlf=false`` checkout; this does not write the
    release repository, its linked-worktree config, or global Git config.
    """
    repository, destination = Path(repository), Path(destination)
    if destination.exists():
        raise ReleaseError("Validation checkout destination already exists")
    entries = _tree_entries(repository, commit)
    blobs = _tree_blobs(repository, entries)
    git_run(repository, "-c", "core.autocrlf=false", "worktree", "add", "--detach", str(destination), commit)
    try:
        if git(destination, "rev-parse", "HEAD").strip() != commit:
            raise ReleaseError("Validation checkout HEAD differs from the release commit")
        if git(destination, "status", "--porcelain=v1", "--untracked-files=all").strip():
            raise ReleaseError("Validation checkout is not a clean checkout of the release commit")
        # Modes follow the checkout umask; Git status above already proves the executable bits.
        _verify_materialized_tree(destination, entries, blobs, ignored_top_level=(".git",), check_modes=False)
        yield destination
    finally:
        git_run(repository, "worktree", "remove", "--force", str(destination))


def version_problems(source):
    problems = []
    try:
        version = (source / "VERSION").read_text(encoding="utf-8").strip()
    except OSError as exc:
        version = None
        problems.append(f"VERSION: {exc}")
    declarations = {}
    patterns = {
        "runtime VERSION": (source / ".agentic/lib/agentic/__init__.py", r'^VERSION = "([0-9]+\.[0-9]+\.[0-9]+)"'),
        "workflow version": (source / ".agentic/workflow-version.yaml", r'"version": "([0-9]+\.[0-9]+\.[0-9]+)"'),
        "README": (source / "README.md", r'Release ([0-9]+\.[0-9]+\.[0-9]+)'),
        "changelog": (source / "CHANGELOG.md", r'^## ([0-9]+\.[0-9]+\.[0-9]+)'),
        "portable skill": (source / "global/awf-portable/SKILL.md", r'Includes AWF ([0-9]+\.[0-9]+\.[0-9]+)'),
        "manifest header": (source / "MANIFEST.json", r'"template_version": "([0-9]+\.[0-9]+\.[0-9]+)"'),
    }
    for label, (path, pattern) in patterns.items():
        try:
            match = re.search(pattern, path.read_text(encoding="utf-8"), re.M)
            declarations[label] = match.group(1) if match else None
        except (OSError, UnicodeError):
            declarations[label] = None
    for label, value in declarations.items():
        if value != version:
            problems.append(f"version disagreement: {label}={value!r}, VERSION={version!r}")
    try:
        runtime = (source / ".agentic/lib/agentic/__init__.py").read_text(encoding="utf-8")
        schema_match = re.search(r'^SCHEMA_REVISION = ([0-9]+)$', runtime, re.M)
        schema_revision = int(schema_match.group(1)) if schema_match else None
    except (OSError, UnicodeError) as exc:
        schema_revision = None
        problems.append(f"runtime schema constant unreadable: {exc}")
    try:
        workflow = json.loads((source / ".agentic/workflow-version.yaml").read_text(encoding="utf-8"))
        workflow_revision = workflow.get("template", {}).get("schema_revision")
    except (OSError, UnicodeError, ValueError) as exc:
        workflow_revision = None
        problems.append(f"workflow schema constant unreadable: {exc}")
    if schema_revision is None or schema_revision != workflow_revision:
        problems.append("schema constants disagree with workflow schema_revision")
    for schema in sorted((source / ".agentic/schemas").glob("*.schema.json")):
        try:
            value = json.loads(schema.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            problems.append(f"schema constant unreadable: {schema.relative_to(source).as_posix()}: {exc}")
            continue
        # These operating inputs have their own wire-format revisions.
        independent_revision = schema.name in {
            "activation-status.schema.json", "operating-config.schema.json",
            "operating-epics.schema.json"}
        # Usage records have a pinned domain revision, independent of the
        # framework schema revision. Unknown contracts still use the latter.
        usage_revision = {
            "run-attribution.schema.json": 1,
            "ticket-attribution-observation.schema.json": 1,
            "ticket-estimate.schema.json": 1,
            "token-forecast.schema.json": 1,
        }.get(schema.name)
        for field in ("schema_version", "version"):
            prop = value.get("properties", {}).get(field, {})
            if field == "version" and usage_revision is not None:
                if type(prop.get("const")) is not int or prop["const"] != usage_revision:
                    problems.append(f"schema constant disagreement: {schema.relative_to(source).as_posix()}#{field}")
            elif (schema_revision is not None and not independent_revision
                    and "const" in prop and prop["const"] != schema_revision):
                problems.append(f"schema constant disagreement: {schema.relative_to(source).as_posix()}#{field}")
    return problems


def generated_file_problems(source):
    """Regenerate every derived source and report the complete changed-path set."""
    def inventory():
        return {path.relative_to(source).as_posix(): path.read_bytes()
                for path in source.rglob("*") if path.is_file()}

    before = inventory()
    problems = []
    for arguments in GENERATORS:
        script = source / arguments[0]
        result = subprocess.run([sys.executable, "-B", str(script), *arguments[1:]],
                                cwd=source, env=child_env(), capture_output=True, text=True,
                                timeout=300, check=False)
        if result.returncode:
            detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic"
            problems.append(f"generated source refresh failed: {arguments[0]}: {detail}")
    after = inventory()
    for name in sorted(set(before) | set(after)):
        if before.get(name) != after.get(name):
            problems.append("stale generated file: " + name)
    return problems


def source_report(repository, commit):
    repository = Path(repository).resolve()
    problems = []
    resolved = git(repository, "rev-parse", f"{commit}^{{commit}}").strip()
    head = git(repository, "rev-parse", "HEAD").strip()
    if resolved != head:
        problems.append(f"requested commit {resolved} is not current HEAD {head}")
    raw = git(repository, "status", "--porcelain=v1", "-z", "--untracked-files=all", text=False)
    entries = [item.decode("utf-8", errors="surrogateescape") for item in raw.split(b"\0") if item]
    tracked = sorted(item for item in entries if not item.startswith("?? "))
    untracked = sorted(item[3:] for item in entries if item.startswith("?? "))
    problems.extend("tracked modification: " + item for item in tracked)
    problems.extend("untracked file: " + item for item in untracked)
    problems.extend(version_problems(repository))
    with tempfile.TemporaryDirectory(prefix="awf-release-inspect-") as raw_temp:
        source = materialize_commit(repository, resolved, Path(raw_temp) / "source")
        problems.extend(version_problems(source))
        problems.extend(generated_file_problems(source))
    return {"commit": resolved, "head": head, "problems": problems,
            "tracked_modifications": tracked, "untracked_files": untracked}


def verify_windows_check(path, expected, commit, version):
    raw = Path(path).read_bytes()
    if not re.fullmatch(r"[0-9a-f]{64}", expected or "") or hashlib.sha256(raw).hexdigest() != expected:
        raise ReleaseError("clean-Windows portable check does not match its independent SHA-256 pin")
    value = json.loads(raw.decode("utf-8"))
    required = {"portable_build": "PASS", "host_skill_install": "PASS", "host_skill_verify": "PASS"}
    if (value.get("format") != "awf-clean-windows-portable-check-1" or value.get("status") != "PASS"
            or value.get("version") != version or value.get("source_commit") != commit
            or value.get("checks") != required):
        raise ReleaseError("clean-Windows portable build/install/verify check is absent, incomplete, or for another commit")
    return {"sha256": expected, "checks": required}


def build_assets(source, output, epoch, mode_manifest):
    output.mkdir(parents=True, exist_ok=False)
    env = os.environ.copy()
    env.update(SOURCE_DATE_EPOCH=str(epoch), PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
    line = (source / "VERSION").read_text(encoding="utf-8").strip().removesuffix(".0")
    source_zip = output / f"agentic-workflow-template-v{line}.zip"
    source_result = run([sys.executable, "-B", str(source / "scripts/build_release.py"),
                         "--output", str(source_zip), "--git-mode-manifest", str(mode_manifest)], cwd=source, env=env)
    run([sys.executable, "-B", str(source / "scripts/build_skill_distribution.py"),
         "--skill-source", str(source / "global/awf-portable"), "--output-dir", str(output / "portable"),
         "--git-mode-manifest", str(mode_manifest), "--skill-git-prefix", "global/awf-portable"],
        cwd=source, env=env)
    assets = [source_zip, output / "portable" / f"AWF-SKILL-v{line}.zip",
              output / "portable" / f"AWF-v{line}-distribution.zip"]
    return assets, json.loads(source_result.stdout)


def default_validations(source, output, env):
    from release_self_test import run_self_test, reconcile_installed_acceptance
    from installed_self_test_fixture import prepare_project, assert_unborn_head
    report = output / "self-test.json"
    aggregate = run_self_test(source, report, timeout=3600, env=env)
    # The source plan defers the installed harness to this manifest-only run.
    # Installation/setup keep their existing fixture budgets; each self-test
    # child gets the same 3600 seconds as a source child, never a whole-suite cap.
    installed_report = output / "installed-self-test.json"
    with tempfile.TemporaryDirectory(prefix="awf-release-installed-") as raw:
        project = Path(raw) / 'project'
        interpreter = prepare_project(source, project, run=subprocess.run, env=child_env(env))
        assert_unborn_head(project, run=subprocess.run, env=child_env(env))
        installed = run_self_test(source, installed_report, timeout=3600, env=env,
                                  installed_root=project, interpreter=interpreter)
    coverage = reconcile_installed_acceptance(aggregate, installed)
    hygiene = run([sys.executable, "-B", str(source / "scripts/release_hygiene.py")], cwd=source, env=env)
    suites = {}
    for label, directory in (("portable_core", source / "global/awf/tests"),
                             ("portable_host", source / "global/awf-portable/tests")):
        result = run([sys.executable, "-B", "-m", "unittest", "discover", "-s", str(directory)], cwd=source, env=env)
        match = re.search(r"Ran ([0-9]+) tests?", result.stderr + result.stdout)
        suites[label] = int(match.group(1)) if match else None
    self_test = json.loads(report.read_text(encoding="utf-8"))
    return {"self_test": self_test.get("tests", {}),
            "self_test_aggregate_sha256": sha256(report), "self_test_shards": aggregate['shard_reports'],
            "installed_self_test_aggregate_sha256": sha256(installed_report),
            "installed_self_test_shards": installed['shard_reports'],
            "coverage_reconciliation": coverage,
            "self_test_plan_sha256": aggregate['plan_sha256'], "release_hygiene": json.loads(hygiene.stdout),
            "portable_suites": suites}


def changelog_notes(source, version):
    text = (source / "CHANGELOG.md").read_text(encoding="utf-8")
    match = re.search(rf"^## {re.escape(version)}\b.*?(?=^## |\Z)", text, re.M | re.S)
    if not match:
        raise ReleaseError("CHANGELOG has no notes for the release version")
    return match.group(0).strip()


def publication_scan_base(repository, commit, version):
    """Resolve the highest earlier SemVer release tag reachable from commit."""
    match = re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version)
    if match is None:
        raise ReleaseError("release VERSION is not canonical MAJOR.MINOR.PATCH SemVer")
    current = tuple(map(int, match.groups()))
    tags = git(repository, "tag", "--merged", commit, "--list", "v[0-9]*").splitlines()
    candidates = []
    for tag in tags:
        parsed = RELEASE_TAG.fullmatch(tag)
        if parsed is None:
            continue
        numeric = tuple(map(int, parsed.groups()))
        if numeric < current:
            candidates.append((numeric, tag))
    if not candidates:
        raise ReleaseError(
            "publication scan has no earlier semantic-version release tag reachable from the release commit")
    _numeric, tag = max(candidates)
    base = git(repository, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}").strip()
    return tag, base


def _publication_scan_command(command, *, cwd):
    return subprocess.run(command, cwd=cwd, env=child_env(), capture_output=True,
                          text=False, timeout=3600, check=False)


def run_publication_scan(repository, scanner_source, base, head, report_path, *, command_runner=None,
                         provider_text=None, expected_sha256=None):
    """Run the shipped publication-scan CLI and bind its exact JSON bytes."""
    command = [sys.executable, "-B", str(Path(scanner_source) / ".agentic/scripts/workflow.py"),
               "--root", str(repository), "publication-scan",
               "--base", base, "--head", head, "--json"]
    if provider_text is not None:
        verify_frozen_file(provider_text, expected_sha256, "provider text")
        command.extend(("--pr-body", str(provider_text)))
    runner = command_runner or _publication_scan_command
    try:
        result = runner(command, cwd=repository)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError(
            f"publication scan command failed before release mutation: {type(exc).__name__}") from None
    raw = result.stdout
    if not isinstance(raw, bytes):
        raise ReleaseError("publication scan command returned non-byte output; release refused")
    try:
        report = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        if result.returncode:
            raise ReleaseError(
                f"publication scan command failed before release mutation with exit {result.returncode}") from None
        raise ReleaseError("publication scan returned malformed JSON; release refused") from None
    if not isinstance(report, dict):
        raise ReleaseError("publication scan returned a non-object report; release refused")
    try:
        Contracts(Path(scanner_source) / ".agentic/schemas").validate("publication-scan", report)
    except ValidationError:
        raise ReleaseError("publication scan report failed contract validation; release refused") from None
    status = report.get("status")
    blocking = report.get("blocking_findings")
    unscanned = report.get("unscanned_count")
    if (status not in {"PASS", "BLOCKED"} or not isinstance(blocking, int) or isinstance(blocking, bool)
            or blocking < 0 or not isinstance(unscanned, int) or isinstance(unscanned, bool)
            or unscanned < 0):
        raise ReleaseError("publication scan returned an invalid status/count report; release refused")
    if report.get("base_sha") != base or report.get("head_sha") != head:
        raise ReleaseError("publication scan report does not bind the selected release base and exact release commit")
    Path(report_path).write_bytes(raw)
    if status == "BLOCKED":
        raise ReleaseError(
            f"publication scan BLOCKED before release mutation: {blocking} blocking finding(s), "
            f"{unscanned} unscanned item(s)")
    if result.returncode:
        raise ReleaseError(
            f"publication scan command failed before release mutation with exit {result.returncode}")
    if blocking or unscanned:
        raise ReleaseError("publication scan PASS contradicts blocking or unscanned counts; release refused")
    receipt = {"status": status, "base_sha": base, "head_sha": head,
               "sha256": hashlib.sha256(raw).hexdigest()}
    if provider_text is not None:
        if (report.get("pr_body_sha256") != expected_sha256
                or report.get("coverage", {}).get("pr_bodies") is not True
                or report.get("additional_pr_body_sha256") != []):
            raise ReleaseError("publication scan provider text digest/coverage mismatch; release refused")
        verify_frozen_file(provider_text, expected_sha256, "provider text")
        receipt["pr_body_sha256"] = expected_sha256
    return receipt


def verify_frozen_file(path, expected_sha256, label):
    """Re-read the consumed file, refusing aliases and changed or missing bytes."""
    try:
        info = Path(path).lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ReleaseError(f"{label} changed file identity; release refused")
        raw = Path(path).read_bytes()
    except OSError:
        raise ReleaseError(f"{label} changed or became unavailable; release refused") from None
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ReleaseError(f"{label} digest mismatch; release refused")
    return raw


def freeze_files(destination, contents, *, mode="100600"):
    """Use the existing exclusive no-follow writer for a new publication directory."""
    entries, blobs = [], {}
    for name, raw in contents.items():
        digest = hashlib.sha256(raw).hexdigest()
        entries.append(TreeEntry(name, mode, digest))
        blobs[digest] = raw
    safe_materialize.materialize(destination, entries, blobs)


def stage_release_assets(assets, recorded_hashes, destination):
    """Create private staging; held handles and draft readback bind the upload."""
    if len(assets) != len(recorded_hashes) or {path.name for path in assets} != set(recorded_hashes):
        raise ReleaseError("release asset inventory mismatch; release refused")
    contents = {path.name: verify_frozen_file(path, recorded_hashes[path.name], "release asset")
                for path in assets}
    private = Path(tempfile.mkdtemp(prefix="upload-assets-", dir=destination.parent))
    destination = private / "files"
    # Set POSIX read-only mode through the materializer's creating descriptor;
    # a later pathname chmod could follow a same-user symlink substitution.
    freeze_files(destination, contents, mode="100400")
    return [destination / path.name for path in assets]


def _open_upload_asset(tree, path):
    """Reuse safeio's deny-write/deny-delete Windows handle, without new FFI."""
    parent, directory, name = tree.parent(path.name)
    if os.name == "nt":
        import msvcrt
        handle = safeio.win_open(parent / name)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            safeio.kernel.CloseHandle(handle)
            raise
    else:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        return os.fdopen(fd, "rb", buffering=0)
    except BaseException:
        os.close(fd)
        raise


@contextlib.contextmanager
def hold_upload_assets(paths, recorded_hashes):
    """Keep verified descriptors (and directory ancestry) open through gh reads.

    Windows sharing denies modification/replacement through the entire upload.
    POSIX modes deter other users, but same-user races require draft readback.
    """
    with contextlib.ExitStack() as stack:
        trees = {parent: stack.enter_context(safeio.Tree(parent)) for parent in {p.parent for p in paths}}
        for path in paths:
            stream = stack.enter_context(_open_upload_asset(trees[path.parent], path))
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise ReleaseError("release asset handle identity mismatch; release refused")
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            after = os.fstat(stream.fileno())
            identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink)
            if (not stat.S_ISREG(after.st_mode) or after.st_nlink != 1
                    or identity(before) != identity(after) or digest != recorded_hashes[path.name]):
                raise ReleaseError("release asset handle digest/identity mismatch; release refused")
        yield


def scan_tag_object(repository, commit, raw):
    """Scan all stored bytes, including headers, without historical allowances."""
    rejected = "TAG_OBJECT_SCAN_REJECTED: release tag object is unscannable or contains forbidden content"
    if not isinstance(raw, bytes) or len(raw) > publication.MAX_TEXT_BYTES or b"\0" in raw:
        raise ReleaseError(rejected)
    try:
        text = raw.decode("utf-8", "strict")
        mapping, _digest, _path = publication.load_mapping(repository)
        environment = publication._safe_env()
        declarations, _digest = publication._head_project_declarations(
            repository, publication._tree(repository, commit, environment), environment)
        detectors, _allows = publication._detectors(mapping, declarations)
        detectors.append(publication.Detector("release.credential", _TAG_CREDENTIAL))
        findings = publication._scan_text(
            text, commit=commit, path="release-tag-object", source="pr_body",
            detectors=detectors, allows=(), force_blocking=True)
        if findings or any(match.group() != RELEASE_TAGGER_EMAIL
                           for match in _TAG_EMAIL.finditer(text)):
            raise ReleaseError(rejected)
    except (UnicodeError, ValidationError, OSError, ValueError):
        raise ReleaseError(rejected) from None


def checked_tag_object(repository, tag, commit, message):
    """Check stored bytes, returning the immutable object ID used by the push."""
    remedy = (f"Release tag object mismatch or unavailable; local tag remains at refs/tags/{tag}; "
              "owner must inspect and remove the mismatching local tag before retrying. No tag was pushed.")
    try:
        raw = git_run(repository, "cat-file", "tag", f"refs/tags/{tag}", text=False).stdout
    except (ReleaseError, OSError, subprocess.SubprocessError):
        raise ReleaseError(remedy) from None
    header, separator, observed_message = raw.partition(b"\n\n")
    lines = header.split(b"\n")
    if (not separator or observed_message != message
            or [line for line in lines if line.startswith(b"object ")] != [b"object " + commit.encode("ascii")]
            or [line for line in lines if line.startswith(b"type ")] != [b"type commit"]
            or [line for line in lines if line.startswith(b"tag ")] != [b"tag " + tag.encode("ascii")]):
        raise ReleaseError(remedy)
    # A closed four-line header prevents alternate/duplicate identity fields.
    # Check the stored identity even though creation pins it: hooks, races and
    # future creation paths must never turn repository-local identity into output.
    tagger = re.escape(b"tagger " + RELEASE_TAGGER) + rb" [0-9]+ [+-](?:[01][0-9]|2[0-3])[0-5][0-9]"
    if len(lines) != 4 or re.fullmatch(tagger, lines[3]) is None:
        raise ReleaseError("TAGGER_IDENTITY_REJECTED: release tagger differs from the reviewed identity; " + remedy)
    try:
        scan_tag_object(repository, commit, raw)
    except ReleaseError as exc:
        raise ReleaseError(str(exc) + "; " + remedy) from None
    framed = b"tag " + str(len(raw)).encode("ascii") + b"\0" + raw
    return (hashlib.sha256(framed) if len(commit) == 64 else hashlib.sha1(framed)).hexdigest()


def verify_draft_assets(repository, tag, release_repo, recorded_hashes, destination, *, gh):
    """Read uploaded bytes back while the release created by this run is draft."""
    remedy = ("Uploaded draft assets mismatch or could not be verified; draft stays unpublished; "
              "owner must delete the draft release, inspect the retained tag, and retry.")
    try:
        destination.mkdir(mode=0o700)
        run([gh, "release", "download", tag, "--repo", release_repo, "--dir", str(destination)], cwd=repository)
        observed = {}
        for path in destination.iterdir():
            if path.name not in recorded_hashes:
                raise ReleaseError(remedy)
            raw = verify_frozen_file(path, recorded_hashes[path.name], "uploaded draft asset")
            observed[path.name] = hashlib.sha256(raw).hexdigest()
        if observed != recorded_hashes:
            raise ReleaseError(remedy)
    except (ReleaseError, OSError, subprocess.SubprocessError, ValidationError):
        raise ReleaseError(remedy) from None


def verify_publication_files(text_files, assets, upload_assets, recorded_hashes):
    for path, digest in text_files.items():
        verify_frozen_file(path, digest, "provider text")
    for path in [*assets, *upload_assets]:
        verify_frozen_file(path, recorded_hashes[path.name], "release asset")


def render_record(commit, manifest_sha256, assets, validations, windows_check, publication_scan):
    return {"format": "awf-release-record-1", "commit": commit,
            "manifest_sha256": manifest_sha256,
            "assets": {path.name: sha256(path) for path in sorted(assets)},
            "validations": validations, "clean_windows_check": windows_check,
            "publication_scan": publication_scan}


def publish(repository, commit, output_dir, windows_check, windows_check_sha256,
            *, dry_run=False, validation_runner=default_validations, gh="gh",
            scan_command_runner=None):
    repository = Path(repository).resolve()
    output_path = Path(output_dir).resolve()
    if output_path == repository or output_path.is_relative_to(repository) or output_path.exists():
        raise ReleaseError("output directory must be new and outside the release repository")
    report = source_report(repository, commit)
    if report["problems"]:
        raise ReleaseError("Release source is not publishable:\n" + "\n".join(report["problems"]))
    commit = report["commit"]
    epoch = int(git(repository, "show", "-s", "--format=%ct", commit).strip())
    with tempfile.TemporaryDirectory(prefix="awf-release-publish-") as raw_temp:
        modes = Path(raw_temp) / "git-modes.json"
        source = materialize_commit(repository, commit, Path(raw_temp) / "source", mode_manifest=modes)
        version = (source / "VERSION").read_text(encoding="utf-8").strip()
        windows = verify_windows_check(windows_check, windows_check_sha256, commit, version)
        output = output_path
        assets, source_proof = build_assets(source, output, epoch, modes)
        env = os.environ.copy()
        env.update(SOURCE_DATE_EPOCH=str(epoch), TMP=str(Path(raw_temp) / "tmp"),
                   TEMP=str(Path(raw_temp) / "tmp"), PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
        Path(env["TMP"]).mkdir()
        with validation_checkout(repository, commit, Path(raw_temp) / "validation") as checkout:
            validations = validation_runner(checkout, output, env)
        _base_tag, base = publication_scan_base(repository, commit, version)
        publication_scan = run_publication_scan(
            repository, source, base, commit, output / "publication-scan.json",
            command_runner=scan_command_runner)
        record = render_record(commit, source_proof["manifest_sha256"], assets, validations, windows,
                               publication_scan)
        tag = "v" + version
        tag_message = f"AWF {version}\n\n{RECORD_PREFIX}{json.dumps(record, sort_keys=True, separators=(',', ':'))}\n"
        body = (changelog_notes(source, version) + "\n\n### Reproducible release record\n\n"
                + "```json\n" + json.dumps(record, indent=2, sort_keys=True) + "\n```\n\n"
                + "This release is a draft. The owner publishes it after review.\n")
        # Encode once. Receipts stay outside these texts to avoid self-reference.
        text_dir = output / "provider-text"
        contents = {"tag-message.txt": tag_message.encode("utf-8"),
                    "release-body.md": body.encode("utf-8")}
        freeze_files(text_dir, contents)
        text_files = {text_dir / name: hashlib.sha256(raw).hexdigest() for name, raw in contents.items()}
        tag_file, body_file = text_dir / "tag-message.txt", text_dir / "release-body.md"
        provider_text_scans = {}
        for label, path in (("tag_message", tag_file), ("release_body", body_file)):
            provider_text_scans[label] = run_publication_scan(
                repository, source, base, commit, output / (label.replace("_", "-") + "-scan.json"),
                command_runner=scan_command_runner, provider_text=path, expected_sha256=text_files[path])
        result = {"status": "DRY_RUN" if dry_run else "DRAFT_CREATED", "tag": tag,
                  "record": record, "tag_message": tag_message, "release_body": body,
                   "assets": [str(path) for path in assets], "remote_changes": not dry_run,
                   "publication_scan": publication_scan, "provider_text_scans": provider_text_scans}
        if dry_run:
            upload_assets = stage_release_assets(assets, record["assets"], output / "upload-assets")
            with hold_upload_assets(upload_assets, record["assets"]):
                verify_publication_files(text_files, assets, upload_assets, record["assets"])
            return result
        # Resolve and validate the release target before any local or remote mutation.
        release_repo = origin_repository(repository)
        push_url = origin_push_url(repository)
        if _parse_repository_url(push_url) != release_repo:
            raise ReleaseError("origin push URL changed while resolving the release target; refusing to publish")
        push_plan = _release_tag_push_plan(repository, tag, gh=gh, origin_url=push_url)
        upload_assets = stage_release_assets(assets, record["assets"], output / "upload-assets")
        with hold_upload_assets(upload_assets, record["assets"]):
            verify_publication_files(text_files, assets, upload_assets, record["assets"])
            git_run(repository, "-c", "tag.gpgSign=false", "tag", "-a", tag, commit,
                    "--cleanup=verbatim", "-F", "-", text=False, input_data=contents["tag-message.txt"],
                    environment=isolated_git_env(extra={
                        "GIT_COMMITTER_NAME": RELEASE_TAGGER_NAME,
                        "GIT_COMMITTER_EMAIL": RELEASE_TAGGER_EMAIL}))
            object_id = checked_tag_object(repository, tag, commit, contents["tag-message.txt"])
            try:
                verify_publication_files(text_files, assets, upload_assets, record["assets"])
            except ReleaseError as exc:
                raise ReleaseError(
                    f"{exc}; local tag remains at refs/tags/{tag}; owner must inspect and remove "
                    "the local tag before retrying. No tag was pushed.") from None
            push_release_tag(repository, tag, gh=gh, origin_url=push_url, plan=push_plan, object_id=object_id)
            try:
                verify_publication_files(text_files, assets, upload_assets, record["assets"])
            except ReleaseError as exc:
                raise ReleaseError(
                    f"{exc}; pushed tag remains at refs/tags/{tag}; owner must inspect the retained "
                    "tag and reconcile local/remote tags before retrying. No draft was created.") from None
            # gh has no local byte-exact draft body readback. Bind its input via
            # stdin only; the frozen file is never reopened by the consumer.
            try:
                run([gh, "release", "create", tag, *map(str, upload_assets), "--repo", release_repo, "--draft", "--verify-tag",
                     "--title", f"AWF {version}", "--notes-file", "-"], cwd=repository,
                    text=False, input_data=contents["release-body.md"])
            except (ReleaseError, OSError, subprocess.SubprocessError) as exc:
                remedy = (
                    f"Release creation failed; pushed tag remains at refs/tags/{tag}; a partial draft "
                    "may exist and stays unpublished; owner must inspect and delete any partial draft, "
                    "inspect the retained tag, and reconcile local/remote tags before retrying.")
                # Keep native Windows sharing refusals observable to callers.
                if isinstance(exc, PermissionError):
                    raise PermissionError(remedy) from exc
                raise ReleaseError(remedy) from None
            verify_draft_assets(repository, tag, release_repo, record["assets"],
                                Path(raw_temp) / "uploaded-assets", gh=gh)
        return result


def tag_record(repository, tag):
    body = git(repository, "for-each-ref", f"refs/tags/{tag}", "--format=%(contents)")
    line = next((item[len(RECORD_PREFIX):] for item in body.splitlines() if item.startswith(RECORD_PREFIX)), None)
    if line is None:
        raise ReleaseError("annotated tag lacks the AWF release record")
    return json.loads(line)


def verify_tag(repository, tag, output_dir, *, gh="gh"):
    repository = Path(repository).resolve()
    output_dir = Path(output_dir).resolve()
    if output_dir == repository or output_dir.is_relative_to(repository) or output_dir.exists():
        raise ReleaseError("verification output directory must be new and outside the repository")
    record = tag_record(repository, tag)
    commit = git(repository, "rev-list", "-n", "1", f"refs/tags/{tag}").strip()
    if record.get("commit") != commit:
        raise ReleaseError("tag target differs from its release record")
    epoch = int(git(repository, "show", "-s", "--format=%ct", commit).strip())
    with tempfile.TemporaryDirectory(prefix="awf-release-verify-") as raw_temp:
        base = Path(raw_temp)
        modes = base / "git-modes.json"
        source = materialize_commit(repository, commit, base / "source", mode_manifest=modes)
        rebuilt, proof = build_assets(source, output_dir, epoch, modes)
        hashes = {path.name: sha256(path) for path in rebuilt}
        if hashes != record.get("assets") or proof["manifest_sha256"] != record.get("manifest_sha256"):
            raise ReleaseError("rebuilt assets or manifest differ from the annotated tag record")
        published = base / "published"
        published.mkdir()
        run([gh, "release", "download", tag, "--repo", origin_repository(repository), "--dir", str(published)],
            cwd=repository)
        observed = {}
        for path in published.iterdir():
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ReleaseError("published release assets differ from the annotated tag record")
            observed[path.name] = sha256(path)
        if observed != hashes:
            raise ReleaseError("published release assets differ from the annotated tag record")
        return {"status": "PASS", "tag": tag, "commit": commit,
                "manifest_sha256": proof["manifest_sha256"], "assets": hashes}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")
    verify = sub.add_parser("verify-release")
    verify.add_argument("--tag", required=True)
    verify.add_argument("--repository", type=Path, default=Path.cwd())
    verify.add_argument("--output-dir", type=Path, required=True)
    verify.add_argument("--gh", default="gh")
    parser.add_argument("--commit")
    parser.add_argument("--repository", type=Path, default=Path.cwd())
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--clean-windows-check", type=Path)
    parser.add_argument("--expected-clean-windows-check-sha256")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--gh", default="gh")
    args = parser.parse_args(argv)
    try:
        if args.command == "verify-release":
            result = verify_tag(args.repository, args.tag, args.output_dir, gh=args.gh)
        else:
            if not all((args.commit, args.output_dir, args.clean_windows_check,
                        args.expected_clean_windows_check_sha256)):
                parser.error("publication requires --commit, --output-dir, --clean-windows-check and its SHA-256 pin")
            result = publish(args.repository, args.commit, args.output_dir, args.clean_windows_check,
                             args.expected_clean_windows_check_sha256, dry_run=args.dry_run, gh=args.gh)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except (ReleaseError, ShardFailure, OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        print(json.dumps({"status": "REJECTED", "reason": str(exc)}, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
