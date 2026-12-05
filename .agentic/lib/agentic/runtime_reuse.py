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
import sys
from types import SimpleNamespace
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


def _stdlib_activation_lines(relative, origin):
    """Render path-bearing lines with the builder's own template/substitution.

    No venv is created and no existing-runtime code is executed. Only lines
    bearing directory/name/prompt placeholders are eligible for relocation;
    the static comparison still checks every other byte against the fresh tree.
    """
    scripts = Path(venv.__file__).parent / 'scripts'
    name = Path(relative).name
    layout = 'nt' if relative.startswith('Scripts/') else 'posix'
    template = next((path for path in (scripts / 'common' / name, scripts / layout / name)
                     if path.is_file()), None)
    if template is None:
        return []
    context = SimpleNamespace(env_dir=str(origin), env_name=origin.name,
        # Before 3.13 EnvBuilder supplied the surrounding parentheses/space.
        prompt=origin.name if sys.version_info >= (3, 13) else '(' + origin.name + ') ',
        bin_name=relative.split('/')[0],
        env_exe=str(origin / relative.split('/')[0] / ('python.exe' if layout == 'nt' else 'python')),
        script_path=str(template))
    builder = venv.EnvBuilder()
    return [builder.replace_variables(line, context)
            for line in template.read_text(encoding='utf-8').splitlines()
            if any(token in line for token in ('__VENV_DIR__', '__VENV_NAME__', '__VENV_PROMPT__'))]


def _activation_templates(relative, origin):
    """Prefer running stdlib bytes; retain exact historical forms for reuse."""
    yield _stdlib_activation_lines(relative, origin)
    yield _activation_lines(relative, origin)
    if relative == 'bin/activate.csh':
        lines = _activation_lines(relative, origin)
        yield [*lines[:2], '    ' + lines[2]]
    if relative.endswith('/activate'):
        modern = _activation_lines(relative, origin)
        prompt = shlex.quote('(' + origin.name + ') ')
        yield [*modern[:2], 'VIRTUAL_ENV_PROMPT=' + prompt,
               '    PS1="("' + prompt + '") ${PS1:-}"']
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
    # EnvBuilder subclasses may omit setup_scripts. Runtime validity remains
    # the caller's responsibility, as before activation relocation was added.
    # Any present recognized script must have exact supported path lines.
    activation = _WINDOWS_ACTIVATION | _POSIX_ACTIVATION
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



def secure_runtime_permissions(stage):
    """Remove group/world write bits from a fresh, exclusively owned stage.

    Validate the entire no-follow inventory before any mutation. Pinned directory
    descriptors and authenticated single-link file descriptors confine chmod to
    this stage; the sole lib64 -> lib alias is never followed or modified.
    Existing runtimes are only compared, never repaired for reuse.
    """
    if os.name != 'posix':
        return
    with Tree(stage) as tree:
        files, directories, modes, alias = _posix_inventory(tree)
        for relative in sorted(directories):
            if modes[relative] & 0o022:
                descriptor = tree._pin_absolute(tree.root / relative)
                tree.check_parents()
                os.fchmod(descriptor, modes[relative] & ~0o022)
        for relative in files:
            if not modes[relative] & 0o022:
                continue
            expected = tree.entry_identity(relative)
            _parent, handle, name = tree.parent(relative)
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=handle)
            try:
                info = os.fstat(descriptor)
                identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                        identity != expected or stat.S_IMODE(info.st_mode) != modes[relative]):
                    raise ValidationError('RUNTIME_STAGE_PERMISSIONS: file changed: ' + relative)
                tree.check_entry(relative, expected)
                os.fchmod(descriptor, modes[relative] & ~0o022)
                tree.check_entry(relative, expected)
            finally:
                os.close(descriptor)
        secured = {relative: mode & ~0o022 for relative, mode in modes.items()}
        if _posix_inventory(tree) != (files, directories, secured, alias):
            raise ValidationError('RUNTIME_STAGE_PERMISSIONS: inventory changed during normalization')
        tree.check_parents()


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
