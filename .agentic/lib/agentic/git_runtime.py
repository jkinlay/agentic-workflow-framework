"""Minimum Git runtime policy; callers retain executable and runner authority."""
from __future__ import annotations

import re
import subprocess

from . import ValidationError


MINIMUM_GIT_VERSION = (2, 40, 0)
MINIMUM_GIT_TEXT = ".".join(map(str, MINIMUM_GIT_VERSION))
_VERSION = re.compile(
    r"git version ([0-9]{1,4})\.([0-9]{1,4})\.([0-9]{1,4})"
    r"(?P<vendor>(?:[.-][A-Za-z0-9+~]+)*)"
    r"(?: \(Apple Git-[0-9]+(?:\.[0-9]+)*\))?"
)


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
    if match is None or re.search(r"(?:^|[.-])rc[0-9]*(?:$|[.-])", match["vendor"], re.I):
        return None
    return tuple(int(match[index]) for index in (1, 2, 3))


def require_git_version(run_version):
    """Fail closed using the caller's trusted executable and isolated runner.

    No PATH resolution, environment construction, retry or cached capability
    lives here. The caller must probe the same executable it will operate.
    """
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
