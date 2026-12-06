"""Optional bounded release child pool, with independent filesystem roots.

Threads supervise owned subprocess trees; Python test code runs only in children.
No process is discovered by PID. Cancellation uses safeio's held Job/group.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import secrets
import tempfile
import stat
import threading

from agentic.child_process import child_env
from agentic.safeio import run_bounded


def shard_jobs(value):
    """A deliberately small opt-in bound; sequential remains the default."""
    if isinstance(value, str) and value in {'1', '2', '3'}:
        return int(value)
    if type(value) is not int or value not in (1, 2, 3):
        raise ValueError('self-test jobs must be 1, 2 or 3')
    return value


class ChildFailure(Exception):
    def __init__(self, shard, cause, log_path, timing):
        super().__init__(str(cause))
        self.shard, self.cause = shard, cause
        self.log_path, self.timing = log_path, timing


@contextmanager
def shard_results(count, jobs, execute):
    """Yield in plan order; fail immediately in workers, cancel, and join all.

    A failed report is as terminal as a nonzero exit or a deadline. No retries
    or fallback occur. Pending tasks observe cancellation before any launch.
    """
    jobs = shard_jobs(jobs)
    cancelled = threading.Event()
    first_failure = []
    lock = threading.Lock()

    def task(index):
        if cancelled.is_set():
            return None
        try:
            return execute(index, cancelled)
        except BaseException as exc:
            with lock:
                if not first_failure:
                    first_failure.append(exc)
            cancelled.set()
            raise

    if jobs == 1:
        yield (task(index) for index in range(count))
        return
    executor = ThreadPoolExecutor(max_workers=jobs, thread_name_prefix='awf-release-shard')
    futures = []
    try:
        futures = [executor.submit(task, index) for index in range(count)]
        def ordered():
            for future in futures:
                try:
                    result = future.result()
                except BaseException:
                    raise first_failure[0]
                if first_failure:
                    raise first_failure[0]
                yield result
        yield ordered()
    finally:
        cancelled.set()
        for future in futures:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)


def _copy_tree(source, destination, *, merge=False, include_git=False):
    """Copy bytes, never hardlink. Keep only internal relative symlinks.

    This permits a venv's internal lib64 link without sharing an outside tree.
    Reparse points, absolute links and links escaping the copy are refused.
    """
    source = Path(source).resolve()
    excluded = {'.tmp-tests', '__pycache__'} | (set() if include_git else {'.git'})
    for base, directories, files in os.walk(source, followlinks=False):
        for name in directories + files:
            path = Path(base) / name
            relative = path.relative_to(source)
            if relative.parts[0] in excluded:
                continue
            info = path.lstat()
            if path.is_symlink():
                link = Path(os.readlink(path))
                if link.is_absolute() or not path.resolve(strict=True).is_relative_to(source):
                    raise ValueError('shard copy contains an external link')
            elif getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ValueError('shard copy contains a reparse point')
            elif not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError('shard copy contains a non-regular entry')
        directories[:] = [n for n in directories if n not in excluded]
    shutil.copytree(source, destination, symlinks=True, dirs_exist_ok=merge,
                    ignore=shutil.ignore_patterns(*excluded))


def _private_parent():
    """Create one unguessable owner-only parent outside pool evidence.

    Reuse safeio's native ACL bindings/owner-rights descriptor on Windows;
    creation supplies the ACL atomically, never tightening an inherited ACL.
    Same-account children are not a security boundary against deliberate scans
    of the general host TEMP or disk. No pool directory or sibling map is given.
    """
    home = Path(tempfile.gettempdir()) / secrets.token_hex(16)
    if os.name != 'nt':
        home.mkdir(mode=0o700)
    else:
        from agentic import safeio
        ctypes, wintypes = safeio.ctypes, safeio.wintypes
        class SecurityAttributes(ctypes.Structure):
            _fields_ = [('size', wintypes.DWORD), ('descriptor', ctypes.c_void_p),
                        ('inherit', wintypes.BOOL)]
        descriptor = ctypes.c_void_p()
        if not safeio.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                'D:P(A;OICI;FA;;;OW)', 1, ctypes.byref(descriptor), None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
            create = safeio.kernel.CreateDirectoryW
            create.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
            create.restype = wintypes.BOOL
            if not create(str(home), ctypes.byref(attributes)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            safeio.kernel.LocalFree(descriptor)
    return home


def prepare_child(root, target, evidence, shard, env, cancelled, interpreter):
    """Prepare a private source/extraction and, when installed, private runtime.

    The local Git clone has its own index, refs and object bytes. A source
    projection without Git remains an extraction. Evidence and state are never
    placed inside either test tree. Retain all roots for failure inspection.
    """
    home = _private_parent()
    for name in ('temp', 'state', 'evidence', 'scratch', 'profile', 'roaming',
                 'local', 'config', 'cache', 'data', 'runtime'):
        (home / name).mkdir(mode=0o700)
    environment = child_env(env, extra={
        'TEMP': str(home / 'temp'), 'TMP': str(home / 'temp'),
        'TMPDIR': str(home / 'temp'), 'AWF_STATE_HOME': str(home / 'state'),
        'AWF_EVIDENCE_DIR': str(home / 'evidence'),
        'HOME': str(home / 'profile'), 'USERPROFILE': str(home / 'profile'),
        'HOMEDRIVE': home.drive, 'HOMEPATH': str(home / 'profile')[len(home.drive):],
        'APPDATA': str(home / 'roaming'), 'LOCALAPPDATA': str(home / 'local'),
        'XDG_CONFIG_HOME': str(home / 'config'), 'XDG_CONFIG_DIRS': str(home / 'config'),
        'XDG_CACHE_HOME': str(home / 'cache'), 'XDG_DATA_HOME': str(home / 'data'),
        'XDG_DATA_DIRS': str(home / 'data'), 'XDG_STATE_HOME': str(home / 'state'),
        'XDG_RUNTIME_DIR': str(home / 'runtime'),
        'PYTHONDONTWRITEBYTECODE': '1',
    })
    # Path-based Python controls must not redirect a source copy's imports.
    for key in tuple(environment):
        if (key.upper() in {'PYTHONPATH', 'PYTHONHOME', 'PYTHONUSERBASE'}
                or key.upper().startswith('GIT_') and not key.upper().startswith('GIT_CONFIG_')):
            environment.pop(key)
    source = home / 'source'
    if (root / '.git').exists():
        done = run_bounded(['git', 'clone', '--no-local', '--no-hardlinks', '--no-checkout', '--template=', '--', str(root), str(source)],
                           cwd=home, env=environment, timeout=300, cancel_event=cancelled)
        if done.returncode:
            raise ValueError('private local source checkout failed')
        # Populate only the private index; copy the verified working bytes ourselves.
        # This avoids checking out a second, unverified tree before overlaying it.
        done = run_bounded(['git', '--git-dir', str(source / '.git'), '--work-tree', str(source),
                            'read-tree', 'HEAD'], cwd=home, env=environment, timeout=300,
                           cancel_event=cancelled)
        if done.returncode:
            raise ValueError('private source index preparation failed')
        _copy_tree(root, source, merge=True)
    else:
        _copy_tree(root, source)
    child_target = source
    if target != root:
        child_target = home / 'project'
        if (target / '.git').exists() and not (target / '.git').is_dir():
            raise ValueError('installed shard cannot share external Git metadata')
        _copy_tree(target, child_target, include_git=True)
        runtime = Path(interpreter).resolve()
        if not runtime.is_relative_to(target / '.agentic/.venv'):
            raise ValueError('installed shard requires its target runtime')
        interpreter = child_target / runtime.relative_to(target)
        environment['VIRTUAL_ENV'] = str(child_target / '.agentic/.venv')
        environment['PATH'] = str(interpreter.parent) + os.pathsep + environment.get('PATH', '')
    return home, source, child_target, environment, interpreter


def component_pool(root, args):
    """Source self_test CLI wiring; component checks never qualify release."""
    import json
    from release_review import review_arguments
    from release_self_test import run_self_test, ShardFailure
    try:
        result = run_self_test(root, args.report, timeout=600, jobs=args.self_test_jobs,
                               review_args=['--expected-manifest-sha256', args.expected_manifest_sha256 or '',
                                            *review_arguments(args)], component_only=True)
    except ShardFailure:
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0
