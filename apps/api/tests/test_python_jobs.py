"""Background Python job subsystem: real detached lifecycle + isolation.

Covers the user-reported gap that the coding step cannot run long computations:
a job is spawned detached, polled to completion across calls, its outputs are
collected back into the workspace, logs are readable, and stop terminates a
still-running job. Uses short real scripts (not mocks) against the runtime
python so the detached-process + heartbeat + exit-sentinel path is exercised.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from amodeling.services import python_jobs
from amodeling.services.policy import StepPolicy


def _comp_code_policy() -> StepPolicy:
    return StepPolicy(
        skill_name="comp-code",
        allowed_tools=frozenset({"start_python_job", "poll_python_job", "read_job_log", "stop_python_job"}),
        read_globs=("**",),
        write_globs=("code/**", "RESULTS.md", "results/**", "figures/all_results.json"),
        execute_globs=("code/**/*.py", "code/*.py"),
        required_outputs=(),
    )


def _seed_workspace(root: Path) -> None:
    (root / "user_data").mkdir(parents=True, exist_ok=True)
    (root / "code").mkdir(parents=True, exist_ok=True)
    (root / "user_data" / "input.txt").write_text("7\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_job_runs_detached_completes_and_collects_outputs(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    # A short but real computation that reads an input and writes an output using
    # relative paths (proving cwd == project root) and prints to stdout.
    (tmp_path / "code" / "main.py").write_text(
        "from pathlib import Path\n"
        "value = int(Path('user_data/input.txt').read_text().strip())\n"
        "print('computing', value)\n"
        "Path('RESULTS.md').write_text(f'answer={value * 6}\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    policy = _comp_code_policy()

    started = python_jobs.start_python_job(tmp_path, "code/main.py", policy, "wf_jobs_1")
    assert started["status"] == "running"
    job_id = started["job_id"]

    status = python_jobs.poll_python_job("wf_jobs_1", job_id, wait_seconds=60)
    assert status["status"] == "completed", status
    assert status["exit_code"] == 0
    assert "RESULTS.md" in status["changed_paths"]

    # Output collected back into the workspace.
    assert (tmp_path / "RESULTS.md").read_text(encoding="utf-8").strip() == "answer=42"
    # stdout captured and readable.
    log = python_jobs.read_job_log("wf_jobs_1", job_id, stream="stdout")
    assert "computing 7" in log["text"]
    assert log["eof"] is True


@pytest.mark.asyncio
async def test_poll_reports_failure_exit_code(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    (tmp_path / "code" / "main.py").write_text(
        "import sys\nprint('about to fail')\nsys.exit(3)\n", encoding="utf-8"
    )
    started = python_jobs.start_python_job(tmp_path, "code/main.py", _comp_code_policy(), "wf_jobs_2")
    status = python_jobs.poll_python_job("wf_jobs_2", started["job_id"], wait_seconds=60)
    assert status["status"] == "failed"
    assert status["exit_code"] == 3


@pytest.mark.asyncio
async def test_stop_terminates_a_running_job(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    (tmp_path / "code" / "main.py").write_text(
        "import time\nfor _ in range(600):\n    time.sleep(1)\n", encoding="utf-8"
    )
    started = python_jobs.start_python_job(tmp_path, "code/main.py", _comp_code_policy(), "wf_jobs_3")
    job_id = started["job_id"]
    # It should be alive right after start.
    running = python_jobs.poll_python_job("wf_jobs_3", job_id)
    assert running["status"] == "running"

    stopped = python_jobs.stop_python_job("wf_jobs_3", job_id)
    assert stopped["status"] == "stopped"
    after = python_jobs.poll_python_job("wf_jobs_3", job_id)
    assert after["status"] == "stopped"


@pytest.mark.asyncio
async def test_unknown_job_raises(tmp_path: Path) -> None:
    with pytest.raises(python_jobs.JobError):
        python_jobs.poll_python_job("wf_jobs_4", "job_does_not_exist")
