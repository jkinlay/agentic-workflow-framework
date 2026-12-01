"""Fixed immutable policy reads beneath host admission, never operational Git.

Only raw object IDs and a validated tracking ref select the two read forms.
The shared native-executable, ACL and isolation boundary is observed afresh.
"""
from pathlib import Path
import os
import re
import subprocess

from . import ValidationError


def _require(condition, reason):
    if not condition:
        raise ValidationError('CODING_STANDARDS_' + reason)


def valid_tracking_ref(ref):
    if not isinstance(ref, str):
        return False
    try:
        ref.encode('utf-8')
    except UnicodeError:
        return False
    return (ref.startswith('refs/remotes/origin/')
        and not ref.endswith(('/', '.')) and '..' not in ref and '@{' not in ref
        and not any(ord(c) <= 32 or ord(c) == 127 or c in '~^:?*[\\' for c in ref)
        and all(part and not part.startswith('.') and not part.endswith('.lock')
                for part in ref.split('/')))


def read_policy(root, *, object_ids=None, tracking_ref=None, maximum):
    """Two fixed raw reads using the existing independent native Git boundary.

    No filters, conversions, archive formats or caller-selected commands are
    admitted. Every operation resolves the executable and its ACL afresh.
    """
    from .child_process import child_env
    from .git_isolation import (independent_policy_read, native_git_executable,
                                isolated_git_environment)
    from .shared_owner_policy import _enclosing_checkouts
    _require(type(maximum) is int and 0 < maximum <= 3 * (1024 * 1024 + 128), 'POLICY_CHANGED')
    if object_ids is not None:
        _require(tracking_ref is None and type(object_ids) in (tuple, list)
            and 1 <= len(object_ids) <= 3 and all(isinstance(oid, bytes)
                and re.fullmatch(rb'(?:[0-9a-f]{40}|[0-9a-f]{64})', oid) for oid in object_ids),
            'POLICY_CHANGED: bounded raw blob identities')
        args = ['cat-file', '--batch']
        input_options = dict(input=b''.join(oid + b'\n' for oid in object_ids))
    else:
        _require(isinstance(tracking_ref, str) and len(tracking_ref) <= 4096
            and valid_tracking_ref(tracking_ref), 'POLICY_CHANGED')
        args = ['for-each-ref', '--count=3',
            '--format=%(refname)%00%(symref)%00%(objectname)%00%(objecttype)%00%(tree)',
            'refs/remotes/origin/HEAD', tracking_ref]
        input_options = dict(stdin=subprocess.DEVNULL)
    safe_directory = Path(root).resolve().as_posix()
    _require('*' not in safe_directory, 'POLICY_CHANGED')
    try:
        with independent_policy_read(root, *_enclosing_checkouts(root)):
            executable = native_git_executable(root)
            environment = isolated_git_environment()
            done = subprocess.run([executable, '--no-replace-objects',
                '-c', 'safe.directory=' + safe_directory,
                '-c', 'core.attributesFile=' + os.devnull,
                '-c', 'core.fsmonitor=false', '-c', 'core.preloadIndex=false',
                '-c', 'core.untrackedCache=false', '-c', 'submodule.recurse=false',
                '-c', 'tar.umask=0002', '-c', 'tar.tar.command=',
                '-c', 'core.autocrlf=false', '-c', 'core.eol=lf',
                '-C', str(root), *args], cwd=str(root), **input_options,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
                env=child_env(environment, strip_extra=[]), timeout=30, check=False)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ValidationError('CODING_STANDARDS_POLICY_CHANGED') from exc
    _require(done.returncode == 0 and len(done.stdout) <= maximum, 'POLICY_CHANGED')
    return done.stdout
