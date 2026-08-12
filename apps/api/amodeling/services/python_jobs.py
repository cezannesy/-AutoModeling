"""Background Python job subsystem for long-running computations.

`run_python` is synchronous and bounded (≤600s) and the SDK turn kills a step
after ~300s with no event, so a computation that needs to run for many minutes
or hours cannot complete. This module runs a script *detached* and returns
immediately, so the root agent can poll status / read logs / stop it across
many SDK turns. Liveness is judged by process aliveness + heartbeat freshness +
log growth rather than by SDK silence, and the job survives even if a single
SDK turn ends.

Layout (persistent, OUTSIDE the workspace so it survives clean-run isolation):
    <data_dir>/python-jobs/<workflow_id>/<job_id>/
        meta.json      job metadata (pid, status, timing, script, clean_root)
        status.json    exit sentinel written by the wrapper on completion
        heartbeat      touched by the wrapper's daemon thread every few seconds
        progress.json  optional, written by user code via MAS_JOB_PROGRESS
        stdout.log / stderr.log   streamed output
        clean/         isolated execution root for comp-code (else = workspace)
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from ..config import settings
from .code_execution import (
    _clean_environment,
    _write_import_launcher,
    _copy_inputs,
    _runtime_python,
    _writable_manifest,
    require_code_independence,
)
from .paths import safe_path
from .policy import StepPolicy

DEFAULT_JOB_TIMEOUT_SECONDS = 4 * 3600
MAX_JOB_TIMEOUT_SECONDS = 24 * 3600
MAX_CONCURRENT_JOBS_PER_WORKFLOW = 4
HEARTBEAT_INTERVAL_SECONDS = 5
# A freshly spawned detached process can take a moment to appear in the OS
# process table (tasklist on Windows). Until this grace elapses we never treat
# "not visible + no exit sentinel yet" as a crash, to avoid a startup race.
STARTUP_GRACE_SECONDS = 8
# Bounded blocking wait kept under the ~300s SDK inactivity window so a polling
# turn always returns before the runtime would declare it stalled.
MAX_POLL_WAIT_SECONDS = 240
_ACTIVE_STATES = frozenset({"running"})
_TERMINAL_STATES = frozenset({"completed", "failed", "timed_out", "stopped"})


class JobError(RuntimeError):
    """A background-job operation failed in a way the agent can recover from."""


# Supervising wrapper. The wrapper runs the user script as a NORMAL
# `python script.py` child (so multiprocessing/concurrent.futures work), writes
# a heartbeat from a daemon thread, and records an exit sentinel that survives an
# API restart (a detached process cannot be waited on by a new API instance).
_WRAPPER_SOURCE = r'''
import json, os, subprocess, sys, threading, time

job_dir = os.environ["MAS_JOB_DIR"]
heartbeat = os.path.join(job_dir, "heartbeat")
status_path = os.path.join(job_dir, "status.json")
stop = threading.Event()

def _beat():
    while not stop.is_set():
        try:
            with open(heartbeat, "w", encoding="utf-8") as handle:
                handle.write(str(time.time()))
        except OSError:
            pass
        stop.wait(%(interval)d)

threading.Thread(target=_beat, daemon=True).start()

script = sys.argv[1]
args = sys.argv[2:]
# Run the user script from the project root (matching run_clean_python) so that
# relative paths like user_data/, RESULTS.md and figures/ resolve correctly.
run_cwd = os.environ.get("MAS_JOB_CWD") or (os.path.dirname(script) or ".")
started = time.time()
result = {"status": "failed", "exit_code": None, "error": None, "started_at": started}
try:
    # The bundled interpreter is the embeddable distribution, whose python311._pth
    # makes CPython ignore PYTHONPATH and skip prepending the script directory, so
    # sibling imports (`from common import ...`, `import q1`) cannot resolve. Launch
    # through the same sys.path bootstrap run_clean_python uses when it is present.
    launcher = os.environ.get("MAS_IMPORT_LAUNCHER") or ""
    prefix = [launcher] if launcher and os.path.isfile(launcher) else []
    completed = subprocess.run([sys.executable, *prefix, script, *args], cwd=run_cwd)
    result["exit_code"] = completed.returncode
    result["status"] = "completed" if completed.returncode == 0 else "failed"
except Exception as exc:  # noqa: BLE001 - record any launch failure for the agent
    result["error"] = repr(exc)[:4000]
finally:
    result["finished_at"] = time.time()
    stop.set()
    tmp = status_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(result, handle)
    os.replace(tmp, status_path)
''' % {"interval": HEARTBEAT_INTERVAL_SECONDS}


def _jobs_root() -> Path:
    return settings.data_dir / "python-jobs"


def _job_dir(workflow_id: str, job_id: str) -> Path:
    return _jobs_root() / workflow_id / job_id


def jobs_dir_for_workflow(workflow_id: str) -> Path:
    """Public accessor for a workflow's job-state directory (used on delete)."""
    return _jobs_root() / workflow_id


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _process_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        # Capture bytes, never text: on a GBK console (e.g. Windows China, code
        # page 936) tasklist output is not UTF-8 and text=True would raise
        # UnicodeDecodeError. We only need to find the numeric PID token.
        out = subprocess.run(
            ["tasklist.exe", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return str(pid).encode("ascii") in (out.stdout or b"")
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    except OSError:
        return False
    return True


def _terminate_pid_tree(pid: int | None) -> None:
    if not pid:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return
    import signal
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _spawn_detached(
    command: list[str], cwd: Path, env: dict[str, str], out_handle: Any, err_handle: Any,
) -> subprocess.Popen[bytes]:
    """Spawn a fully detached process that survives the API process exiting.

    On Windows CREATE_BREAKAWAY_FROM_JOB lets the job outlive a parent job object,
    but Popen raises OSError when the parent job forbids breakaway (common under
    some launchers/CI). Fall back to a plain new process group in that case — the
    job still runs for the current session, just without cross-restart survival.
    """
    base_kwargs: dict[str, Any] = dict(
        cwd=cwd, stdin=subprocess.DEVNULL, stdout=out_handle, stderr=err_handle, env=env,
    )
    if os.name == "nt":
        new_group = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        breakaway = new_group | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
        try:
            return subprocess.Popen(command, creationflags=breakaway, **base_kwargs)
        except OSError:
            return subprocess.Popen(command, creationflags=new_group, **base_kwargs)
    return subprocess.Popen(command, start_new_session=True, **base_kwargs)


def _active_job_count(workflow_id: str) -> int:
    root = _jobs_root() / workflow_id
    if not root.is_dir():
        return 0
    count = 0
    for entry in root.iterdir():
        meta = _read_json(entry / "meta.json")
        if meta and meta.get("status") in _ACTIVE_STATES and _process_alive(meta.get("pid")):
            count += 1
    return count


def start_python_job(
    workspace: Path,
    script_rel: str,
    policy: StepPolicy,
    workflow_id: str,
    *,
    args: Iterable[str] = (),
    timeout: int = DEFAULT_JOB_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Spawn a detached long-running Python job and return its metadata immediately."""
    workspace = workspace.resolve()
    policy.require_execute(script_rel)
    if Path(script_rel).suffix.lower() != ".py":
        raise JobError("Only .py entry points can be launched as a background job")
    if _active_job_count(workflow_id) >= MAX_CONCURRENT_JOBS_PER_WORKFLOW:
        raise JobError(
            f"This workflow already has {MAX_CONCURRENT_JOBS_PER_WORKFLOW} active jobs; "
            "poll or stop one before starting another"
        )
    timeout = max(1, min(MAX_JOB_TIMEOUT_SECONDS, int(timeout)))
    job_id = f"job_{uuid.uuid4().hex[:16]}"
    job_dir = _job_dir(workflow_id, job_id)
    job_dir.mkdir(parents=True, exist_ok=True)

    # comp-code runs in an isolated clean root (same independence rules as
    # run_clean_python); other stages execute in the workspace directly.
    if policy.skill_name == "comp-code":
        require_code_independence(workspace)
        clean_root = (job_dir / "clean").resolve()
        clean_root.mkdir(parents=True, exist_ok=True)
        _copy_inputs(workspace, clean_root, policy)
        cache_root = clean_root / ".mas-clean-runtime"
        for sub in ("tmp", "matplotlib", "home", "appdata", "localappdata"):
            (cache_root / sub).mkdir(parents=True, exist_ok=True)
        run_root = clean_root
        env = _clean_environment(clean_root)
        # Sibling imports need the sys.path bootstrap; the embeddable runtime
        # ignores PYTHONPATH (see _write_import_launcher).
        env["MAS_IMPORT_LAUNCHER"] = str(_write_import_launcher(cache_root))
        before_manifest = _writable_manifest(clean_root, policy)
    else:
        run_root = workspace
        env = {**os.environ, "PYTHONUTF8": "1", "MPLBACKEND": "Agg"}
        before_manifest = {}

    script = safe_path(run_root, script_rel)
    if not script.is_file():
        raise JobError(f"Job entry point is missing: {script_rel}")

    wrapper = job_dir / "_wrapper.py"
    wrapper.write_text(_WRAPPER_SOURCE, encoding="utf-8")
    env["MAS_JOB_DIR"] = str(job_dir)
    env["MAS_JOB_PROGRESS"] = str(job_dir / "progress.json")
    env["MAS_JOB_CWD"] = str(run_root)

    stdout_log = job_dir / "stdout.log"
    stderr_log = job_dir / "stderr.log"
    command = [
        _runtime_python().as_posix(), wrapper.as_posix(), script.as_posix(),
        *[str(value) for value in args],
    ]
    with stdout_log.open("wb") as out_handle, stderr_log.open("wb") as err_handle:
        process = _spawn_detached(command, run_root, env, out_handle, err_handle)

    meta = {
        "job_id": job_id,
        "workflow_id": workflow_id,
        "skill_name": policy.skill_name,
        "pid": process.pid,
        "status": "running",
        "script": script_rel,
        "args": [str(value) for value in args],
        "timeout": timeout,
        "created_at": time.time(),
        "run_root": str(run_root),
        "clean_root": str(run_root) if policy.skill_name == "comp-code" else "",
        "workspace": str(workspace),
        "before_manifest": before_manifest,
        "outputs_collected": False,
        "changed_paths": [],
    }
    _write_json_atomic(job_dir / "meta.json", meta)
    return {
        "job_id": job_id,
        "status": "running",
        "pid": process.pid,
        "message": "后台作业已启动；用 poll_python_job 轮询状态、read_job_log 读日志、stop_python_job 停止。",
    }


def _collect_outputs(meta: dict[str, Any], job_dir: Path) -> list[str]:
    """Copy comp-code job outputs back into the workspace exactly once."""
    if meta.get("outputs_collected") or meta.get("skill_name") != "comp-code":
        return list(meta.get("changed_paths") or [])
    from .policy import policy_for_step

    clean_root = Path(meta["clean_root"])
    workspace = Path(meta["workspace"])
    policy = policy_for_step(meta["skill_name"], ())
    after = _writable_manifest(clean_root, policy)
    before = meta.get("before_manifest") or {}
    changed = sorted(rel for rel, digest in after.items() if before.get(rel) != digest)
    for rel in changed:
        source = clean_root.joinpath(*PurePosixPath(rel).parts)
        target = safe_path(workspace, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    meta["changed_paths"] = changed
    meta["outputs_collected"] = True
    _write_json_atomic(job_dir / "meta.json", meta)
    return changed


def _sync_status(meta: dict[str, Any], job_dir: Path) -> dict[str, Any]:
    """Reconcile persisted status with the live process + exit sentinel."""
    if meta.get("status") in _TERMINAL_STATES:
        return meta
    sentinel = _read_json(job_dir / "status.json")
    alive = _process_alive(meta.get("pid"))
    elapsed = time.time() - float(meta.get("created_at") or time.time())
    if sentinel is not None:
        # The exit sentinel is authoritative and is written before the wrapper
        # exits, so it wins regardless of process-table visibility timing.
        meta["status"] = str(sentinel.get("status") or "completed")
        meta["exit_code"] = sentinel.get("exit_code")
        if sentinel.get("error"):
            meta["error"] = sentinel.get("error")
    elif not alive and elapsed >= STARTUP_GRACE_SECONDS:
        # Process gone without a sentinel = killed/crashed at the OS level.
        meta["status"] = "failed"
        meta["error"] = meta.get("error") or "job process exited without an exit sentinel"
    elif not alive:
        # Too soon to conclude anything: the detached process may not have
        # appeared in the process table yet. Keep it "running" for now.
        pass
    elif elapsed > float(meta.get("timeout") or DEFAULT_JOB_TIMEOUT_SECONDS):
        _terminate_pid_tree(meta.get("pid"))
        meta["status"] = "timed_out"
    if meta["status"] == "completed":
        _collect_outputs(meta, job_dir)
    _write_json_atomic(job_dir / "meta.json", meta)
    return meta


def _heartbeat_age(job_dir: Path) -> float | None:
    beat = job_dir / "heartbeat"
    if not beat.is_file():
        return None
    return round(max(0.0, time.time() - beat.stat().st_mtime), 1)


def poll_python_job(workflow_id: str, job_id: str, *, wait_seconds: int = 0) -> dict[str, Any]:
    """Return current job status; optionally block (bounded) until it finishes."""
    job_dir = _job_dir(workflow_id, job_id)
    meta = _read_json(job_dir / "meta.json")
    if not meta:
        raise JobError(f"Unknown job: {job_id}")
    deadline = time.monotonic() + max(0, min(MAX_POLL_WAIT_SECONDS, int(wait_seconds)))
    meta = _sync_status(meta, job_dir)
    while meta["status"] in _ACTIVE_STATES and time.monotonic() < deadline:
        time.sleep(1.0)
        meta = _sync_status(meta, job_dir)
    stdout_log = job_dir / "stdout.log"
    stderr_log = job_dir / "stderr.log"
    return {
        "job_id": job_id,
        "status": meta["status"],
        "exit_code": meta.get("exit_code"),
        "error": meta.get("error"),
        "elapsed_seconds": round(time.time() - float(meta.get("created_at") or time.time()), 1),
        "heartbeat_age_seconds": _heartbeat_age(job_dir),
        "stdout_bytes": stdout_log.stat().st_size if stdout_log.is_file() else 0,
        "stderr_bytes": stderr_log.stat().st_size if stderr_log.is_file() else 0,
        "progress": _read_json(job_dir / "progress.json"),
        "changed_paths": list(meta.get("changed_paths") or []),
    }


def read_job_log(
    workflow_id: str, job_id: str, *, stream: str = "stdout", offset: int = 0, max_bytes: int = 40000,
) -> dict[str, Any]:
    """Read a slice of a job's stdout/stderr log from a byte offset (tails by default)."""
    job_dir = _job_dir(workflow_id, job_id)
    if not (job_dir / "meta.json").is_file():
        raise JobError(f"Unknown job: {job_id}")
    log_path = job_dir / ("stderr.log" if stream == "stderr" else "stdout.log")
    if not log_path.is_file():
        return {"job_id": job_id, "stream": stream, "offset": 0, "next_offset": 0, "eof": True, "text": ""}
    size = log_path.stat().st_size
    max_bytes = max(1, min(200000, int(max_bytes)))
    start = max(0, size - max_bytes) if int(offset) <= 0 else min(int(offset), size)
    with log_path.open("rb") as handle:
        handle.seek(start)
        chunk = handle.read(max_bytes)
    return {
        "job_id": job_id, "stream": stream, "offset": start,
        "next_offset": start + len(chunk), "eof": start + len(chunk) >= size,
        "text": chunk.decode("utf-8", errors="replace"),
    }


def stop_python_job(workflow_id: str, job_id: str) -> dict[str, Any]:
    """Terminate a running job's process tree and mark it stopped."""
    job_dir = _job_dir(workflow_id, job_id)
    meta = _read_json(job_dir / "meta.json")
    if not meta:
        raise JobError(f"Unknown job: {job_id}")
    if meta.get("status") in _TERMINAL_STATES:
        return {"job_id": job_id, "status": meta["status"], "message": "job already finished"}
    _terminate_pid_tree(meta.get("pid"))
    meta["status"] = "stopped"
    meta["finished_at"] = time.time()
    _write_json_atomic(job_dir / "meta.json", meta)
    return {"job_id": job_id, "status": "stopped", "message": "后台作业已停止"}


def stop_workflow_jobs(workflow_id: str) -> int:
    """Stop every active job for a workflow (used on delete/restart)."""
    root = _jobs_root() / workflow_id
    if not root.is_dir():
        return 0
    stopped = 0
    for entry in sorted(root.iterdir()):
        meta = _read_json(entry / "meta.json")
        if meta and meta.get("status") in _ACTIVE_STATES:
            _terminate_pid_tree(meta.get("pid"))
            meta["status"] = "stopped"
            _write_json_atomic(entry / "meta.json", meta)
            stopped += 1
    return stopped
