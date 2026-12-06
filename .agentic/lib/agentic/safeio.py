"""Confined file operations using pinned directories and no-follow reads.

Windows: directory handles deny delete-sharing, preventing ancestor swaps while
held. POSIX: operations use open directory descriptors and O_NOFOLLOW. Existing
hardlinked regular files are rejected. Writes replace a new temporary inode.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import base64
import hashlib
import json
import math
import os
import re
from pathlib import Path, PurePosixPath
import signal
import stat
import subprocess
import tempfile
import threading
import time
from types import MappingProxyType
import uuid

from . import ValidationError
from . import child_process
from .child_process import (
    ChildProcessPolicyError,
    OperationBudget,
    RunnerPolicy,
    child_env,
    render_diagnostic,
)


_LEGACY_STDOUT_LIMIT = 8 * 1024 * 1024
_LEGACY_STDERR_LIMIT = 8 * 1024 * 1024
_LEGACY_WATCHED_LIMIT = 1024 * 1024
_DEFAULT_STDIN_LIMIT = 1024 * 1024
_SNAPSHOT_SINGLE_READ_MAXIMUM = 1024 * 1024


@dataclass(frozen=True, init=False)
class ChildEnvironmentSnapshot:
    """Immutable child environment with exclusions resolved at capture time.

    Construction always applies the reviewed runtime policy and provider-key
    filtering. Capture a new snapshot for each operation; reuse never reads
    configuration or accepts unvalidated replacement environment values.
    """

    environment: MappingProxyType = field(repr=False)
    _strip_extra: tuple = field(repr=False)

    def __init__(self, base=None):
        strip_extra = sorted(child_process.configured_child_env_strip_extra())
        environment = child_env(base, strip_extra=strip_extra)
        object.__setattr__(self, "environment", MappingProxyType(environment))
        object.__setattr__(self, "_strip_extra", tuple(strip_extra))

    @classmethod
    def capture(cls, base=None):
        return cls(base)


def run_bounded(argv, *, stdin=None, cwd=None, env=None, timeout=60,
                stdout_limit=_LEGACY_STDOUT_LIMIT,
                stderr_limit=_LEGACY_STDERR_LIMIT,
                watched_files=(), watched_file_limit=_LEGACY_WATCHED_LIMIT,
                stdin_limit=_DEFAULT_STDIN_LIMIT, aggregate_output_limit=None,
                cancel_event=None, stream_sink=None, policy=None,
                operation_budget=None, retain_stdout=True,
                environment_snapshot=None, deadline=None):
    """Run one owned process tree with bounded input, output, and artifacts.

    Existing callers may keep supplying the historical channel caps. New
    operations select an immutable ``RunnerPolicy``. A selected policy is
    closed: caller-selected cap or timeout overrides are refused. The optional
    ``OperationBudget`` is shared and non-resettable across related launches.
    ``retain_stdout=False`` requires a sink and omits stdout from the result;
    all bytes still count against the same channel, aggregate and operation
    caps. A ``ChildEnvironmentSnapshot`` replaces per-launch policy resolution
    only when explicitly supplied, and cannot be combined with ``env``.
    An absolute monotonic ``deadline`` includes launch, execution and cleanup;
    two seconds are reserved for cleanup inside that deadline. OS process
    creation cannot be preempted; a late launch is terminated and fails closed.
    """
    if (not isinstance(argv, (list, tuple)) or not argv
            or any(not isinstance(value, str) for value in argv)):
        raise ValidationError("SUBPROCESS_ARGV: command arguments are invalid")
    if policy is not None:
        if not isinstance(policy, RunnerPolicy):
            raise ValidationError("SUBPROCESS_POLICY: runner policy is invalid")
        if (timeout != 60
                or stdout_limit != _LEGACY_STDOUT_LIMIT
                or stderr_limit != _LEGACY_STDERR_LIMIT
                or watched_file_limit != _LEGACY_WATCHED_LIMIT
                or stdin_limit != _DEFAULT_STDIN_LIMIT
                or aggregate_output_limit is not None):
            raise ValidationError("SUBPROCESS_POLICY: closed policy cannot be overridden")
        timeout = policy.timeout
        stdin_limit = policy.stdin_limit
        stdout_limit = policy.stdout_limit
        stderr_limit = policy.stderr_limit
        aggregate_output_limit = policy.aggregate_output_limit
        watched_file_limit = policy.watched_file_limit
    if aggregate_output_limit is None:
        aggregate_output_limit = stdout_limit + stderr_limit
    if not all(type(value) is int and value >= 0 for value in (
            stdin_limit, stdout_limit, stderr_limit,
            aggregate_output_limit, watched_file_limit)):
        raise ValidationError("SUBPROCESS_CAP: stream limits are invalid")
    if aggregate_output_limit > stdout_limit + stderr_limit:
        raise ValidationError("SUBPROCESS_CAP: aggregate limit exceeds channel limits")
    if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
            or timeout <= 0):
        raise ValidationError("SUBPROCESS_TIMEOUT: timeout is invalid")
    # An explicit deadline is shared by related operations. Reserve cleanup
    # inside it, before launch; never restart the clock after Popen returns.
    shared_deadline = deadline
    if shared_deadline is not None:
        if (not isinstance(shared_deadline, (int, float))
                or isinstance(shared_deadline, bool) or not math.isfinite(shared_deadline)):
            raise ValidationError("SUBPROCESS_TIMEOUT: deadline is invalid")
        started = time.monotonic()
        shared_deadline = min(shared_deadline, started + timeout)
        run_deadline = shared_deadline - 2
        if started >= run_deadline:
            raise ValidationError("SUBPROCESS_TIMEOUT: deadline has no execution time remaining")
    if (not isinstance(watched_files, (list, tuple))
            or any(not isinstance(value, (str, os.PathLike))
                   for value in watched_files)):
        raise ValidationError("SUBPROCESS_WATCH: watched files are invalid")
    if operation_budget is not None and not isinstance(operation_budget, OperationBudget):
        raise ValidationError("SUBPROCESS_OPERATION_BUDGET: budget is invalid")
    if cancel_event is not None and not callable(getattr(cancel_event, "is_set", None)):
        raise ValidationError("SUBPROCESS_CANCEL: cancellation event is invalid")
    if stream_sink is not None and not callable(stream_sink):
        raise ValidationError("SUBPROCESS_STREAM_SINK: sink must be callable")
    if type(retain_stdout) is not bool or (not retain_stdout and stream_sink is None):
        raise ValidationError("SUBPROCESS_STREAM_SINK: nonretaining stdout requires a sink")
    if environment_snapshot is not None:
        if type(environment_snapshot) is not ChildEnvironmentSnapshot or env is not None:
            raise ValidationError("SUBPROCESS_ENVIRONMENT: invalid or conflicting snapshot")
    input_bytes = None
    if stdin is not None:
        input_bytes = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
        if not isinstance(input_bytes, bytes):
            raise ValidationError("SUBPROCESS_STDIN: stdin must be bytes or text")
        if len(input_bytes) > stdin_limit:
            raise ValidationError("SUBPROCESS_STDIN_LIMIT: stdin exceeded its cap")
    if cancel_event is not None and cancel_event.is_set():
        raise ValidationError("SUBPROCESS_CANCELLED: operation was cancelled before launch")

    watchers = []
    try:
        for value in watched_files:
            watchers.append(_PinnedWatchedOutput(value, watched_file_limit))
    except BaseException:
        for watcher in watchers:
            watcher.close()
        raise

    if operation_budget is not None:
        try:
            operation_budget.start_operation()
        except ChildProcessPolicyError as exc:
            for watcher in watchers:
                watcher.close()
            raise ValidationError("SUBPROCESS_OPERATION_BUDGET: operation cap exceeded") from exc

    job = None
    process = None
    try:
        job = _WindowsJob() if os.name == "nt" else None
        popen_arguments = {}
        if os.name == "nt":
            popen_arguments["creationflags"] = job.creationflags
        else:
            popen_arguments["start_new_session"] = True
        process = subprocess.Popen(
            list(argv), cwd=cwd,
            env=child_env(
                env if environment_snapshot is None else environment_snapshot.environment,
                strip_extra=(None if environment_snapshot is None
                             else list(environment_snapshot._strip_extra))),
            shell=False, close_fds=True,
            stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen_arguments,
        )
        if job is not None:
            job.attach_and_resume(process)
    except BaseException:
        if process is not None and process.poll() is None:
            try:
                process.kill()
                if shared_deadline is None:
                    process.wait()
                else:
                    process.wait(timeout=max(0, shared_deadline - time.monotonic()))
            except (OSError, subprocess.TimeoutExpired):
                pass
        if job is not None:
            job.close()
        for stream in (() if process is None else
                       (process.stdin, process.stdout, process.stderr)):
            if stream is not None:
                stream.close()
        for watcher in watchers:
            watcher.close()
        raise

    captured = {"stdout": bytearray(), "stderr": bytearray()}
    channel_sizes = {"stdout": 0, "stderr": 0}
    state_lock = threading.Lock()
    sink_lock = threading.Lock()
    issues = []
    stdout_eof = False
    read_errors = set()
    aggregate_size = 0
    stop = threading.Event()

    def drain(name, stream, limit):
        nonlocal aggregate_size, stdout_eof
        try:
            while True:
                # BufferedReader.read(size) may wait for the entire requested
                # size. read1 keeps streaming latency bounded to one pipe read.
                chunk = stream.read1(65536)
                if not chunk:
                    if name == "stdout":
                        with state_lock:
                            stdout_eof = chunk == b""
                    return
                with state_lock:
                    issue = None
                    if channel_sizes[name] + len(chunk) > limit:
                        issue = name
                    elif aggregate_size + len(chunk) > aggregate_output_limit:
                        issue = "aggregate"
                    elif operation_budget is not None:
                        try:
                            operation_budget.consume(len(chunk))
                        except ChildProcessPolicyError:
                            issue = "operation_budget"
                    if issue is None:
                        channel_sizes[name] += len(chunk)
                        if name != "stdout" or retain_stdout:
                            captured[name].extend(chunk)
                        aggregate_size += len(chunk)
                    elif not issues:
                        issues.append(issue)
                        stop.set()
                if issue is not None:
                    return
                if stream_sink is not None:
                    try:
                        with sink_lock:
                            stream_sink(name, bytes(chunk))
                    except BaseException as exc:
                        with state_lock:
                            if not issues:
                                issues.append("stream_sink")
                                issues.append(exc)
                                stop.set()
                        return
        except BaseException:
            # Preserve the historical runner outcome, but never let a lost
            # reader authenticate a completed usage stream.
            with state_lock:
                read_errors.add(name)
            raise
        finally:
            try:
                stream.close()
            except BaseException:
                with state_lock:
                    read_errors.add(name)
                raise

    def write_stdin():
        try:
            if input_bytes:
                process.stdin.write(input_bytes)
                process.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass

    threads = []
    started_threads = []
    input_thread = None
    input_thread_started = False
    if shared_deadline is None:
        run_deadline = time.monotonic() + timeout
    tree_cleanup_attempted = False
    cleanup_error = None
    cleanup_deadline = shared_deadline if shared_deadline is not None else run_deadline

    def terminate_tree():
        nonlocal tree_cleanup_attempted, cleanup_error
        tree_cleanup_attempted = True
        try:
            if shared_deadline is None:
                _terminate_owned_tree(process, job)
            else:
                _terminate_owned_tree(process, job, deadline=shared_deadline)
        except BaseException as exc:
            cleanup_error = exc
            raise

    def wait_leader():
        if shared_deadline is None and cleanup_error is None:
            process.wait()
        else:
            process.wait(timeout=max(0, cleanup_deadline - time.monotonic()))

    reason = None
    try:
        threads = [
            threading.Thread(
                target=drain, args=("stdout", process.stdout, stdout_limit), daemon=True),
            threading.Thread(
                target=drain, args=("stderr", process.stderr, stderr_limit), daemon=True),
        ]
        if input_bytes is not None:
            input_thread = threading.Thread(target=write_stdin, daemon=True)
        for thread in threads:
            thread.start()
            started_threads.append(thread)
        if input_thread is not None:
            input_thread.start()
            input_thread_started = True
        while process.poll() is None:
            if stop.wait(0.01):
                reason = issues[0]
                break
            if cancel_event is not None and cancel_event.is_set():
                reason = "cancelled"
                break
            if time.monotonic() >= run_deadline:
                reason = "timeout"
                break
            for watcher in watchers:
                try:
                    watcher.check()
                except _WatchedFileLimit:
                    reason = "result_file"
                    break
                except (OSError, ValidationError):
                    reason = "watch"
                    break
            if reason is not None:
                break
        # A completed leader does not authorize detached descendants. Reap the
        # owned group/job before joining inherited pipes.
        terminate_tree()
        wait_leader()
        for watcher in watchers:
            try:
                watcher.finalize()
            except _WatchedFileLimit:
                if reason is None:
                    reason = "result_file"
            except (OSError, ValidationError):
                if reason is None:
                    reason = "watch"
    finally:
        try:
            try:
                if process.poll() is None and not tree_cleanup_attempted:
                    terminate_tree()
            finally:
                if cleanup_error is not None:
                    # Tree cleanup is fallible. Directly kill the held leader,
                    # close the Job before waiting, and preserve the first error.
                    try:
                        if process.poll() is None:
                            process.kill()
                    except OSError:
                        pass
                    finally:
                        if job is not None:
                            job.close()
                    try:
                        wait_leader()
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                elif process.poll() is None:
                    wait_leader()
            joins = ([input_thread] if input_thread_started else []) + started_threads
            for thread in joins:
                thread.join(timeout=(5 if shared_deadline is None and cleanup_error is None else
                                     max(0, cleanup_deadline - time.monotonic())))
            undrained = any(thread.is_alive() for thread in joins)
            if shared_deadline is not None and undrained and cleanup_error is None:
                raise ValidationError("SUBPROCESS_TREE_CLEANUP: pipe threads did not drain")
            # Closing a buffered pipe with a live reader can block on its lock.
            # After failed cleanup, daemon readers retain their own pipe handles.
            streams = () if cleanup_error is not None and undrained else (
                process.stdin, process.stdout, process.stderr)
            for stream in streams:
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        finally:
            try:
                if job is not None:
                    job.close()
            finally:
                for watcher in watchers:
                    watcher.close()

    if shared_deadline is not None and time.monotonic() >= shared_deadline:
        reason = "timeout"
    if reason is None and issues:
        reason = issues[0]
    messages = {
        "stdout": "SUBPROCESS_STDOUT_LIMIT: owned child exceeded its stdout cap",
        "stderr": "SUBPROCESS_STDERR_LIMIT: owned child exceeded its stderr cap",
        "aggregate": "SUBPROCESS_AGGREGATE_LIMIT: owned child exceeded its aggregate output cap",
        "operation_budget": "SUBPROCESS_OPERATION_BUDGET: shared operation budget exceeded",
        "stream_sink": "SUBPROCESS_STREAM_SINK: streaming sink refused output",
        "result_file": "SUBPROCESS_RESULT_FILE_LIMIT: watched output exceeded its cap",
        "watch": "SUBPROCESS_WATCH: watched output was unsafe or exceeded its cap",
        "cancelled": "SUBPROCESS_CANCELLED: owned process tree was cancelled",
        "timeout": "SUBPROCESS_TIMEOUT: owned process tree exceeded its timeout",
    }
    if reason is not None:
        failure = ValidationError(messages[reason])
        failure.returncode = process.returncode
        failure.stdout_eof = stdout_eof
        failure.stdout_read_error = bool(read_errors)
        failure.completion_error = reason not in {"cancelled", "timeout"}
        raise failure
    result = subprocess.CompletedProcess(
        list(argv), process.returncode,
        bytes(captured["stdout"]), bytes(captured["stderr"]),
    )
    result.watched_outputs = tuple(watcher.snapshot for watcher in watchers)
    result.stdout_eof = stdout_eof
    result.stdout_read_error = bool(read_errors)
    result.completion_error = False
    return result


def _terminate_owned_tree(process, job, *, deadline=None):
    """Terminate only the process tree created by ``run_bounded``."""
    if os.name == "nt":
        if job is not None:
            job.terminate() if deadline is None else job.terminate(deadline=deadline)
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    class FileInformation(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("created", wintypes.FILETIME),
            ("accessed", wintypes.FILETIME), ("written", wintypes.FILETIME), ("volume", wintypes.DWORD),
            ("size_high", wintypes.DWORD), ("size_low", wintypes.DWORD), ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD)]
    class FileDispositionInformation(ctypes.Structure):
        _fields_ = [("delete_file", wintypes.BOOLEAN)]
    class FileDispositionInformationEx(ctypes.Structure):
        _fields_ = [("flags", wintypes.DWORD)]
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(FileInformation)]
    kernel.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                   wintypes.DWORD]
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    advapi.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
                                      wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi.GetFileSecurityW.restype = wintypes.BOOL
    advapi.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    advapi.SetFileSecurityW.restype = wintypes.BOOL
    advapi.SetSecurityDescriptorControl.argtypes = [ctypes.c_void_p, wintypes.WORD, wintypes.WORD]
    advapi.SetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [wintypes.LPCWSTR,
        wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    advapi.GetSecurityDescriptorControl.argtypes = [ctypes.c_void_p,
        ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD)]
    advapi.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi.IsValidSecurityDescriptor.argtypes = [ctypes.c_void_p]
    advapi.IsValidSecurityDescriptor.restype = wintypes.BOOL
    kernel.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel.SetFileAttributesW.restype = wintypes.BOOL
    kernel.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                                  ctypes.c_void_p, ctypes.c_void_p]
    kernel.SetFileTime.restype = wintypes.BOOL

    class StreamInformation(ctypes.Structure):
        _fields_ = [('size', ctypes.c_longlong), ('name', wintypes.WCHAR * 296)]

    kernel.FindFirstStreamW.argtypes = [wintypes.LPCWSTR, ctypes.c_int,
        ctypes.POINTER(StreamInformation), wintypes.DWORD]
    kernel.FindFirstStreamW.restype = wintypes.HANDLE
    kernel.FindNextStreamW.argtypes = [wintypes.HANDLE, ctypes.POINTER(StreamInformation)]
    kernel.FindNextStreamW.restype = wintypes.BOOL
    kernel.FindClose.argtypes = [wintypes.HANDLE]
    kernel.FindClose.restype = wintypes.BOOL
    kernel.CreateIoCompletionPort.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE, ctypes.c_size_t, wintypes.DWORD]
    kernel.CreateIoCompletionPort.restype = wintypes.HANDLE
    kernel.GetQueuedCompletionStatus.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD]
    kernel.GetQueuedCompletionStatus.restype = wintypes.BOOL
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateJobObject.restype = wintypes.BOOL
    kernel.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
    kernel.QueryInformationJobObject.restype = wintypes.BOOL
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    kernel.IsProcessInJob.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Thread32First.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel.Thread32First.restype = wintypes.BOOL
    kernel.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel.Thread32Next.restype = wintypes.BOOL
    kernel.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenThread.restype = wintypes.HANDLE
    kernel.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel.ResumeThread.restype = wintypes.DWORD
    INVALID_HANDLE = wintypes.HANDLE(-1).value
    FILE_DISPOSITION_INFO = 4
    FILE_DISPOSITION_INFO_EX = 21
    FILE_DISPOSITION_FLAG_DELETE = 0x1
    FILE_DISPOSITION_FLAG_POSIX_SEMANTICS = 0x2
    FILE_DISPOSITION_FLAG_IGNORE_READONLY_ATTRIBUTE = 0x10
    FILE_ATTRIBUTE_READONLY = 0x1
    _CREATE_SUSPENDED = 0x00000004

    class ThreadEntry32(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD),
            ("usage", wintypes.DWORD),
            ("thread_id", wintypes.DWORD),
            ("owner_process_id", wintypes.DWORD),
            ("base_priority", wintypes.LONG),
            ("delta_priority", wintypes.LONG),
            ("flags", wintypes.DWORD),
        ]

    class JobBasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("per_process_user_time_limit", ctypes.c_longlong),
            ("per_job_user_time_limit", ctypes.c_longlong),
            ("limit_flags", wintypes.DWORD),
            ("minimum_working_set_size", ctypes.c_size_t),
            ("maximum_working_set_size", ctypes.c_size_t),
            ("active_process_limit", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority_class", wintypes.DWORD),
            ("scheduling_class", wintypes.DWORD),
        ]

    class JobIoCounters(ctypes.Structure):
        _fields_ = [
            ("read_operation_count", ctypes.c_ulonglong),
            ("write_operation_count", ctypes.c_ulonglong),
            ("other_operation_count", ctypes.c_ulonglong),
            ("read_transfer_count", ctypes.c_ulonglong),
            ("write_transfer_count", ctypes.c_ulonglong),
            ("other_transfer_count", ctypes.c_ulonglong),
        ]

    class JobExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("basic_limit_information", JobBasicLimitInformation),
            ("io_info", JobIoCounters),
            ("process_memory_limit", ctypes.c_size_t),
            ("job_memory_limit", ctypes.c_size_t),
            ("peak_process_memory_used", ctypes.c_size_t),
            ("peak_job_memory_used", ctypes.c_size_t),
        ]

    class JobCompletionPort(ctypes.Structure):
        _fields_ = [("key", ctypes.c_void_p), ("port", wintypes.HANDLE)]

    class JobProcessIdList(ctypes.Structure):
        _fields_ = [("assigned", wintypes.DWORD), ("count", wintypes.DWORD),
                    ("identities", ctypes.c_size_t * 4096)]

    class JobBasicAccountingInformation(ctypes.Structure):
        _fields_ = [
            ("total_user_time", ctypes.c_longlong),
            ("total_kernel_time", ctypes.c_longlong),
            ("period_user_time", ctypes.c_longlong),
            ("period_kernel_time", ctypes.c_longlong),
            ("page_fault_count", wintypes.DWORD),
            ("total_processes", wintypes.DWORD),
            ("active_processes", wintypes.DWORD),
            ("terminated_processes", wintypes.DWORD),
        ]

    class _WindowsJob:
        """Kill-on-close Job that owns every descendant of one runner launch."""

        def __init__(self):
            self._port = None
            self._attached = False
            self._drained = False
            self._handle = kernel.CreateJobObjectW(None, None)
            if not self._handle:
                raise ctypes.WinError(ctypes.get_last_error())
            limits = JobExtendedLimitInformation()
            limits.basic_limit_information.limit_flags = 0x00002000
            if not kernel.SetInformationJobObject(
                    self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                error = ctypes.get_last_error()
                kernel.CloseHandle(self._handle)
                self._handle = None
                raise ctypes.WinError(error)

            # Register before assignment so every NEW_PROCESS, including a child
            # born during termination, precedes ACTIVE_PROCESS_ZERO in this queue.
            self._port = kernel.CreateIoCompletionPort(INVALID_HANDLE, None, 0, 1)
            if not self._port:
                error = ctypes.get_last_error()
                self.close()
                raise ctypes.WinError(error)
            association = JobCompletionPort(1, self._port)
            if not kernel.SetInformationJobObject(
                    self._handle, 7, ctypes.byref(association), ctypes.sizeof(association)):
                error = ctypes.get_last_error()
                self.close()
                raise ctypes.WinError(error)

        @property
        def creationflags(self):
            return _CREATE_SUSPENDED

        def attach_and_resume(self, process):
            """Attach a newly created suspended child, then permit execution."""
            if not kernel.AssignProcessToJobObject(self._handle, process._handle):
                raise ctypes.WinError(ctypes.get_last_error())
            self._attached = True
            snapshot = kernel.CreateToolhelp32Snapshot(0x00000004, 0)
            if snapshot == INVALID_HANDLE:
                raise ctypes.WinError(ctypes.get_last_error())
            thread_handle = None
            try:
                entry = ThreadEntry32()
                entry.size = ctypes.sizeof(entry)
                present = kernel.Thread32First(snapshot, ctypes.byref(entry))
                while present:
                    if entry.owner_process_id == process.pid:
                        thread_handle = kernel.OpenThread(0x0002, False, entry.thread_id)
                        if not thread_handle:
                            raise ctypes.WinError(ctypes.get_last_error())
                        if kernel.ResumeThread(thread_handle) == 0xFFFFFFFF:
                            raise ctypes.WinError(ctypes.get_last_error())
                        return
                    present = kernel.Thread32Next(snapshot, ctypes.byref(entry))
                raise OSError("new child has no resumable primary thread")
            finally:
                if thread_handle:
                    kernel.CloseHandle(thread_handle)
                kernel.CloseHandle(snapshot)

        def terminate(self, *, deadline=None):
            if not self._handle or self._drained:
                return
            # Terminate the owned Job first. Enumeration before termination alone
            # misses descendants born in that window. Completion notifications
            # cover the entire membership lifetime, including those late births.
            deadline = min(time.monotonic() + 2, deadline) if deadline is not None else time.monotonic() + 2
            handles = []
            try:
                if not kernel.TerminateJobObject(self._handle, 1):
                    raise ctypes.WinError(ctypes.get_last_error())
                if not self._attached:
                    self._drained = True
                    return
                observed_zero = False
                observed_members = 0
                while True:
                    if time.monotonic() >= deadline:
                        raise ValidationError('SUBPROCESS_TREE_CLEANUP: cleanup deadline exhausted')
                    message = wintypes.DWORD()
                    key = ctypes.c_size_t()
                    identity = ctypes.c_void_p()
                    remaining = (0 if observed_zero else
                                 max(0, int((deadline - time.monotonic()) * 1000)))
                    if not kernel.GetQueuedCompletionStatus(
                            self._port, ctypes.byref(message), ctypes.byref(key),
                            ctypes.byref(identity), remaining):
                        if observed_zero and ctypes.get_last_error() == 258:
                            accounting = JobBasicAccountingInformation()
                            if not kernel.QueryInformationJobObject(
                                    self._handle, 1, ctypes.byref(accounting),
                                    ctypes.sizeof(accounting), None):
                                raise ctypes.WinError(ctypes.get_last_error())
                            if accounting.active_processes == 0:
                                if accounting.total_processes != observed_members:
                                    raise ValidationError('SUBPROCESS_TREE_CLEANUP: job membership unobserved')
                                break
                            observed_zero = False
                            continue
                        raise ValidationError('SUBPROCESS_TREE_CLEANUP: job completion unobserved')
                    if key.value != 1:
                        raise ValidationError('SUBPROCESS_TREE_CLEANUP: unexpected job completion')
                    if message.value == 6:  # JOB_OBJECT_MSG_NEW_PROCESS
                        observed_members += 1
                        handle = kernel.OpenProcess(0x00101000, False, identity.value)
                        if not handle:
                            if ctypes.get_last_error() == 87:  # Already exited.
                                continue
                            raise ctypes.WinError(ctypes.get_last_error())
                        member = wintypes.BOOL()
                        if not kernel.IsProcessInJob(handle, self._handle, ctypes.byref(member)):
                            kernel.CloseHandle(handle)
                            raise ctypes.WinError(ctypes.get_last_error())
                        # Exit can remove membership before the process handle
                        # signals. Retain even a no-longer-member handle. PID
                        # reuse can only cause a bounded refusal, never a kill
                        # or a false claim that the original process exited.
                        # Preserve the previous 4096-handle observation bound.
                        if len(handles) >= 4096:
                            kernel.CloseHandle(handle)
                            raise ValidationError('SUBPROCESS_TREE_CLEANUP: observation capacity exceeded')
                        handles.append(handle)
                    elif message.value == 4:  # JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO
                        # A prior empty state may be queued before termination.
                        # Drain subsequent births/exits before trusting this event.
                        observed_zero = True
                    if time.monotonic() >= deadline:
                        raise ValidationError('SUBPROCESS_TREE_CLEANUP: owned job did not drain')
                # Accounting/notification can precede handle signaling. Wait for
                # all retained identities, rather than treating accounting as exit.
                for handle in handles:
                    remaining = max(0, int((deadline - time.monotonic()) * 1000))
                    if kernel.WaitForSingleObject(handle, remaining) != 0:
                        raise ValidationError('SUBPROCESS_TREE_CLEANUP: owned member did not exit')
                if time.monotonic() >= deadline:
                    raise ValidationError('SUBPROCESS_TREE_CLEANUP: cleanup deadline exhausted')
                self._drained = True
            finally:
                for handle in handles:
                    kernel.CloseHandle(handle)

        def close(self):
            if self._handle:
                kernel.CloseHandle(self._handle)
                self._handle = None
            if self._port:
                kernel.CloseHandle(self._port)
                self._port = None

    def win_open(path, directory=False, lock=False, allow_hardlinks=False,
                 shared_write=False):
        # FILE_LIST_DIRECTORY makes the directory handle participate in sharing
        # checks. A metadata-only handle does not enforce denied delete sharing.
        access = 0x81 if directory else (0xC0000000 if lock else 0x80000000)
        share = 7 if shared_write else (3 if directory or lock else 1)
        flags = 0x00200000 | (0x02000000 if directory else 0)
        handle = kernel.CreateFileW(str(path), access, share, None, 4 if lock else 3, flags, None)
        if handle == INVALID_HANDLE:
            error = ctypes.WinError(ctypes.get_last_error())
            error.filename = str(path)
            raise error
        info = FileInformation()
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            error = ctypes.WinError(ctypes.get_last_error())
            error.filename = str(path)
            kernel.CloseHandle(handle)
            raise error
        if (info.attributes & 0x400 or bool(info.attributes & 0x10) != directory
                or (not directory and not allow_hardlinks and info.links != 1)):
            kernel.CloseHandle(handle)
            raise ValidationError(f"Refusing link, reparse point, or wrong file type: {path}")
        return handle

    def _win_metadata_temp(path, *, disposable=False):
        """Create an unpublished owner-only leaf with rights to restore metadata.

        A parent's inherited modify-only ACEs need not grant WRITE_OWNER. Use
        creation security, rather than changing an existing target's DACL, so
        owner/group restoration remains possible until the original ACL is set.
        """
        class SecurityAttributes(ctypes.Structure):
            _fields_ = [('size', wintypes.DWORD), ('descriptor', ctypes.c_void_p),
                        ('inherit', wintypes.BOOL)]

        descriptor = ctypes.c_void_p()
        if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                'D:P(A;;FA;;;OW)', 1, ctypes.byref(descriptor), None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
            raw = kernel.CreateFileW(str(path), 0xC0000000 | (0x10000 if disposable else 0),
                                     3, ctypes.byref(attributes), 1,
                                     0x00200000 | (0x04000000 if disposable else 0), None)
            if raw == INVALID_HANDLE:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.LocalFree(descriptor)
        try:
            return msvcrt.open_osfhandle(raw, os.O_WRONLY | os.O_BINARY)
        except BaseException:
            kernel.CloseHandle(raw)
            raise

    def _win_set_file_information(handle, information_class, information):
        if not kernel.SetFileInformationByHandle(
                handle, information_class, ctypes.byref(information), ctypes.sizeof(information)):
            raise ctypes.WinError(ctypes.get_last_error())

    def _windows_set_mode(fd, mode):
        """Set the unpublished leaf's read-only bit through its creating handle."""
        class BasicInformation(ctypes.Structure):
            _fields_ = [('created', ctypes.c_longlong), ('accessed', ctypes.c_longlong),
                        ('written', ctypes.c_longlong), ('changed', ctypes.c_longlong),
                        ('attributes', wintypes.DWORD)]

        handle = msvcrt.get_osfhandle(fd)
        info = FileInformation()
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info.attributes & (0x400 | 0x10) or info.links != 1:
            raise ValidationError('Unsafe replacement metadata handle')
        attributes = info.attributes & ~FILE_ATTRIBUTE_READONLY
        if not mode & stat.S_IWRITE:
            attributes = (attributes & ~0x80) | FILE_ATTRIBUTE_READONLY
        _win_set_file_information(handle, 0, BasicInformation(0, 0, 0, 0, attributes or 0x80))
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if bool(info.attributes & FILE_ATTRIBUTE_READONLY) != (not bool(mode & stat.S_IWRITE)):
            raise ValidationError('Replacement mode differs; original file retained')

    def win_unlink(path, *, expected):
        """Validate and atomically mark one leaf for deletion through one handle."""
        delete = 0x00010000
        read_attributes = 0x80
        # Deny write/delete sharing: data writes and namespace replacement must
        # not change the authenticated object while this handle is held.
        handle = kernel.CreateFileW(str(path), delete | read_attributes,
                                    0x1, None, 3, 0x00200000, None)
        if handle == INVALID_HANDLE:
            error = ctypes.get_last_error()
            if error in {2, 3}:
                return False
            raise ctypes.WinError(error)
        try:
            info = FileInformation()
            if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            if info.attributes & 0x400 or info.attributes & 0x10 or info.links != 1:
                raise ValidationError(f"Refusing link, reparse point, or wrong file type: {path}")
            if _windows_leaf_identity(handle) != expected:
                raise ValidationError('File identity changed before deletion; replacement retained')
            if info.attributes & FILE_ATTRIBUTE_READONLY:
                # FileDispositionInfoEx applies the read-only override and delete
                # disposition in one kernel operation. If the host does not support
                # it the call fails without first persisting a writable mode.
                flags = (FILE_DISPOSITION_FLAG_DELETE |
                         FILE_DISPOSITION_FLAG_POSIX_SEMANTICS |
                         FILE_DISPOSITION_FLAG_IGNORE_READONLY_ATTRIBUTE)
                _win_set_file_information(
                    handle, FILE_DISPOSITION_INFO_EX, FileDispositionInformationEx(flags))
            else:
                _win_set_file_information(
                    handle, FILE_DISPOSITION_INFO, FileDispositionInformation(True))
            return True
        finally:
            kernel.CloseHandle(handle)

else:
    class _WindowsJob:
        def __init__(self):  # pragma: no cover - platform guard
            raise RuntimeError("Windows Job objects are unavailable")


@dataclass(frozen=True)
class FileSnapshot:
    """Bytes and digest captured from one descriptor-pinned regular file."""

    data: bytes
    size: int
    sha256: str
    identity: tuple


class SnapshotSizeError(ValidationError):
    """The file was already oversized when its descriptor was inspected."""


class SnapshotChangedError(ValidationError):
    """The file changed or grew beyond the cap during a bounded read."""


WINDOWS_METADATA_MAX_BYTES = 256 * 1024


def validate_windows_metadata(value):
    """Closed, bounded recovery data; ADS names cannot escape their pinned leaf."""
    import re
    if (not isinstance(value, dict) or set(value) != {'security', 'attributes', 'created', 'streams'}
            or type(value['attributes']) is not int or value['attributes'] & ~0x20A7
            or not isinstance(value['created'], str) or not re.fullmatch('[0-9a-f]{16}', value['created'])
            or not isinstance(value['streams'], dict)):
        raise ValidationError('Unsupported Windows file metadata; no files changed')
    total = 0
    try:
        security = base64.b64decode(value['security'], validate=True)
        total += len(security)
        if not security:
            raise ValueError('empty descriptor')
        if os.name == 'nt' and not advapi.IsValidSecurityDescriptor(ctypes.create_string_buffer(security)):
            raise ValueError('invalid descriptor')
        if (not all(isinstance(name, str) for name in value['streams']) or
                len({name.casefold() for name in value['streams']}) != len(value['streams'])):
            raise ValueError('aliased stream name')
        for name, encoded in value['streams'].items():
            if not isinstance(name, str) or not re.fullmatch(r':[^:<>"/\\|?*\x00-\x1f]{1,255}:\$DATA', name):
                raise ValueError('unsafe stream name')
            total += len(base64.b64decode(encoded, validate=True))
    except (TypeError, ValueError) as exc:
        raise ValidationError('Invalid Windows recovery metadata') from exc
    if total > WINDOWS_METADATA_MAX_BYTES:
        raise ValidationError('Windows file metadata exceeds preservation cap; no files changed')
    return value


def _windows_stream(path, mode):
    """Open an ADS while sharing the DELETE right of a pinned creating probe."""
    handle = kernel.CreateFileW(str(path), 0x80000000 if mode == 'rb' else 0x40000000,
        7, None, 3 if mode == 'rb' else 1, 0x00200000, None)
    if handle == INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, (os.O_RDONLY if mode == 'rb' else os.O_WRONLY) | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    return os.fdopen(fd, mode)


def _windows_metadata(path, *, shared_write=False):
    """Capture owner/group/DACL, creation time, supported attributes and all ADS.

    Compression, encryption, sparse/offline and other unsupported attributes
    refuse before a transaction, rather than silently normalizing the file.
    """
    handle = win_open(path, shared_write=shared_write)
    try:
        info = FileInformation()
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        needed = wintypes.DWORD()
        advapi.GetFileSecurityW(str(path), 7, None, 0, ctypes.byref(needed))
        if not 0 < needed.value <= WINDOWS_METADATA_MAX_BYTES:
            raise ValidationError('Windows security metadata cannot be preserved safely')
        descriptor = ctypes.create_string_buffer(needed.value)
        if not advapi.GetFileSecurityW(str(path), 7, descriptor, needed, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        value = {'security': base64.b64encode(descriptor.raw).decode('ascii'),
                 'attributes': info.attributes,
                 'created': f'{((info.created.dwHighDateTime << 32) | info.created.dwLowDateTime):016x}',
                 'streams': {}}
        data = StreamInformation()
        finder = kernel.FindFirstStreamW(str(path), 0, ctypes.byref(data), 0)
        if finder == INVALID_HANDLE:
            if ctypes.get_last_error() != 38:
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            try:
                total = len(descriptor.raw)
                while True:
                    if data.name != '::$DATA':
                        if not 0 <= data.size <= WINDOWS_METADATA_MAX_BYTES - total:
                            raise ValidationError('Windows file metadata exceeds preservation cap; no files changed')
                        with _windows_stream(str(path) + data.name, 'rb') as stream:
                            raw = stream.read(data.size + 1)
                        if len(raw) != data.size:
                            raise ValidationError('Windows stream changed during preservation capture')
                        value['streams'][data.name] = base64.b64encode(raw).decode('ascii')
                        total += len(raw)
                    if not kernel.FindNextStreamW(finder, ctypes.byref(data)):
                        if ctypes.get_last_error() != 38:
                            raise ctypes.WinError(ctypes.get_last_error())
                        break
            finally:
                kernel.FindClose(finder)
        value['streams'] = dict(sorted(value['streams'].items()))
        return validate_windows_metadata(value)
    finally:
        kernel.CloseHandle(handle)


def _apply_windows_metadata(path, value):
    validate_windows_metadata(value)
    descriptor = ctypes.create_string_buffer(base64.b64decode(value['security'], validate=True))
    control, revision = wintypes.WORD(), wintypes.DWORD()
    if (not advapi.IsValidSecurityDescriptor(descriptor) or
            not advapi.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision))):
        raise ValidationError('Invalid Windows security descriptor')
    # Apply streams/time before the original ACL or read-only flag can restrict
    # access. The temporary leaf is not published until every operation succeeds.
    for name, encoded in value['streams'].items():
        with _windows_stream(str(path) + name, 'wb') as stream:
            stream.write(base64.b64decode(encoded, validate=True))
            stream.flush()
            os.fsync(stream.fileno())
    handle = kernel.CreateFileW(str(path), 0x100, 7, None, 3, 0x00200000, None)
    if handle == INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        ticks = int(value['created'], 16)
        created = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
        if not kernel.SetFileTime(handle, ctypes.byref(created), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(handle)
    protection = 0x80000000 if control.value & 0x1000 else 0x20000000
    # The full descriptor setter retains the captured inherited ACEs instead
    # of deriving them from the scratch/temporary parent. AUTO_INHERIT_REQ must
    # accompany AUTO_INHERITED to retain that control bit on the installed SD.
    if not advapi.SetSecurityDescriptorControl(
            descriptor, 0x100, 0x100 if control.value & 0x400 else 0):
        raise ctypes.WinError(ctypes.get_last_error())
    if not advapi.SetFileSecurityW(str(path), 7 | protection, descriptor):
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.SetFileAttributesW(str(path), value['attributes']):
        raise ctypes.WinError(ctypes.get_last_error())


class _WatchedFileLimit(ValidationError):
    pass


def win_create_directory(parent_handle, name):
    """FILE_CREATE returns the directory's creating handle, never a reopened name.

    This is the installer's existing atomic-create protocol, retaining the handle
    rather than closing it after identity capture. It removes only empty probes.
    """

    class UnicodeString(ctypes.Structure):
        _fields_ = [('Length', wintypes.USHORT), ('MaximumLength', wintypes.USHORT),
                    ('Buffer', wintypes.LPWSTR)]

    class ObjectAttributes(ctypes.Structure):
        _fields_ = [('Length', wintypes.ULONG), ('RootDirectory', wintypes.HANDLE),
                    ('ObjectName', ctypes.POINTER(UnicodeString)), ('Attributes', wintypes.ULONG),
                    ('SecurityDescriptor', ctypes.c_void_p), ('SecurityQualityOfService', ctypes.c_void_p)]

    class IoStatusBlock(ctypes.Structure):
        _fields_ = [('StatusOrPointer', ctypes.c_void_p), ('Information', ctypes.c_size_t)]

    create = ctypes.WinDLL('ntdll').NtCreateFile
    create.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.ULONG,
        ctypes.POINTER(ObjectAttributes), ctypes.POINTER(IoStatusBlock), ctypes.c_void_p,
        wintypes.ULONG, wintypes.ULONG, wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG]
    create.restype = wintypes.LONG
    buffer = ctypes.create_unicode_buffer(name)
    length = len(name.encode('utf-16-le'))
    unicode_name = UnicodeString(length, length + 2, ctypes.cast(buffer, wintypes.LPWSTR))
    attributes = ObjectAttributes(ctypes.sizeof(ObjectAttributes), parent_handle,
                                 ctypes.pointer(unicode_name), 0x40, None, None)
    owned, result = wintypes.HANDLE(), IoStatusBlock()
    status = create(ctypes.byref(owned), 0x100000 | 0x10000 | 0x80, ctypes.byref(attributes),
        ctypes.byref(result), None, 0x10, 3, 2, 0x1 | 0x20 | 0x00200000, None, 0)
    if status < 0:
        raise ValueError('Atomic permission probe creation failed; existing objects retained')
    if result.Information != 2:  # FILE_CREATED; never claim FILE_OPENED.
        kernel.CloseHandle(owned)
        raise ValueError('Permission probe creation unproved; object retained')
    return owned.value


def win_dispose_created(handle):
    """Dispose only an object continuously pinned by its creating handle."""
    _win_set_file_information(handle, FILE_DISPOSITION_INFO_EX,
        FileDispositionInformationEx(FILE_DISPOSITION_FLAG_DELETE |
            FILE_DISPOSITION_FLAG_POSIX_SEMANTICS |
            FILE_DISPOSITION_FLAG_IGNORE_READONLY_ATTRIBUTE))


def _windows_leaf_identity(handle):
    """Full 128-bit file ID, volume, size and write/creation times on one handle."""
    class FileIdInfo(ctypes.Structure):
        _fields_ = [('volume', ctypes.c_ulonglong), ('file_id', ctypes.c_ubyte * 16)]
    get_id = kernel.GetFileInformationByHandleEx
    get_id.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    get_id.restype = wintypes.BOOL
    identity, info = FileIdInfo(), FileInformation()
    if (not get_id(handle, 18, ctypes.byref(identity), ctypes.sizeof(identity))
            or not kernel.GetFileInformationByHandle(handle, ctypes.byref(info))):
        raise ctypes.WinError(ctypes.get_last_error())
    return (identity.volume, bytes(identity.file_id), info.size_high, info.size_low,
            info.created.dwHighDateTime, info.created.dwLowDateTime,
            info.written.dwHighDateTime, info.written.dwLowDateTime)


def windows_directory_identity(handle):
    """Read ownership only from FILE_ID_INFO on a pinned no-follow handle.

    Creating, reconstructing and deleting directories must use this same source;
    Python's stat volume/index representation differs between supported versions.
    BY_HANDLE_FILE_INFORMATION is used only to reject non-directories/reparses.
    """
    import ctypes
    from ctypes import wintypes
    info = FileInformation()
    if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not info.attributes & 0x10 or info.attributes & 0x400:
        raise ValidationError("Unsafe created directory handle; journal retained")

    class FileIdInfo(ctypes.Structure):
        _fields_ = [("volume", ctypes.c_ulonglong), ("file_id", ctypes.c_ubyte * 16)]

    get_id = kernel.GetFileInformationByHandleEx
    get_id.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    get_id.restype = wintypes.BOOL
    identity = FileIdInfo()
    if not get_id(handle, 18, ctypes.byref(identity), ctypes.sizeof(identity)):
        raise ctypes.WinError(ctypes.get_last_error())
    return [format(identity.volume, "032x"),
            format(int.from_bytes(bytes(identity.file_id), "little"), "032x")]


def _file_identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink)


def object_key(identity):
    """Serializable device/inode or volume/full 128-bit ID, independent of writes."""
    return [str(identity[0]), identity[1].hex() if isinstance(identity[1], bytes) else str(identity[1])]


class _PinnedWatchedOutput:
    """Pin a watched leaf and refuse replacement, links, or special files."""

    def __init__(self, path, maximum):
        self.path = Path(os.path.abspath(path))
        self.maximum = maximum
        self._tree = Tree(self.path.parent)
        self._fd = None
        self._identity = None
        self.snapshot = None
        try:
            self._pin_if_present()
        except BaseException:
            self.close()
            raise

    def _pin_if_present(self):
        if self._fd is not None:
            return
        parent, handle, name = self._tree.parent(self.path.name)
        try:
            if os.name == "nt":
                raw = win_open(parent / name, shared_write=True)
                self._fd = msvcrt.open_osfhandle(raw, os.O_RDONLY | os.O_BINARY)
            else:
                self._fd = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW,
                    dir_fd=handle,
                )
        except FileNotFoundError:
            return
        except ValidationError as exc:
            raise ValidationError(
                "SUBPROCESS_WATCH: watched output is linked or non-regular") from exc
        info = os.fstat(self._fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & 0x400):
            self.close()
            raise ValidationError("SUBPROCESS_WATCH: watched output is linked or non-regular")
        self._identity = _file_identity(info)

    def check(self):
        self._pin_if_present()
        if self._fd is None:
            return
        info = os.fstat(self._fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValidationError("SUBPROCESS_WATCH: watched output is unsafe or oversized")
        if info.st_size > self.maximum:
            raise _WatchedFileLimit("watched output exceeded its cap")
        parent, handle, name = self._tree.parent(self.path.name)
        current = (os.stat(parent / name, follow_symlinks=False) if os.name == "nt"
                   else os.stat(name, dir_fd=handle, follow_symlinks=False))
        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
            raise ValidationError("SUBPROCESS_WATCH: watched output was replaced")

    def finalize(self):
        self.check()
        if self._fd is None:
            self.snapshot = None
            return
        before = os.fstat(self._fd)
        os.lseek(self._fd, 0, os.SEEK_SET)
        data = bytearray()
        while len(data) <= self.maximum:
            chunk = os.read(self._fd, min(65536, self.maximum + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        after = os.fstat(self._fd)
        if (len(data) > self.maximum or _file_identity(before) != _file_identity(after)
                or after.st_size != len(data)):
            if len(data) > self.maximum or after.st_size > self.maximum:
                raise _WatchedFileLimit("watched output exceeded its cap")
            raise ValidationError("SUBPROCESS_WATCH: watched output changed or exceeded its cap")
        raw = bytes(data)
        self.snapshot = FileSnapshot(
            raw, len(raw), hashlib.sha256(raw).hexdigest(), _file_identity(after))

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        if self._tree is not None:
            self._tree.close()
            self._tree = None


def relative_parts(value):
    if not isinstance(value, str) or not value or "\\" in value or ":" in value or "\0" in value:
        raise ValidationError("Unsafe relative file path")
    parts = value.split("/")
    if PurePosixPath(value).is_absolute() or any(p in {"", ".", ".."} for p in parts):
        raise ValidationError("Unsafe relative path component")
    # Avoid Windows aliasing even when building a package on POSIX.
    reserved = {"CON", "PRN", "AUX", "NUL"} | {f"{prefix}{n}" for prefix in ["COM", "LPT"] for n in range(1, 10)}
    if any(p.endswith((".", " ")) or p.split(".")[0].upper() in reserved or any(c in '<>"|?*' or ord(c) < 32 for c in p) for p in parts):
        raise ValidationError("Unsupported or ambiguous filename")
    return parts


class Tree:
    def __init__(self, root, create=False, *, mutation_authority=None,
                 authenticate_root=True):
        self.root = Path(os.path.abspath(root))
        self._dirs = {}
        self._authenticated = {}
        self._created_entries = set()
        self.mutation_authority = mutation_authority
        self._authenticate_root = authenticate_root
        try:
            self._pin_absolute(self.root, create)
        except BaseException:
            self.close()
            raise

    def _pin_absolute(self, path, create=False):
        if path in self._dirs:
            return self._dirs[path]
        parent_handle = None
        if path.parent != path:
            parent_handle = self._pin_absolute(path.parent, create)
        if os.name == "nt":
            if create and not path.exists():
                path.mkdir()
            handle = win_open(path, directory=True)
        else:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            if parent_handle is None:
                handle = os.open(str(path), flags)
            else:
                if create:
                    try:
                        os.mkdir(path.name, dir_fd=parent_handle)
                    except FileExistsError:
                        pass
                handle = os.open(path.name, flags, dir_fd=parent_handle)
        self._dirs[path] = handle
        return handle

    def parent(self, relative, create=False):
        parts = relative_parts(relative)
        parent_path = self.root.joinpath(*parts[:-1])
        handle = self._pin_absolute(parent_path, create)
        return parent_path, handle, parts[-1]

    def entry_identity(self, relative, *, directory=False):
        """No-follow namespace identity; observation alone grants no write authority."""
        try:
            parent, handle, name = self.parent(relative)
            info = (os.lstat(parent / name) if os.name == 'nt' else
                    os.stat(name, dir_fd=handle, follow_symlinks=False))
            if (getattr(info, 'st_file_attributes', 0) & 0x400 or
                    (not stat.S_ISDIR(info.st_mode) if directory else
                     not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
                raise ValidationError('Unsafe namespace entry; retained: ' + relative)
            if os.name == 'nt':
                leaf = win_open(parent / name, directory=directory)
                try:
                    identity = _windows_leaf_identity(leaf)
                    return identity[:2] if directory else identity
                finally:
                    kernel.CloseHandle(leaf)
            return (info.st_dev, info.st_ino) if directory else _file_identity(info)
        except FileNotFoundError:
            return None

    def check_entry(self, relative, expected, *, directory=False):
        """Final identity/absence check under pinned parents (doc 38 limitation)."""
        self.check_parents()
        observed = self.entry_identity(relative, directory=directory)
        if observed != expected:
            reason = 'unexpected occupancy' if expected is None else 'identity changed'
            error = ValidationError('Namespace ' + reason + '; no mutation; retained: ' + relative
                + '; expected=' + repr(expected) + '; observed=' + repr(observed))
            error.evidence = {'path': relative, 'expected': repr(expected), 'observed': repr(observed)}
            raise error

    def check_parents(self):
        transaction_check = getattr(self, 'transaction_check', None)
        if transaction_check is not None:
            transaction_check()
        if os.name == 'nt':
            return  # The held directory handles deny delete sharing.
        for path, descriptor in self._dirs.items():
            expected = os.fstat(descriptor)
            parent = self._dirs.get(path.parent)
            current = (os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                       if parent is not None and path.parent != path else os.lstat(path))
            if (not stat.S_ISDIR(current.st_mode) or
                    (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino)):
                raise ValidationError('Pinned parent identity changed; no mutation; evidence retained: ' + path.name)

    def rename_checked(self, source, destination, expected, *, directory=False,
                       destination_identity=None):
        """Publish only the recorded source to the recorded/absent destination.

        The caller holds the applicable exclusive lock and establishes quiescence.
        This intentionally makes no atomic leaf-binding claim.
        """
        if expected is None:
            raise ValidationError('Source identity is missing; no mutation; retained: ' + source)
        source_parent, source_fd, source_name = self.parent(source)
        target_parent, target_fd, target_name = self.parent(destination, create=True)
        self.check_entry(source, expected, directory=directory)
        self.check_entry(destination, destination_identity, directory=directory)
        if os.name == 'nt':
            os.replace(source_parent / source_name, target_parent / target_name)
        else:
            os.replace(source_name, target_name, src_dir_fd=source_fd, dst_dir_fd=target_fd)
            os.fsync(source_fd)
            if target_fd != source_fd:
                os.fsync(target_fd)

    def published_identity(self, relative, created):
        # NTFS name tunneling can restore the destination's creation time at
        # rename. Carry the creating volume/full ID across that OS metadata
        # change; never adopt a different occupant.
        observed = self.entry_identity(relative)
        if observed is None or object_key(observed) != object_key(created):
            raise ValidationError('Published file identity changed; replacement retained: ' + relative)
        return observed

    def inspect(self, relative):
        try:
            parent, handle, name = self.parent(relative)
            info = os.lstat(parent / name) if os.name == "nt" else os.stat(name, dir_fd=handle, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValidationError(f"Refusing non-regular or linked file: {relative}")
        if os.name == 'nt':
            leaf = win_open(parent / name)
            try:
                self._authenticated.setdefault(relative, _windows_leaf_identity(leaf))
            finally:
                kernel.CloseHandle(leaf)
        else:
            self._authenticated.setdefault(relative, _file_identity(info))
        return info

    def read(self, relative, maximum=64 * 1024 * 1024, *, allow_hardlinks=False):
        return self._snapshot(relative, maximum, allow_hardlinks=allow_hardlinks).data

    def _snapshot(self, relative, maximum=64 * 1024 * 1024, *, allow_hardlinks=False):
        _validate_maximum(maximum, "FILE_SIZE")
        parent, handle, name = self.parent(relative)
        if os.name == "nt":
            raw = win_open(parent / name, allow_hardlinks=allow_hardlinks)
            try:
                fd = msvcrt.open_osfhandle(raw, os.O_RDONLY | os.O_BINARY)
            except BaseException:
                kernel.CloseHandle(raw)
                raise
        else:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=handle)
        try:
            stream = os.fdopen(fd, "rb", buffering=0)
        except BaseException:
            os.close(fd)
            raise
        with stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode)
                    or (not allow_hardlinks and before.st_nlink != 1)):
                raise ValidationError("Unsafe file type/link count/size")
            if before.st_size > maximum:
                raise SnapshotSizeError("Unsafe file type/link count/size")
            # Small caps make one cap+1 read cheap; avoid the 64 MiB default
            # allocation for small files by chunking only larger maxima.
            if maximum <= _SNAPSHOT_SINGLE_READ_MAXIMUM:
                data = stream.read(maximum + 1)
            else:
                # Size is a hint, not an EOF guarantee (including size zero).
                read_size = min(before.st_size + 1, 65536)
                data = bytearray()
                while len(data) <= maximum:
                    chunk = stream.read(min(read_size, maximum + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(chunk) == read_size:
                        read_size = 65536
                data = bytes(data)
            if len(data) > maximum:
                raise SnapshotChangedError("File exceeds size limit")
            after = os.fstat(stream.fileno())
            identity = lambda value: (value.st_dev, value.st_ino, value.st_size,
                                      value.st_mtime_ns, value.st_nlink)
            if identity(before) != identity(after) or after.st_size != len(data):
                raise SnapshotChangedError("File changed during bounded read")
            authenticated = (_windows_leaf_identity(msvcrt.get_osfhandle(stream.fileno()))
                if os.name == 'nt' else _file_identity(after))
            previous = self._authenticated.get(relative)
            if previous is not None and object_key(previous) != object_key(authenticated):
                raise SnapshotChangedError('File identity changed during read; replacement retained: ' + relative)
            self._authenticated[relative] = authenticated
            return FileSnapshot(
                data, len(data), hashlib.sha256(data).hexdigest(), identity(after))

    def windows_metadata(self, relative, *, preflight=False):
        if os.name != 'nt' or self.inspect(relative) is None:
            return None
        parent, _, name = self.parent(relative)
        value = _windows_metadata(parent / name)
        if preflight:
            # A plan needs no restoration probe. Actual apply proves restoration
            # here. One flat leaf needs no directory cleanup or retained index.
            # DELETE_ON_CLOSE is set by CREATE_NEW, before any owner metadata is
            # copied; even failed verification closes the same creating handle.
            with Tree(Path(tempfile.gettempdir()), authenticate_root=False) as temporary:
                name = 'awf-metadata-probe-' + uuid.uuid4().hex
                probe = temporary.root / name
                fd = _win_metadata_temp(probe, disposable=True)
                try:
                    _apply_windows_metadata(probe, value)
                    if _windows_metadata(probe, shared_write=True) != value:
                        raise ValidationError('Windows metadata restoration differs; no files changed')
                finally:
                    try:
                        win_dispose_created(msvcrt.get_osfhandle(fd))
                    finally:
                        os.close(fd)
        return value

    def write(self, relative, data, *, windows_metadata=None, authority=None):
        if not isinstance(data, bytes):
            raise TypeError("write requires bytes")
        if (authority or self.mutation_authority) not in {'managed', 'transaction'}:
            raise ValidationError('Explicit managed-path or transaction authority required; owner path refused: ' + relative)
        info = self.inspect(relative)
        expected = self._authenticated.get(relative) if info is not None else None
        self.check_entry(relative, expected)
        mode = getattr(self, 'write_modes', {}).get(relative)
        ownership = getattr(self, 'write_ownership', {}).get(relative)
        if os.name != 'nt' and info is not None:
            if mode is None:
                mode = stat.S_IMODE(info.st_mode)
            if ownership is None:
                ownership = (info.st_uid, info.st_gid)
        # Replacing identical bytes would create a mode-only intermediate state:
        # the existing mode becomes the private temporary-file mode even though
        # the content did not change. Keep an already-durable identical leaf so
        # an interrupted journaled operation has no ambiguous mode transition.
        if (info is not None and self.read(relative) == data
                and (mode is None or stat.S_IMODE(info.st_mode) == mode)
                and (ownership is None or (info.st_uid, info.st_gid) == tuple(ownership))
                and (windows_metadata is None or self.windows_metadata(relative) == windows_metadata)):
            return
        parent, handle, name = self.parent(relative, create=True)
        if os.name == 'nt' and windows_metadata is None and info is not None:
            windows_metadata = self.windows_metadata(relative)
        # Transaction owners may precommit exact sibling names before a write.
        # Ordinary Tree users retain fresh, exclusively created random names.
        temp = getattr(self, 'write_temporary_names', {}).get(relative, f".awf-{uuid.uuid4().hex}.tmp")
        if not isinstance(temp, str) or re.fullmatch(r'\.awf-[0-9a-f]{32}\.tmp', temp) is None:
            raise ValidationError('Invalid atomic-write temporary name')
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        if os.name == 'nt':
            fd = (_win_metadata_temp(parent / temp) if windows_metadata is not None
                  else os.open(parent / temp, flags, 0o600))
        else:
            fd = os.open(temp, flags, 0o600, dir_fd=handle)
        temporary_relative = (Path(relative).parent / temp).as_posix()
        created = (_windows_leaf_identity(msvcrt.get_osfhandle(fd))
                   if os.name == 'nt' else _file_identity(os.fstat(fd)))
        self._authenticated[temporary_relative] = created
        self._created_entries.add(temporary_relative)
        recorder = getattr(self, 'record_temporary_identity', None)
        if recorder is not None:
            try:
                recorder(temporary_relative, object_key(created))
            except BaseException as error:
                os.close(fd)
                error.add_note('Creating temporary retained: ' + temporary_relative)
                raise
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            if os.name != 'nt' and ownership is not None:
                uid, gid = ownership
                current = os.fstat(stream.fileno())
                if (current.st_uid, current.st_gid) != (uid, gid):
                    os.fchown(stream.fileno(), -1 if current.st_uid == uid else uid,
                              -1 if current.st_gid == gid else gid)
            if os.name != 'nt' and mode is not None:
                # Forward replacement and recovery publish bytes and mode
                # together. Failure here leaves the original leaf intact.
                os.fchmod(stream.fileno(), mode)
            if os.name != 'nt' and (ownership is not None or mode is not None):
                current = os.fstat(stream.fileno())
                if ownership is not None and (current.st_uid, current.st_gid) != tuple(ownership):
                    raise ValidationError('Replacement ownership differs; original file retained')
                if mode is not None and stat.S_IMODE(current.st_mode) != mode:
                    raise ValidationError('Replacement mode differs; original file retained')
            if os.name == 'nt' and mode is not None and windows_metadata is None:
                _windows_set_mode(stream.fileno(), mode)
            os.fsync(stream.fileno())
            if os.name == 'nt' and windows_metadata is not None:
                # The creating handle denies delete sharing continuously.
                # Do not close it before pathname ADS/descriptor operations
                # and their verification have completed.
                _apply_windows_metadata(parent / temp, windows_metadata)
                if _windows_metadata(parent / temp, shared_write=True) != windows_metadata:
                    raise ValidationError('Windows replacement metadata differs; original file retained')
            created = (_windows_leaf_identity(msvcrt.get_osfhandle(stream.fileno()))
                       if os.name == 'nt' else _file_identity(os.fstat(stream.fileno())))
            self._authenticated[temporary_relative] = created
        # os.replace replaces a leaf entry rather than following it; pinned
        # directory parents prevent path redirection on Windows.
        try:
            self.rename_checked(temporary_relative, relative, created,
                                destination_identity=expected)
        except BaseException as error:
            error.add_note('Unpublished temporary retained: ' + temporary_relative)
            raise
        retire = getattr(self, 'retire_temporary_identity', None)
        if retire is not None:
            retire(temporary_relative, object_key(created))
        # The temporary name is free after publication. Never reopen it for
        # cleanup: it may already name an unrelated owner object. Failed writes
        # retain the journal-declared temporary for recovery and diagnostics.
        self._authenticated[relative] = self.published_identity(relative, created)


    def write_exclusive(self, relative, data, *, mode=None):
        """Create one confined immutable leaf without a replacement temporary.

        A failed write retains that exact leaf for inspection; it never truncates
        a previous object or creates an unbound random sibling.
        """
        self.check_parents()
        parent, handle, name = self.parent(relative, create=True)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
        fd = (os.open(parent / name, flags, 0o600) if os.name == 'nt'
              else os.open(name, flags, 0o600, dir_fd=handle))
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            if mode is not None:
                if os.name == 'nt':
                    _windows_set_mode(stream.fileno(), mode)
                else:
                    os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            self._authenticated[relative] = (
                _windows_leaf_identity(msvcrt.get_osfhandle(stream.fileno())) if os.name == 'nt'
                else _file_identity(os.fstat(stream.fileno())))
            self._created_entries.add(relative)
        if os.name != 'nt':
            os.fsync(handle)

    def unlink(self, relative):
        def retire_temporary(identity):
            retire = getattr(self, 'retire_temporary_identity', None)
            if retire is not None and relative in getattr(self, '_installer_temporary_paths', ()):
                retire(relative, None if identity is None else object_key(identity))
        try:
            parent, handle, name = self.parent(relative)
        except FileNotFoundError:
            return
        expected = self._authenticated.get(relative)
        if expected is None:
            if self.entry_identity(relative) is None:
                retire_temporary(None)
                return
            raise ValidationError('Authenticated identity is missing; no mutation; retained: ' + relative)
        if os.name == "nt":
            # Upgrade archives are made read-only before the managed-after
            # journal update. Validate and delete through one handle which denies
            # replacement and atomically ignores the read-only attribute.
            win_unlink(parent / name, expected=expected)
        else:
            if self.entry_identity(relative) is None:
                retire_temporary(expected)
                return
            self.check_entry(relative, expected)
            os.unlink(name, dir_fd=handle)
            os.fsync(handle)
        self._authenticated.pop(relative, None)
        retire_temporary(expected)

    def file_list(self, *, exclude_root_git=False, reject_root_git=False, exclude_prefixes=(), subtree=None):
        if exclude_root_git and reject_root_git:
            raise ValueError("Root Git metadata cannot be both excluded and rejected")
        result = []
        excluded_roots = {prefix.rstrip('/') for prefix in exclude_prefixes}
        def walk(directory):
            handle = self._pin_absolute(directory)
            entries = list(os.scandir(directory if os.name == "nt" else handle))
            for entry in entries:
                relative = (directory / entry.name).relative_to(self.root).as_posix()
                try:
                    relative_parts(relative)
                except ValidationError as exc:
                    raise ValidationError(f"Unsupported source path: {relative}") from exc
                # Windows scandir caches FindFirstFile metadata, whose link count
                # can be zero. Request full metadata before enforcing one link.
                info = os.lstat(directory / entry.name) if os.name == "nt" else entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ValidationError(f"Linked source entry: {relative}")
                # A source checkout may have root Git metadata. Never traverse
                # it or include it in release bytes; keep rejecting links,
                # special entries, nested Git directories and unrelated extras.
                if reject_root_git and relative == '.git':
                    raise ValidationError('Root Git metadata is not permitted')
                if exclude_root_git and relative == '.git':
                    if not (stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
                        raise ValidationError('Unsupported root Git metadata')
                    continue
                if relative in excluded_roots and stat.S_ISDIR(info.st_mode):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    walk(directory / entry.name)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    result.append(relative)
                else:
                    raise ValidationError(f"Unsupported source file: {relative}")
        start = self.root.joinpath(*relative_parts(subtree)) if subtree is not None else self.root
        walk(start)
        return sorted(result)

    def close(self):
        for handle in reversed(list(self._dirs.values())):
            if os.name == "nt":
                kernel.CloseHandle(handle)
            else:
                os.close(handle)
        self._dirs.clear()

    def __enter__(self):
        if not self._authenticate_root:
            return self
        # A flat Tree scope authenticates its initial direct regular leaves once,
        # before the caller can mutate them. Nested transaction objects require
        # their own creating descriptor or a validated journal-backed read.
        with os.scandir(self.root if os.name == 'nt' else self._dirs[self.root]) as entries:
            for entry in entries:
                info = os.lstat(self.root / entry.name) if os.name == 'nt' else entry.stat(follow_symlinks=False)
                if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                        and not getattr(info, 'st_file_attributes', 0) & 0x400):
                    try:
                        self._authenticated.setdefault(entry.name, self.entry_identity(entry.name))
                    except OSError:
                        # An inaccessible or currently locked leaf gains no identity
                        # and can never be unlinked through this scope.
                        continue
        return self

    def __exit__(self, *args):
        self.close()


def _validate_maximum(maximum, code):
    if type(maximum) is not int or maximum < 0:
        raise ValidationError(f"{code}: maximum must be a non-negative integer")


def _json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"JSON_DUPLICATE: duplicate object key {key!r}")
        result[key] = value
    return result


def _json_constant(value):
    raise ValidationError(f"JSON_CONSTANT: non-finite constant {value!r} is forbidden")


def _json_float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValidationError("JSON_CONSTANT: non-finite floating point value is forbidden")
    return parsed


def _validate_json_value(value, code="JSON_VALUE", active=None):
    value_type = type(value)
    if value_type is str:
        if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
            raise ValidationError(f"{code}: unpaired Unicode surrogate is forbidden")
        return
    if value is None or value_type in {bool, int}:
        return
    if value_type is float:
        if not math.isfinite(value):
            raise ValidationError(f"{code}: non-finite floating point value is forbidden")
        return
    if value_type not in {list, dict}:
        raise ValidationError(f"{code}: unsupported JSON value type")
    if active is None:
        active = set()
    identity = id(value)
    if identity in active:
        raise ValidationError(f"{code}: circular JSON value is forbidden")
    active.add(identity)
    try:
        if value_type is list:
            for item in value:
                _validate_json_value(item, code, active)
        else:
            for key, item in value.items():
                if type(key) is not str:
                    raise ValidationError(f"{code}: JSON object keys must be text")
                _validate_json_value(key, code, active)
                _validate_json_value(item, code, active)
    finally:
        active.remove(identity)


def loads_bounded_json(raw, *, maximum=1024 * 1024,
                       expected_type=(dict, list)):
    """Decode bounded UTF-8 JSON with duplicate and non-finite values refused."""
    _validate_maximum(maximum, "JSON_SIZE")
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if not isinstance(raw, bytes):
        raise ValidationError("JSON_VALUE: JSON input must be bytes or text")
    if len(raw) > maximum:
        raise ValidationError("JSON_SIZE: JSON input exceeds its byte cap")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError("JSON_ENCODING: JSON input is not strict UTF-8") from exc
    if text.startswith("\ufeff"):
        raise ValidationError("JSON_ENCODING: a UTF-8 BOM is not permitted")
    try:
        value = json.loads(
            text,
            object_pairs_hook=_json_pairs,
            parse_constant=_json_constant,
            parse_float=_json_float,
        )
    except ValidationError:
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ValidationError("JSON_SYNTAX: JSON input is invalid") from exc
    _validate_json_value(value, "JSON_VALUE")
    if expected_type is not None:
        if (not isinstance(expected_type, type)
                and not (isinstance(expected_type, tuple)
                         and expected_type
                         and all(isinstance(item, type) for item in expected_type))):
            raise ValidationError("JSON_TYPE: expected type declaration is invalid")
        accepted_types = ((expected_type,) if isinstance(expected_type, type)
                          else expected_type)
        if type(value) not in accepted_types:
            raise ValidationError("JSON_TYPE: JSON root type is not permitted")
    return value


def read_bounded_json(source, relative=None, *, maximum=1024 * 1024,
                      expected_type=(dict, list)):
    """Read strict JSON through a pinned ``Tree`` or a newly pinned path."""
    _validate_maximum(maximum, "JSON_SIZE")
    if isinstance(source, Tree):
        if not isinstance(relative, str):
            raise ValidationError("JSON_PATH: a confined relative path is required")
        raw = source.read(relative, maximum)
    else:
        if relative is not None:
            raise ValidationError("JSON_PATH: relative path is invalid for a path source")
        path = Path(os.path.abspath(source))
        with Tree(path.parent) as tree:
            raw = tree.read(path.name, maximum)
    return loads_bounded_json(raw, maximum=maximum, expected_type=expected_type)


def snapshot_file(source, relative=None, *, maximum=64 * 1024 * 1024):
    """Return bytes and SHA-256 from one stable, descriptor-pinned file read."""
    _validate_maximum(maximum, "FILE_SIZE")
    if isinstance(source, Tree):
        if not isinstance(relative, str):
            raise ValidationError("FILE_PATH: a confined relative path is required")
        return source._snapshot(relative, maximum)
    else:
        if relative is not None:
            raise ValidationError("FILE_PATH: relative path is invalid for a path source")
        path = Path(os.path.abspath(source))
        with Tree(path.parent) as tree:
            return tree._snapshot(path.name, maximum)


def require_record_bytes(raw):
    """Check a complete encoded record, including framing, without changing it."""
    if not isinstance(raw, bytes):
        raise ValidationError("RECORD_TYPE: encoded record must be bytes")
    if len(raw) > 1_048_576:
        raise ValidationError("RECORD_SIZE: encoded record exceeds 1,048,576 bytes")
    return raw


def write_json(tree, relative, value, *, maximum=1024 * 1024):
    """Atomically replace one confined leaf with canonical strict JSON."""
    if not isinstance(tree, Tree):
        raise ValidationError("JSON_PATH: writes require a pinned Tree")
    _validate_maximum(maximum, "JSON_SIZE")
    try:
        _validate_json_value(value, "JSON_VALUE")
        encoder = json.JSONEncoder(
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        chunks = []
        size = 0
        for chunk in encoder.iterencode(value):
            encoded = chunk.encode("utf-8")
            size += len(encoded)
            if size + 1 > maximum:
                raise ValidationError("JSON_SIZE: encoded JSON exceeds its byte cap")
            chunks.append(encoded)
        raw = b"".join(chunks) + b"\n"
    except ValidationError:
        raise
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ValidationError("JSON_VALUE: value is not strict JSON") from exc
    tree.write(relative, raw, authority='transaction')


def write_log(tree, relative, value, *, maximum=8 * 1024 * 1024,
              credentials=(), paths=()):
    """Redact and atomically replace one bounded diagnostic log leaf."""
    if not isinstance(tree, Tree):
        raise ValidationError("LOG_PATH: writes require a pinned Tree")
    _validate_maximum(maximum, "LOG_SIZE")
    if isinstance(value, bytes):
        if len(value) > maximum:
            raise ValidationError("LOG_SIZE: raw log exceeds its byte cap")
    else:
        try:
            if len(str(value).encode("utf-8", errors="replace")) > maximum:
                raise ValidationError("LOG_SIZE: raw log exceeds its byte cap")
        except (TypeError, ValueError) as exc:
            raise ValidationError("LOG_ENCODING: log input is invalid") from exc
    rendered = render_diagnostic(value, credentials=credentials, paths=paths)
    try:
        raw = (rendered + ("" if rendered.endswith("\n") else "\n")).encode("utf-8")
    except UnicodeError as exc:
        raise ValidationError("LOG_ENCODING: log is not encodable as UTF-8") from exc
    if len(raw) > maximum:
        raise ValidationError("LOG_SIZE: rendered log exceeds its byte cap")
    tree.write(relative, raw, authority='transaction')


def _inspect_codex_jsonl(raw, credentials):
    """Inspect raw and decoded evidence; never reserialize the retained bytes."""
    # Zero records are inspectable. Identity consumers still require exactly
    # one thread.started event before they can establish a run binding.
    if not raw:
        return
    try:
        text = raw.decode("utf-8", "strict")
        lines = text.splitlines()
        if not lines or any(not line.strip() for line in lines):
            raise ValueError
        # Validate syntax first so malformed/duplicate input has a fixed code.
        for line in lines:
            value = json.loads(line, object_pairs_hook=_json_pairs,
                               parse_constant=_json_constant, parse_float=_json_float)
            if not isinstance(value, dict):
                raise ValueError
            pending = [(value, 0)]
            while pending:
                item, depth = pending.pop()
                if depth > 128:
                    raise ValueError
                if isinstance(item, str):
                    if any(0xD800 <= ord(character) <= 0xDFFF for character in item):
                        raise ValueError
                elif isinstance(item, dict):
                    for key, child in item.items():
                        pending.append((key, depth + 1))
                        pending.append((child, depth + 1))
                elif isinstance(item, list):
                    pending.extend((child, depth + 1) for child in item)
        # Reparse validated lines so decoded records are held one at a time.
        for line in lines:
            value = json.loads(line, object_pairs_hook=_json_pairs,
                               parse_constant=_json_constant, parse_float=_json_float)
            pending = [value]
            while pending:
                item = pending.pop()
                if isinstance(item, str):
                    if child_process.contains_machine_log_credentials(
                            item, credentials=credentials):
                        raise ValidationError("CODEX_LOG_CREDENTIAL")
                elif isinstance(item, dict):
                    for key, child in item.items():
                        if child_process.contains_machine_log_credentials(
                                key + ": <value>", credentials=credentials):
                            raise ValidationError("CODEX_LOG_CREDENTIAL")
                        pending.append(key)
                        pending.append(child)
                elif isinstance(item, list):
                    pending.extend(item)
        if child_process.contains_machine_log_credentials(text, credentials=credentials):
            raise ValidationError("CODEX_LOG_CREDENTIAL")
    except ValidationError as exc:
        if str(exc) == "CODEX_LOG_CREDENTIAL":
            raise ValidationError("CODEX_LOG_CREDENTIAL") from None
        raise ValidationError("CODEX_LOG_INVALID") from None
    except (UnicodeError, ValueError, RecursionError):
        raise ValidationError("CODEX_LOG_INVALID") from None


def retain_codex_log(tree, relative, stdout, stderr, *, maximum,
                     credentials=(), paths=()):
    """Preflight both channels before confined per-leaf atomic replacement.

    Accepted JSONL is byte-identical machine evidence. The diagnostic companion
    uses write_log's redaction, escaping and framing semantics, with the host's
    broader credential grammar. Both raw and final combined caps are inclusive;
    expansion is refused without truncation. I/O failure can leave one safe
    leaf, but must propagate to prevent success/identity recording.
    """
    if not isinstance(tree, Tree):
        raise ValidationError("CODEX_LOG_DESTINATION")
    _validate_maximum(maximum, "CODEX_LOG_LIMIT")
    if not isinstance(stdout, bytes) or not isinstance(stderr, bytes):
        raise ValidationError("CODEX_LOG_INVALID")
    if len(stdout) + len(stderr) > maximum:
        raise ValidationError("CODEX_LOG_LIMIT")
    credentials = tuple(credentials)
    _inspect_codex_jsonl(stdout, credentials)
    companion = b""
    if stderr:
        rendered = render_diagnostic(
            child_process.redact_retention_credentials(stderr, credentials=credentials),
            paths=paths,
        )
        try:
            companion = (rendered + "\n").encode("utf-8", "strict")
        except UnicodeError:
            raise ValidationError("CODEX_LOG_INVALID") from None
    if len(stdout) + len(companion) > maximum:
        raise ValidationError("CODEX_LOG_LIMIT")
    try:
        tree.inspect(relative)
        if companion:
            tree.inspect(relative + ".stderr")
    except (OSError, ValidationError):
        raise ValidationError("CODEX_LOG_DESTINATION") from None
    try:
        tree.write(relative, stdout, authority='transaction')
        if companion:
            tree.write(relative + ".stderr", companion, authority='transaction')
    except (OSError, ValidationError):
        raise ValidationError("CODEX_LOG_WRITE") from None


# Descriptive compatibility aliases for callers adopting the primitives in
# later slices. They share the implementations above rather than widening the
# accepted input grammar.
bounded_json_loads = loads_bounded_json
read_strict_json = read_bounded_json
atomic_write_json = write_json
atomic_write_log = write_log
