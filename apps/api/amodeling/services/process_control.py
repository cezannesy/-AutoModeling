from __future__ import annotations

import asyncio
import contextvars
import ctypes
import os
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from .resources import resource_limits


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    cancelled: bool = False


@dataclass(frozen=True)
class ProcessOwner:
    """Durable workflow identity attached to a bounded child process."""

    workflow_id: str | None = None
    workflow_run_id: str | None = None
    step_run_id: str | None = None
    step_name: str | None = None


@dataclass
class _ProcessExecution:
    execution_id: str
    owner: ProcessOwner
    cancel_event: threading.Event
    done_event: threading.Event
    lock: threading.Lock
    process: subprocess.Popen[bytes] | None = None
    job_handle: int | None = None
    cancel_reason: str | None = None

    def attach(self, process: subprocess.Popen[bytes], job_handle: int | None) -> None:
        with self.lock:
            self.process = process
            self.job_handle = job_handle
            cancelled = self.cancel_event.is_set()
        if cancelled:
            self.terminate()

    def detach(self) -> int | None:
        with self.lock:
            self.process = None
            handle = self.job_handle
            self.job_handle = None
            return handle

    def request_cancel(self, reason: str) -> None:
        self.cancel_reason = reason
        self.cancel_event.set()
        self.terminate()

    def terminate(self) -> None:
        with self.lock:
            process = self.process
            job_handle = self.job_handle
            if process is None or process.poll() is not None:
                return
            _terminate_tree(process, job_handle)


_SEMAPHORES: dict[int, threading.BoundedSemaphore] = {}
_SEMAPHORE_LOCK = threading.Lock()
_PROCESS_EXECUTIONS: dict[str, _ProcessExecution] = {}
_PROCESS_EXECUTIONS_LOCK = threading.Lock()
_CURRENT_OWNER: contextvars.ContextVar[ProcessOwner | None] = contextvars.ContextVar(
    "amodeling_process_owner", default=None
)


def _semaphore(limit: int) -> threading.BoundedSemaphore:
    with _SEMAPHORE_LOCK:
        return _SEMAPHORES.setdefault(limit, threading.BoundedSemaphore(limit))


def bind_process_owner(owner: ProcessOwner) -> contextvars.Token[ProcessOwner | None]:
    """Bind workflow identity to all bounded processes spawned in this async context."""

    return _CURRENT_OWNER.set(owner)


def reset_process_owner(token: contextvars.Token[ProcessOwner | None]) -> None:
    _CURRENT_OWNER.reset(token)


def _register_execution(owner: ProcessOwner) -> _ProcessExecution:
    execution = _ProcessExecution(
        execution_id=f"proc_{uuid.uuid4().hex}",
        owner=owner,
        cancel_event=threading.Event(),
        done_event=threading.Event(),
        lock=threading.Lock(),
    )
    with _PROCESS_EXECUTIONS_LOCK:
        _PROCESS_EXECUTIONS[execution.execution_id] = execution
    return execution


def _unregister_execution(execution: _ProcessExecution) -> None:
    execution.done_event.set()
    with _PROCESS_EXECUTIONS_LOCK:
        _PROCESS_EXECUTIONS.pop(execution.execution_id, None)


def _matches_owner(
    execution: _ProcessExecution,
    *,
    workflow_id: str | None,
    workflow_run_id: str | None,
    step_run_id: str | None,
    step_name: str | None,
    execution_id: str | None,
) -> bool:
    if execution_id is not None and execution.execution_id != execution_id:
        return False
    owner = execution.owner
    return all(
        requested is None or actual == requested
        for requested, actual in (
            (workflow_id, owner.workflow_id),
            (workflow_run_id, owner.workflow_run_id),
            (step_run_id, owner.step_run_id),
            (step_name, owner.step_name),
        )
    )


def active_process_count(*, workflow_id: str | None = None) -> int:
    """Return registered executions, including ones waiting for a process slot."""

    with _PROCESS_EXECUTIONS_LOCK:
        if workflow_id is None:
            return len(_PROCESS_EXECUTIONS)
        return sum(
            execution.owner.workflow_id == workflow_id
            for execution in _PROCESS_EXECUTIONS.values()
        )


if os.name == "nt":
    from ctypes import wintypes

    JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
    JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JobObjectExtendedLimitInformation = 9

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


def _create_job(process: subprocess.Popen[bytes], memory_mb: int) -> int | None:
    if os.name != "nt":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        return None
    limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    limits.BasicLimitInformation.LimitFlags = (
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        | JOB_OBJECT_LIMIT_PROCESS_MEMORY
        | JOB_OBJECT_LIMIT_JOB_MEMORY
    )
    memory_bytes = max(256, memory_mb) * 1024 * 1024
    limits.ProcessMemoryLimit = memory_bytes
    limits.JobMemoryLimit = memory_bytes
    configured = kernel32.SetInformationJobObject(
        handle,
        JobObjectExtendedLimitInformation,
        ctypes.byref(limits),
        ctypes.sizeof(limits),
    )
    assigned = configured and kernel32.AssignProcessToJobObject(handle, process._handle)
    if not assigned:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


def _terminate_tree(process: subprocess.Popen[bytes], job_handle: int | None) -> None:
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        terminated = False
        if job_handle:
            kernel32.TerminateJobObject.restype = wintypes.BOOL
            kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
            terminated = bool(kernel32.TerminateJobObject(job_handle, 1))
        if not terminated and process.poll() is None:
            subprocess.run(
                ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        process.kill()


def _close_job(job_handle: int | None) -> None:
    if os.name == "nt" and job_handle:
        ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(job_handle)


def _tail(handle, maximum: int) -> bytes:
    size = handle.tell()
    handle.seek(max(0, size - maximum))
    return handle.read(maximum)


def _run_sync(
    command: Sequence[str],
    cwd: Path,
    timeout: int,
    env: Mapping[str, str] | None,
    merge_stderr: bool,
    memory_mb: int,
    maximum_output_bytes: int,
    execution: _ProcessExecution,
) -> ProcessResult:
    try:
        limit = max(1, resource_limits().local_process_concurrency)
        semaphore = _semaphore(limit)
        acquired = False
        while not execution.cancel_event.is_set():
            acquired = semaphore.acquire(timeout=0.1)
            if acquired:
                break
        if not acquired:
            return ProcessResult(-1, b"", b"", cancelled=True)
        try:
            if execution.cancel_event.is_set():
                return ProcessResult(-1, b"", b"", cancelled=True)
            with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
                creationflags = 0
                kwargs: dict = {}
                if os.name == "nt":
                    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
                    )
                else:
                    kwargs["start_new_session"] = True
                process = subprocess.Popen(
                    list(command),
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_file,
                    stderr=subprocess.STDOUT if merge_stderr else stderr_file,
                    env=dict(env) if env is not None else None,
                    creationflags=creationflags,
                    **kwargs,
                )
                job_handle = _create_job(process, memory_mb)
                execution.attach(process, job_handle)
                timed_out = False
                try:
                    process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    execution.request_cancel("timeout")
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        _terminate_tree(process, job_handle)
                        process.wait()
                finally:
                    _close_job(execution.detach())
                stdout = _tail(stdout_file, maximum_output_bytes)
                stderr = b"" if merge_stderr else _tail(stderr_file, maximum_output_bytes)
                return ProcessResult(
                    process.returncode if process.returncode is not None else -1,
                    stdout,
                    stderr,
                    timed_out,
                    execution.cancel_event.is_set() and not timed_out,
                )
        finally:
            semaphore.release()
    finally:
        _unregister_execution(execution)


def _cancel_processes_sync(
    *,
    workflow_id: str | None = None,
    workflow_run_id: str | None = None,
    step_run_id: str | None = None,
    step_name: str | None = None,
    execution_id: str | None = None,
    reason: str = "cancelled",
    wait_timeout: float = 20.0,
) -> int:
    with _PROCESS_EXECUTIONS_LOCK:
        selected = [
            execution
            for execution in _PROCESS_EXECUTIONS.values()
            if _matches_owner(
                execution,
                workflow_id=workflow_id,
                workflow_run_id=workflow_run_id,
                step_run_id=step_run_id,
                step_name=step_name,
                execution_id=execution_id,
            )
        ]
    for execution in selected:
        execution.request_cancel(reason)
    deadline = time.monotonic() + max(0.0, wait_timeout)
    for execution in selected:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        execution.done_event.wait(remaining)
    return len(selected)


async def cancel_processes(
    *,
    workflow_id: str | None = None,
    workflow_run_id: str | None = None,
    step_run_id: str | None = None,
    step_name: str | None = None,
    reason: str = "cancelled",
    wait_timeout: float = 20.0,
) -> int:
    """Terminate and reap every registered process matching the supplied owner fields."""

    return await asyncio.to_thread(
        _cancel_processes_sync,
        workflow_id=workflow_id,
        workflow_run_id=workflow_run_id,
        step_run_id=step_run_id,
        step_name=step_name,
        reason=reason,
        wait_timeout=wait_timeout,
    )


async def run_bounded_process(
    command: Sequence[str],
    *,
    cwd: Path,
    timeout: int,
    env: Mapping[str, str] | None = None,
    merge_stderr: bool = False,
    memory_mb: int | None = None,
    maximum_output_bytes: int = 1_000_000,
    owner: ProcessOwner | None = None,
) -> ProcessResult:
    limits = resource_limits()
    execution = _register_execution(owner or _CURRENT_OWNER.get() or ProcessOwner())
    worker = asyncio.create_task(
        asyncio.to_thread(
            _run_sync,
            tuple(str(item) for item in command),
            cwd,
            timeout,
            env,
            merge_stderr,
            memory_mb or limits.process_memory_mb,
            maximum_output_bytes,
            execution,
        ),
        name=f"bounded-process-{execution.execution_id}",
    )
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await asyncio.shield(
            asyncio.to_thread(
                _cancel_processes_sync,
                execution_id=execution.execution_id,
                reason="async_task_cancelled",
                wait_timeout=20.0,
            )
        )
        try:
            await asyncio.wait_for(asyncio.shield(worker), timeout=1.0)
        except (TimeoutError, asyncio.CancelledError):
            pass
        except Exception:
            # Preserve asyncio cancellation semantics after the process has been reaped.
            pass
        raise
