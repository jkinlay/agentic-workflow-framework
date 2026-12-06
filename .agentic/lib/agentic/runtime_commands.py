"""Canonical installed runtime paths and copy/paste-safe shell commands."""
from __future__ import annotations

import os
import re
import shlex
import stat
import sys
from pathlib import Path

from . import VERSION
from .safeio import resolve_received_root


_POWERSHELL_QUOTE_TRANSLATION = {
    ord(quote): quote * 2 for quote in ("'", "\u2018", "\u2019", "\u201a", "\u201b")
}


def installed_paths(root, *, platform=None):
    root = resolve_received_root(root)
    windows = (platform or os.name) == "nt"
    interpreter = (root / ".agentic" / ".venv" /
                   (Path("Scripts") / "python.exe" if windows else Path("bin") / "python"))
    entry_point = root / ".agentic" / "scripts" / "workflow.py"
    return root, interpreter, entry_point


def powershell_quote(value):
    """Quote one literal PowerShell argument without Markdown or backslash escapes."""
    value = str(value)
    if str.__contains__(value, "\x00") or str.__contains__(value, "\r") or str.__contains__(value, "\n"):
        raise ValueError("PowerShell command arguments must fit on one line")
    return "'" + str.translate(value, _POWERSHELL_QUOTE_TRANSLATION) + "'"


def powershell_command(interpreter, entry_point, root, arguments):
    fields = ["&", powershell_quote(interpreter), "-B", "-I", powershell_quote(entry_point),
              "--root", powershell_quote(root), *[powershell_quote(item) for item in arguments]]
    return " ".join(fields)


def _provision_host(root):
    runtime = root / '.agentic' / '.venv'
    executable = Path(sys.executable).resolve()
    base = getattr(sys, '_base_executable', None)
    host = sys.executable
    # Before Python 3.14, -S can hide a venv in sys.prefix; the base
    # executable still identifies its host interpreter.
    if (sys.prefix != sys.base_prefix or executable.is_relative_to(runtime) or
            (base and Path(base).resolve() != executable)):
        host = 'HOST_PYTHON'
        if base:
            candidate = Path(base).resolve()
            if (candidate.is_file() and not candidate.is_relative_to(runtime) and
                    (sys.prefix == sys.base_prefix or not candidate.is_relative_to(Path(sys.prefix).resolve()))):
                host = str(candidate)
    return host


def _render_provision_command(host, entry_point, root):
    """Format the observed paths; perform no filesystem I/O."""
    arguments = ['provision-runtime', '--wheelhouse', 'ABS_WHEELHOUSE']
    posix = [str(host), '-B', '-I', str(entry_point), '--root', str(root), *arguments]
    return ('PowerShell: ' + powershell_command(host, entry_point, root, arguments) +
            '\nPOSIX sh: ' + shlex.join(posix))


def provision_command(root):
    # Recovery output retains main's canonical spelling, including under -S.
    root, _, entry_point = installed_paths(root)
    return _render_provision_command(_provision_host(root), entry_point, root)


def _runtime_anomaly(path):
    return ('WARNING: Runtime recovery anomaly: ' + repr(str(path)) +
            '. Inspect under owner control; no cleanup command is safe to recommend. '
            'This entry is not ignored by Git and must not be committed.')


def runtime_backup_warning(path):
    """Render owner-only cleanup advice; never execute a cleanup operation."""
    path = Path(path)
    try:
        metadata = os.lstat(path)
        reparse = getattr(metadata, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
        if (re.fullmatch(r'\.venv\.(?:backup|staging)-[0-9a-f]{32}', path.name) is None or
                not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode) or reparse):
            return _runtime_anomaly(path)
        quoted = powershell_quote(path)
    except (OSError, ValueError):
        return _runtime_anomaly(path)
    path = str(path)
    return ("WARNING: Retained runtime directory: " + path +
            ". Once satisfied with recovery, remove this retained directory yourself. "
            "This directory is not ignored by Git and must not be committed.\n"
            "PowerShell: Remove-Item -LiteralPath " + quoted + " -Recurse -Force\n"
            "POSIX sh: rm -rf -- " + shlex.quote(path))


def runtime_backup_warnings(root):
    """Observe runtime siblings without traversing or changing retained bytes."""
    parent = resolve_received_root(root) / '.agentic'
    try:
        paths = sorted(path for path in parent.iterdir()
                       if path.name.startswith(('.venv.backup-', '.venv.staging-')))
    except FileNotFoundError:
        return []
    except OSError:
        return ['WARNING: Runtime recovery inventory unavailable; inspect .agentic/.venv.backup-* and .venv.staging-* under owner control.']
    warnings = []
    for path in paths:
        try:
            warnings.append(runtime_backup_warning(path))
        except (OSError, ValueError):
            warnings.append(_runtime_anomaly(path))
    return warnings


def _root_traverses_link(root):
    """Observe links in the named path, without confusing lexical aliases."""
    for component in (root, *root.parents):
        try:
            metadata = component.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if (stat.S_ISLNK(metadata.st_mode) or
                getattr(metadata, 'st_reparse_tag', None) ==
                getattr(stat, 'IO_REPARSE_TAG_MOUNT_POINT', 0xA0000003)):
            return True
    return False


def command_catalog(root, *, platform=None):
    selected_root = Path(root).absolute()
    root, interpreter, entry_point = installed_paths(root, platform=platform)
    from . import ValidationError
    from .canonical import load
    from .shared_owner_policy import shared_owner_warnings
    from .jira_owner_visibility import jira_owner_warnings, warning_lines
    warnings = runtime_backup_warnings(root)
    try:
        warnings.extend(item['code'] + ': ' + item['message'] for item in
                        shared_owner_warnings(load(root / '.agentic/PROJECT_CONFIG.yaml'))
                        if item['code'] == 'SHARED_OWNER_AUTOMATION_ACCOUNT')
    except (ValidationError, OSError, ValueError):
        # Doctor remains available for missing or invalid configuration.
        pass
    warnings.extend(item for item in warning_lines(jira_owner_warnings(root)) if item not in warnings)
    try:
        from .operating import inspect_operating
        operating = inspect_operating(root, load(root / '.agentic/PROJECT_CONFIG.yaml'))
        budget = operating.get('budgeting', {})
        if operating['status'] == 'ACCEPTED' and 'accounting_enabled' in budget:
            warnings.append('Budgeting (effective): accounting=' + ('ON' if budget['accounting_enabled'] else 'OFF') +
                '; enforcement=' + ('ON' if budget['enforcement_enabled'] else 'OFF') +
                '; mode=' + budget.get('enforcement_mode', 'strict') +
                '; per ticket=' + format(budget['max_tokens_per_ticket'], ',') +
                '; project lifetime=' + format(budget['max_tokens_per_project'], ','))
    except (ValidationError, OSError, ValueError):
        pass  # Validation/status retain configuration refusals; doctor stays available.
    commands = [
        ("adoption", ["preflight"], 0),
        ("verification", ["verify-installation"], 0),
        ("validation", ["validate-config"], 0),
        ("status", ["status"], 0),
        ("operating", ["operating", "show"], 0),
    ]
    return {
        "format": "awf-doctor-1",
        "template_version": VERSION,
        "root": str(root),
        **({"canonical_root": str(root)} if _root_traverses_link(selected_root) else {}),
        "runtime": {
            "interpreter": str(interpreter),
            "entry_point": str(entry_point),
            "interpreter_exists": interpreter.is_file(),
            "entry_point_exists": entry_point.is_file(),
        },
        "shell": "powershell",
        "warnings": warnings,
        "commands": [
            {"purpose": purpose,
             "command": powershell_command(interpreter, entry_point, root, arguments),
             "expected_exit_codes": [expected]}
            for purpose, arguments, expected in commands
        ],
        "long_argument_transport": {
            "method": "literal_argv",
            "detail": "Every supported value, including long hashes and paths, is passed as one literal argv element with PowerShell single-quote escaping. No generic JSON carrier or response-file transport is implemented.",
        },
        # Extension point for PR 4: doctor deliberately does not aggregate activation blockers.
        "activation_summary": {
            "status": "EXTENSION_POINT",
            "detail": "Activation-blocker aggregation is supplied by status, not this command.",
        },
        "execution_authority": False,
        "next_action": (_render_provision_command(_provision_host(root), entry_point, root)
                        if not interpreter.is_file() else None),
    }


def render_doctor(report):
    lines = [
        "AWF doctor",
        "Interpreter: " + report["runtime"]["interpreter"],
        "Entry point: " + report["runtime"]["entry_point"],
    ]
    lines.extend(item["purpose"] + ": " + item["command"] for item in report["commands"])
    lines.extend(report.get("warnings", []))
    lines.append("Activation summary: EXTENSION_POINT (status owns activation blockers)")
    if report.get("next_action"):
        lines.append("Next: " + report["next_action"])
    return "\n".join(lines) + "\n"
