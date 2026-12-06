"""Optional bounded release child pool, with independent filesystem roots.

Threads supervise owned subprocess trees; Python test code runs only in children.
No process is discovered by PID. Cancellation uses safeio's held Job/group.
Each child has a random owner-only root. No child is given a path, variable,
descriptor or argument pointing into a sibling's roots; writable locations do
not collide. This prevents accidental interference, not same-account attacks:
a child deliberately enumerating the host temp folder is NOT contained.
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


def _make_directory(home):
    """Set a new directory's permissions atomically, without changing host ACLs."""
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


def _private_parent():
    """Allocate one random owner-only root with readable, pinnable ancestors."""
    home = Path(tempfile.gettempdir()) / secrets.token_hex(4)
    _make_directory(home)
    return home


def check_path_budget(root, host_temp=None, *, windows=None):
    """Refuse before allocation/launch if known publication fixtures exceed MAX_PATH.

    The retained publication fixture's deepest suffix is 173 characters with
    the current 103-character source member. Recompute for longer source members
    rather than assuming today's inventory; the 70 characters cover fixture
    temporary names and nested materialization. No automatic fallback occurs.
    """
    host = Path(tempfile.gettempdir() if host_temp is None else host_temp)
    longest = max((len(str(p.relative_to(root))) for p in Path(root).rglob('*')
                   if p.is_file() and '.git' not in p.relative_to(root).parts), default=103)
    private_temp = host / '00000000' / 't'
    deepest = len(str(private_temp)) + max(173, 70 + longest)
    if (os.name == 'nt' if windows is None else windows) and deepest > 259:
        raise ValueError(f'concurrent release self-test Windows path budget exceeded '
                         f'({deepest} > 259); choose a shorter host TEMP or explicit sequential mode')
    return deepest


# Scanned self-test/tool consumers: tempfile, Path.home, budgeting, release_trust,
# installed harness/diagnostics, coverage and pip. Aliases are private per child.
WRITABLE_LOCATIONS = {
    'TEMP': 't', 'TMP': 't', 'TMPDIR': 't',
    'AWF_STATE_HOME': 'state', 'AWF_EVIDENCE_DIR': 'evidence',
    'HOME': 'profile', 'USERPROFILE': 'profile',
    'APPDATA': 'roaming', 'LOCALAPPDATA': 'local',
    'XDG_CONFIG_HOME': 'config', 'XDG_CONFIG_DIRS': 'config',
    'XDG_CACHE_HOME': 'cache', 'XDG_DATA_HOME': 'data', 'XDG_DATA_DIRS': 'data',
    'XDG_STATE_HOME': 'state', 'XDG_RUNTIME_DIR': 'runtime',
    'CODEX_HOME': 'codex', 'AWF_TEST_TMP': 't',
    'AWF_ARTIFACT_DIR': 'evidence', 'AWF_WORK_DIR': 'scratch',
    'COVERAGE_FILE': 'coverage/.coverage', 'PIP_CACHE_DIR': 'cache',
    'PIP_LOG': 'evidence/pip.log',
}
OPTIONAL_WRITABLE_LOCATIONS = {
    'PYTHONPYCACHEPREFIX': 'cache/pycache',
    'PIP_BUILD_TRACKER': 'scratch/tracker', 'PIP_TARGET': 'scratch/target',
    'PIP_PREFIX': 'scratch/prefix', 'PIP_SRC': 'scratch/src',
    'PIP_ROOT': 'scratch/root', 'PIP_REPORT': 'evidence/pip-report.json',
    'COVERAGE_DEBUG_FILE': 'evidence/coverage.log',
    'PYTEST_DEBUG_TEMPROOT': 't',
}


_NULL_DEVICE = os.devnull


def _check_git_configuration(environment):
    """Refuse writable ambient config without adding any Git overrides.

    Retain only inherited read-only safe.directory bindings and config-disable
    switches. HOME/XDG are private; trace destinations are removed below.
    Tests that need Git config create it in their own private repositories.
    """
    config = {}
    for key, value in environment.items():
        if key.upper().startswith('GIT_CONFIG'):
            if key.upper() in config:
                raise ValueError('inherited Git configuration has ambiguous names')
            config[key.upper()] = value
    allowed = set()
    for key in ('GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM'):
        value = config.get(key, '')
        if (value.lower() if os.name == 'nt' else value) == _NULL_DEVICE:
            allowed.add(key)
    if config.get('GIT_CONFIG_NOSYSTEM') == '1':
        allowed.add('GIT_CONFIG_NOSYSTEM')
    count = config.get('GIT_CONFIG_COUNT', '0')
    if count.isascii() and count.isdecimal() and int(count) <= len(config):
        allowed.add('GIT_CONFIG_COUNT')
        for index in range(int(count)):
            key, value = f'GIT_CONFIG_KEY_{index}', f'GIT_CONFIG_VALUE_{index}'
            if config.get(key, '').lower() != 'safe.directory' or value not in config:
                raise ValueError('inherited Git configuration may route shared writes; '
                                 'use config-free release children')
            allowed.update((key, value))
    if set(config) - allowed:
        raise ValueError('inherited Git configuration may route shared writes; '
                         'use config-free release children')


def prepare_child(root, target, evidence, shard, env, cancelled, interpreter):
    """Prepare a private source/extraction and, when installed, private runtime.

    The local Git clone has its own index, refs and object bytes. A source
    projection without Git remains an extraction. Evidence and state are never
    placed inside either test tree. Retain all roots for failure inspection.
    """
    environment = child_env(env)
    _check_git_configuration(environment)
    check_path_budget(root)
    home = _private_parent()
    for name in ('t', 'state', 'evidence', 'scratch', 'profile', 'roaming',
                 'local', 'config', 'cache', 'data', 'runtime', 'codex', 'coverage'):
        (home / name).mkdir(mode=0o700)
    def writable_name(key):
        # Windows names ignore case. On POSIX pip accepts an exact PIP_ prefix
        # with case-insensitive option suffixes; other consumers use exact names.
        return key.upper() if os.name == 'nt' or key.startswith('PIP_') else key
    supplied_names = {writable_name(key) for key in environment}
    locations = {**WRITABLE_LOCATIONS, **{key: value for key, value in
        OPTIONAL_WRITABLE_LOCATIONS.items() if key in supplied_names}}
    configs = {'PIP_CONFIG_FILE': _NULL_DEVICE, 'COVERAGE_RCFILE': _NULL_DEVICE}
    if 'COVERAGE_PROCESS_START' in supplied_names:
        configs['COVERAGE_PROCESS_START'] = _NULL_DEVICE
    for key in tuple(environment):
        if writable_name(key) in locations or writable_name(key) in configs or writable_name(key) in {
                'HOMEDRIVE', 'HOMEPATH', 'PYTEST_ADDOPTS', 'PYTEST_PLUGINS'}:
            environment.pop(key)
    environment.update({key: str(home / value) for key, value in locations.items()})
    # pip's null-device setting disables ALL config files (an empty file still
    # permits system config). Coverage and pytest also accept empty null config;
    # no inherited config can redirect their outputs. Always give pip a log.
    environment.update(configs)
    environment['PYTEST_ADDOPTS'] = (f'-c "{_NULL_DEVICE}" '
                                    f'-o "cache_dir={home / "cache/pytest"}"')
    environment.update(HOMEDRIVE=home.drive,
                       HOMEPATH=str(home / 'profile')[len(home.drive):],
                       PYTHONDONTWRITEBYTECODE='1')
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
    from release_self_test import run_self_test, ShardFailure
    # Preserve absent values so review_source gives the sequential CLI refusal.
    review_values = (('--expected-manifest-sha256', args.expected_manifest_sha256),
                     ('--reviews', args.reviews),
                     ('--expected-reviews-sha256', args.expected_reviews_sha256),
                     ('--review-required-paths', args.review_required_paths),
                     ('--expected-review-required-paths-sha256', args.expected_review_required_paths_sha256))
    review_args = [item for flag, value in review_values if value is not None
                   for item in (flag, str(value))]
    try:
        result = run_self_test(root, args.report, timeout=600, jobs=args.self_test_jobs,
                               review_args=review_args, component_only=True)
    except ShardFailure:
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0
