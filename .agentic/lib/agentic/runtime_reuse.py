"""Static, no-follow runtime comparison; existing Python is never executed.

Windows study: only three activation scripts contain build-path-dependent bytes.
For those files we regenerate exactly the observed whole path/prompt lines from
the fresh stage. No substring scrubbing, executable, cfg or RECORD exception is
permitted. Unstudied platforms receive byte comparison without normalization.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shlex

from . import ValidationError
from .safeio import Tree


def _activation_lines(relative, origin):
    path, name = shlex.quote(str(origin)), shlex.quote(origin.name)
    if relative == 'Scripts/activate':
        return [f'        VIRTUAL_ENV=$(cygpath {path})',
                f'        export VIRTUAL_ENV={path}',
                f'VIRTUAL_ENV_PROMPT={name}',
                '    PS1="("' + name + '") ${PS1:-}"']
    if relative == 'Scripts/activate.bat':
        return [f'set "VIRTUAL_ENV={origin}"',
                f'set "PROMPT=({origin.name}) %PROMPT%"',
                f'set "VIRTUAL_ENV_PROMPT={origin.name}"']
    if relative == 'Scripts/activate.fish':
        return [f'set -gx VIRTUAL_ENV {path}', f'set -gx VIRTUAL_ENV_PROMPT {name}',
                '        printf "%s(%s)%s " (set_color 4B8BBE) ' + name + ' (set_color normal)']
    return []


def _activation_origin(existing, canonical):
    """Admit only this final path or its exact AWF staging sibling grammar."""
    raw = existing.read('Scripts/activate.bat')
    prefix = b'set "VIRTUAL_ENV='
    lines = [line for line in raw.splitlines() if line.startswith(prefix)]
    if len(lines) != 1 or not lines[0].endswith(b'"'):
        raise ValidationError('Activation path line is not canonical')
    text = lines[0][len(prefix):-1].decode('utf-8')
    origin = Path(text)
    if (text != str(origin) or str(origin.parent) != str(canonical.parent) or
            (text != str(canonical) and re.fullmatch(r'\.venv\.staging-[0-9a-f]{32}', origin.name) is None)):
        raise ValidationError('Activation build path is not a canonical runtime or staging sibling')
    return origin


def _activation_expected(raw, relative, stage, origin):
    source, destination = _activation_lines(relative, stage), _activation_lines(relative, origin)
    lines = raw.splitlines(keepends=True)
    mapping = {}
    for before, after in zip(source, destination):
        matches = [line for line in lines if line in (before.encode() + b'\n', before.encode() + b'\r\n')]
        if len(matches) != 1:
            raise ValidationError('Fresh activation template has an unstudied path line: ' + relative)
        ending = b'\r\n' if matches[0].endswith(b'\r\n') else b'\n'
        mapping[matches[0]] = after.encode('utf-8') + ending
    return b''.join(mapping.get(line, line) for line in lines)


def _inventory(tree):
    files = tree.file_list()
    # file_list pins every traversed directory, including empty directories.
    # Use those authenticated handles, rather than a second pathname walk.
    directories = frozenset(path.relative_to(tree.root).as_posix() for path in tree._dirs
                            if path.is_relative_to(tree.root))
    return files, directories


def compare_runtime(runtime, stage):
    """Return None for equality, otherwise a replacement reason; execute nothing.

    Tree pins no-follow parents and reads regular, single-link files through
    authenticated descriptors with bounded, stable snapshots. File inventories
    reject links, junctions and special files before reading any leaf bytes.
    The caller retains exclusive installer custody and checks root identities
    at publication (the existing documented non-cooperating-writer boundary).
    """
    runtime, stage = Path(runtime), Path(stage)
    try:
        with Tree(runtime) as existing, Tree(stage) as fresh:
            actual, actual_dirs = _inventory(existing)
            expected, expected_dirs = _inventory(fresh)
            if actual != expected or actual_dirs != expected_dirs:
                return 'Runtime file/directory set differs from the verified fresh stage'
            origin = (_activation_origin(existing, runtime) if os.name == 'nt' and
                      'Scripts/activate.bat' in actual else None)
            for relative in expected:
                raw = fresh.read(relative, maximum=128 * 1024 * 1024)
                if origin is not None and _activation_lines(relative, stage):
                    raw = _activation_expected(raw, relative, stage, origin)
                if existing.read(relative, maximum=128 * 1024 * 1024) != raw:
                    return 'Runtime bytes differ from the verified fresh stage: ' + relative
            if (_inventory(existing) != (actual, actual_dirs) or
                    _inventory(fresh) != (expected, expected_dirs)):
                return 'Runtime file/directory set changed during static comparison'
            existing.check_parents()
            fresh.check_parents()
    except (ValidationError, OSError, UnicodeError, ValueError) as exc:
        return 'Static runtime comparison refused unsafe or unreadable content: ' + str(exc)
    return None
