"""Static, no-follow runtime comparison; existing Python is never executed.

Windows and POSIX activation scripts contain build-path-dependent bytes.
For those files we regenerate exactly the observed whole path/prompt lines from
the fresh stage. No substring scrubbing, executable, cfg or RECORD exception is
permitted. All other bytes receive exact comparison.
"""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import stat
import venv

from . import ValidationError
from .safeio import Tree, relative_parts


def _activation_lines(relative, origin):
    path, name = shlex.quote(str(origin)), shlex.quote(origin.name)
    if relative in {'Scripts/activate', 'bin/activate'}:
        return [f'        VIRTUAL_ENV=$(cygpath {path})',
                f'        export VIRTUAL_ENV={path}',
                f'VIRTUAL_ENV_PROMPT={name}',
                '    PS1="("' + name + '") ${PS1:-}"']
    if relative == 'Scripts/activate.bat':
        return [f'set "VIRTUAL_ENV={origin}"',
                f'set "PROMPT=({origin.name}) %PROMPT%"',
                f'set "VIRTUAL_ENV_PROMPT={origin.name}"']
    if relative == 'bin/activate.csh':
        return [f'setenv VIRTUAL_ENV {path}', f'setenv VIRTUAL_ENV_PROMPT {name}',
                '    set prompt = "("' + name + '") $prompt:q"']
    if relative in {'Scripts/activate.fish', 'bin/activate.fish'}:
        return [f'set -gx VIRTUAL_ENV {path}', f'set -gx VIRTUAL_ENV_PROMPT {name}',
                '        printf "%s(%s)%s " (set_color 4B8BBE) ' + name + ' (set_color normal)']
    return []


_WINDOWS_ACTIVATION = frozenset({'Scripts/activate', 'Scripts/activate.bat', 'Scripts/activate.fish'})
_POSIX_ACTIVATION = frozenset({'bin/activate', 'bin/activate.csh', 'bin/activate.fish'})


def _activation_templates(relative, origin):
    """Whole studied lines; support the 3.11/3.12 and 3.13 template families."""
    yield _activation_lines(relative, origin)
    if relative.endswith('/activate'):
        modern = _activation_lines(relative, origin)
        # 3.12's cygpath branch exports on the assignment line.
        yield ['    export ' + modern[0].strip(), '    ' + modern[1].strip(), *modern[2:]]
    prompt = '(' + origin.name + ') '
    if relative == 'Scripts/activate.bat':
        yield [f'set VIRTUAL_ENV={origin}', f'set PROMPT={prompt}%PROMPT%',
               f'set VIRTUAL_ENV_PROMPT={prompt}']
        yield [f'set "VIRTUAL_ENV={origin}"', f'set PROMPT={prompt}%PROMPT%',
               f'set "VIRTUAL_ENV_PROMPT={prompt}"']
    for quote in (lambda value: '"' + value + '"', shlex.quote):
        path, name = quote(str(origin)), quote(prompt)
        if relative.endswith('/activate'):
            suffix = ['    PS1=' + (quote(prompt + '${PS1:-}') if quote is not shlex.quote
                                     else name + '"${PS1:-}"'),
                      '    VIRTUAL_ENV_PROMPT=' + name]
            yield ['VIRTUAL_ENV=' + path, *suffix]
            yield ['    export VIRTUAL_ENV=$(cygpath ' + path + ')',
                   '    export VIRTUAL_ENV=' + path, *suffix]
        elif relative == 'bin/activate.csh':
            yield ['setenv VIRTUAL_ENV ' + path,
                   '    set prompt = ' + (quote(prompt + '$prompt') if quote is not shlex.quote
                                          else name + '"$prompt"'),
                   '    setenv VIRTUAL_ENV_PROMPT ' + name]
        elif relative.endswith('/activate.fish'):
            yield ['set -gx VIRTUAL_ENV ' + path, '    set -gx VIRTUAL_ENV_PROMPT ' + name,
                   '        printf "%s%s%s" (set_color 4B8BBE) ' + name + ' (set_color normal)']


def _activation_expected(raw, relative, stage, origin):
    lines = raw.splitlines(keepends=True)
    for source, destination in zip(_activation_templates(relative, stage), _activation_templates(relative, origin)):
        if not source:
            continue
        mapping = {}
        for before, after in zip(source, destination):
            matches = [line for line in lines if line in (before.encode() + b'\n', before.encode() + b'\r\n')]
            if len(matches) != 1:
                break
            ending = b'\r\n' if matches[0].endswith(b'\r\n') else b'\n'
            mapping[matches[0]] = after.encode('utf-8') + ending
        else:
            result = b''.join(mapping.get(line, line) for line in lines)
            if stage != origin and stage.name.startswith('.venv.staging-') and stage.name.encode('utf-8') in result:
                raise ValidationError('RUNTIME_ACTIVATION_UNEXPECTED: unstudied staging text in ' + relative)
            return result
    raise ValidationError('RUNTIME_ACTIVATION_TEMPLATE: missing or unstudied staging path line: ' + relative)


def relocate_activation(stage, canonical):
    """Bind staged activation bytes to final placement before publishing the stage.

    Validate the complete plan before any safe write. The builder owns this fresh
    stage exclusively; its caller retains and rechecks the stage root identity.
    The sole permitted POSIX lib64 directory alias is checked by the builder and
    is never followed by this scan.
    """
    stage, canonical = Path(stage), Path(canonical)
    if (stage / 'Scripts').is_dir():
        # Windows 3.11/3.12 omit fish. Require every script actually shipped by
        # this trusted builder, rather than making a missing current script optional.
        templates = Path(venv.__file__).parent / 'scripts'
        activation = frozenset(relative for relative in _WINDOWS_ACTIVATION
                               if any((templates / layout / Path(relative).name).is_file()
                                      for layout in ('common', 'nt')))
    else:
        activation = _POSIX_ACTIVATION
    planned = {}
    with Tree(stage) as tree:
        def unreadable(error):
            raise ValidationError('RUNTIME_ACTIVATION_UNREADABLE: incomplete stage inventory') from error
        for directory, _directories, files in os.walk(stage, followlinks=False, onerror=unreadable):
            for name in files:
                relative = (Path(directory) / name).relative_to(stage).as_posix()
                raw = tree.read(relative, maximum=128 * 1024 * 1024)
                if relative in activation:
                    planned[relative] = (raw, _activation_expected(raw, relative, stage, canonical))
                elif (stage.name.encode('utf-8') in raw or str(stage).encode('utf-8') in raw or
                      shlex.quote(str(stage)).encode('utf-8') in raw):
                    raise ValidationError('RUNTIME_ACTIVATION_UNEXPECTED: staging path in ' + relative)
        if set(planned) != activation:
            raise ValidationError('RUNTIME_ACTIVATION_MISSING: ' + ', '.join(sorted(activation - set(planned))))
        for relative, (expected, replacement) in sorted(planned.items()):
            if tree.read(relative) != expected:
                raise ValidationError('RUNTIME_ACTIVATION_CHANGED: ' + relative)
            tree.write(relative, replacement, authority='transaction')
        tree.check_parents()


def _inventory(tree):
    if os.name == 'posix':
        return _posix_inventory(tree)
    files = tree.file_list()
    # file_list pins every traversed directory, including empty directories.
    # Use those authenticated handles, rather than a second pathname walk.
    directories = frozenset(path.relative_to(tree.root).as_posix() for path in tree._dirs
                            if path.is_relative_to(tree.root))
    return files, directories, {}, None


def _posix_inventory(tree):
    """Inventory pinned no-follow entries, except CPython's exact root alias.

    Never open or traverse lib64. Retain its namespace identity and exact target
    for the second inventory; the two trees compare only presence and target.
    This exception is local to runtime comparison, not safeio.Tree callers.
    """
    files, directories, modes = [], set(), {}
    alias = None

    def walk(directory):
        nonlocal alias
        handle = tree._pin_absolute(directory)
        relative_dir = directory.relative_to(tree.root).as_posix()
        directories.add(relative_dir)
        modes[relative_dir] = stat.S_IMODE(os.fstat(handle).st_mode)
        with os.scandir(handle) as entries:
            for entry in entries:
                relative = (directory / entry.name).relative_to(tree.root).as_posix()
                relative_parts(relative)
                info = os.stat(entry.name, dir_fd=handle, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    if relative != 'lib64':
                        raise ValidationError('Linked source entry: ' + relative)
                    target = os.readlink(entry.name, dir_fd=handle)
                    if target != 'lib':
                        raise ValidationError('Unsafe runtime lib64 alias target')
                    alias = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, target)
                elif getattr(info, 'st_file_attributes', 0) & 0x400:
                    raise ValidationError('Linked source entry: ' + relative)
                elif stat.S_ISDIR(info.st_mode):
                    walk(directory / entry.name)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    files.append(relative)
                    modes[relative] = stat.S_IMODE(info.st_mode)
                else:
                    raise ValidationError('Unsupported source file: ' + relative)
    walk(tree.root)
    return sorted(files), frozenset(directories), modes, alias


def compare_runtime(runtime, stage):
    """Return None for equality, otherwise a replacement reason; execute nothing.

    Tree pins no-follow parents and reads regular, single-link files through
    authenticated descriptors with bounded, stable snapshots. File inventories
    reject links, junctions and special files before reading any leaf bytes,
    except matching top-level POSIX lib64 -> lib aliases, never followed.
    POSIX file/directory permission bits must match; existing group/world write
    permission refuses reuse. Mode comparison does not apply on Windows.
    The caller retains exclusive installer custody and checks root identities
    at publication (the existing documented non-cooperating-writer boundary).
    """
    runtime, stage = Path(runtime), Path(stage)
    try:
        with Tree(runtime) as existing, Tree(stage) as fresh:
            actual_inventory, expected_inventory = _inventory(existing), _inventory(fresh)
            actual, actual_dirs, actual_modes, actual_alias = actual_inventory
            expected, expected_dirs, expected_modes, expected_alias = expected_inventory
            if (actual != expected or actual_dirs != expected_dirs or
                    (actual_alias is None) != (expected_alias is None)):
                return 'Runtime file/directory set differs from the verified fresh stage'
            if any(mode & 0o022 for mode in actual_modes.values()):
                return 'Runtime has group- or world-writable file/directory permissions'
            if actual_modes != expected_modes:
                return 'Runtime file/directory permission bits differ from the verified fresh stage'
            for relative in expected:
                raw = fresh.read(relative, maximum=128 * 1024 * 1024)
                if relative in _WINDOWS_ACTIVATION | _POSIX_ACTIVATION:
                    raw = _activation_expected(raw, relative, stage, runtime)
                if existing.read(relative, maximum=128 * 1024 * 1024) != raw:
                    return 'Runtime bytes differ from the verified fresh stage: ' + relative
            if (_inventory(existing) != actual_inventory or
                    _inventory(fresh) != expected_inventory):
                return 'Runtime inventory or permissions changed during static comparison'
            existing.check_parents()
            fresh.check_parents()
    except (ValidationError, OSError, UnicodeError, ValueError) as exc:
        return 'Static runtime comparison refused unsafe or unreadable content: ' + str(exc)
    return None
