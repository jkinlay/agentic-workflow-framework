"""Minimum Git runtime policy; callers retain executable and runner authority."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import subprocess
from threading import Lock

from . import ValidationError


MINIMUM_GIT_VERSION = (2, 40, 0)
MINIMUM_GIT_TEXT = ".".join(map(str, MINIMUM_GIT_VERSION))
_VERSION = re.compile(
    r"git version ([0-9]{1,4})\.([0-9]{1,4})\.([0-9]{1,4})"
    r"(?P<vendor>(?:[.+~-][A-Za-z0-9]+)*)"
    r"(?: \(Apple Git-[0-9]+(?:\.[0-9]+)*\))?"
)
_PRERELEASE = re.compile(r"(?:^|[^A-Za-z])(?:rc|beta|alpha|pre|dev)", re.I)
_QUALIFIED = {}
_QUALIFICATION_LOCK = Lock()


def parse_git_version(output):
    """Parse release versions, including Windows, Apple and distro suffixes."""
    if isinstance(output, bytes):
        try:
            output = output.decode("ascii", "strict")
        except UnicodeError:
            return None
    if not isinstance(output, str) or len(output) > 4096:
        return None
    match = _VERSION.fullmatch(output.rstrip("\r\n"))
    if match is None or _PRERELEASE.search(match["vendor"]):
        return None
    return tuple(int(match[index]) for index in (1, 2, 3))


def _executable_identity(executable):
    """Bind a caller-trusted resolved path to its current native file identity."""
    try:
        path = Path(executable).resolve(strict=True)
        info = path.stat()
    except (OSError, RuntimeError, ValueError):
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (os.path.normcase(str(path)), info.st_dev, info.st_ino, info.st_mode,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def require_git_version(run_version, *, executable=None):
    """Qualify through the caller's trusted executable and isolated runner.

    Cache only success for an unchanged executable identity, shared by callers
    for this process. Missing identity cannot establish a reusable qualification.
    Caller trust checks still run on every operation; this never resolves PATH,
    constructs an environment, retries, or qualifies a different executable.
    """
    if executable is None:
        return _probe_git_version(run_version)
    with _QUALIFICATION_LOCK:
        identity = _executable_identity(executable)
        if identity is not None and identity in _QUALIFIED:
            return _QUALIFIED[identity]
        version = _probe_git_version(run_version)
        if identity is not None:
            if _executable_identity(executable) != identity:
                raise ValidationError(
                    "GIT_RUNTIME: trusted executable identity changed during --version; "
                    "reviewed-tree equality is unverified. Retry with a stable trusted executable.")
            _QUALIFIED[identity] = version
        return version


def _probe_git_version(run_version):
    """Failures, including malformed or unsupported versions, never enter cache."""
    detected = "unknown"
    reason = "missing or malformed --version output"
    try:
        result = run_version()
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        reason = "--version execution failed: " + type(exc).__name__
    else:
        if result.returncode != 0:
            reason = f"--version failed with exit {result.returncode}"
        else:
            version = parse_git_version(result.stdout)
            if version is not None:
                detected = ".".join(map(str, version))
                if version >= MINIMUM_GIT_VERSION:
                    return version
                reason = "runtime is too old"
    raise ValidationError(
        f"GIT_RUNTIME: detected {detected}; required {MINIMUM_GIT_TEXT}; {reason}. "
        f"Upgrade the trusted native Git executable to Git {MINIMUM_GIT_TEXT} or later and retry."
    )


def unsupported_merge_option(result):
    """Recognize option rejection without publishing untrusted stderr."""
    error = result.stderr
    if isinstance(error, bytes):
        error = error.decode("ascii", "replace")
    return result.returncode == 129 or bool(re.search(
        r"(?:unknown|unrecognized|unsupported|invalid) (?:option|switch)", error or "", re.I))
