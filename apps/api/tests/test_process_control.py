from __future__ import annotations

import sys
from pathlib import Path
import asyncio
from types import SimpleNamespace

import pytest

from amodeling.database import db
from amodeling.schemas import WorkflowCreate
from amodeling.services import process_control
from amodeling.services.process_control import (
    ProcessOwner,
    active_process_count,
    cancel_processes,
    run_bounded_process,
)
from amodeling.services.workflow_engine import engine


async def _wait_for_registration(workflow_id: str) -> None:
    for _ in range(100):
        if active_process_count(workflow_id=workflow_id):
            await asyncio.sleep(0.2)
            return
        await asyncio.sleep(0.02)
    raise AssertionError("bounded process was not registered")


def _process_tree_scripts(tmp_path: Path) -> tuple[Path, Path]:
    child = tmp_path / "child.py"
    child.write_text(
        "import pathlib, sys, time\n"
        "time.sleep(1.2)\n"
        "pathlib.Path(sys.argv[1]).write_text('orphan', encoding='utf-8')\n",
        encoding="utf-8",
    )
    parent = tmp_path / "parent.py"
    parent.write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    return parent, child


@pytest.mark.asyncio
async def test_bounded_process_captures_output(tmp_path: Path) -> None:
    result = await run_bounded_process(
        [sys.executable, "-c", "print('bounded')"], cwd=tmp_path, timeout=10
    )
    assert result.returncode == 0
    assert result.stdout.decode().strip() == "bounded"
    assert result.timed_out is False


@pytest.mark.asyncio
async def test_bounded_process_reports_timeout(tmp_path: Path) -> None:
    result = await run_bounded_process(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path,
        timeout=1,
    )
    assert result.timed_out is True
    assert result.returncode != 0


@pytest.mark.asyncio
async def test_failed_process_start_is_unregistered(tmp_path: Path) -> None:
    workflow_id = "workflow-spawn-failure"
    with pytest.raises(FileNotFoundError):
        await run_bounded_process(
            [str(tmp_path / "missing-executable.exe")],
            cwd=tmp_path,
            timeout=1,
            owner=ProcessOwner(workflow_id=workflow_id),
        )
    assert active_process_count(workflow_id=workflow_id) == 0


@pytest.mark.asyncio
async def test_explicit_workflow_cancellation_terminates_process_tree(tmp_path: Path) -> None:
    workflow_id = "workflow-explicit-cancel"
    marker = tmp_path / "orphan.txt"
    parent, child = _process_tree_scripts(tmp_path)
    running = asyncio.create_task(
        run_bounded_process(
            [sys.executable, str(parent), str(child), str(marker)],
            cwd=tmp_path,
            timeout=30,
            owner=ProcessOwner(workflow_id=workflow_id, step_name="comp-code"),
        )
    )
    await _wait_for_registration(workflow_id)

    assert await cancel_processes(workflow_id=workflow_id, reason="test_pause") == 1
    result = await running

    assert result.cancelled is True
    assert result.returncode != 0
    assert active_process_count(workflow_id=workflow_id) == 0
    await asyncio.sleep(1.5)
    assert not marker.exists()


@pytest.mark.asyncio
async def test_async_task_cancellation_reaps_process_tree(tmp_path: Path) -> None:
    workflow_id = "workflow-task-cancel"
    marker = tmp_path / "orphan.txt"
    parent, child = _process_tree_scripts(tmp_path)
    running = asyncio.create_task(
        run_bounded_process(
            [sys.executable, str(parent), str(child), str(marker)],
            cwd=tmp_path,
            timeout=30,
            owner=ProcessOwner(workflow_id=workflow_id, step_name="comp-code"),
        )
    )
    await _wait_for_registration(workflow_id)

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert active_process_count(workflow_id=workflow_id) == 0
    await asyncio.sleep(1.5)
    assert not marker.exists()


@pytest.mark.asyncio
async def test_workflow_pause_waits_for_safe_point_and_retains_draft_overlay(
    tmp_path: Path, seeded_user_connection: str
) -> None:
    async def blocking_runner(workflow: dict, step: dict) -> None:
        workspace = Path(workflow["workspace_dir"])
        draft = workspace / "code" / "main.py"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text("print('draft survives pause')\n", encoding="utf-8")
        await run_bounded_process(
            [sys.executable, "-c", "import time; time.sleep(0.5)"],
            cwd=workspace,
            timeout=30,
        )

    engine.runner = blocking_runner
    workflow = engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title="process cancellation",
            params={"skip_improvement_loop": True, "validation_mode": "fast"},
        )
    )
    await engine.start(workflow["id"])
    await _wait_for_registration(workflow["id"])

    await engine.pause(workflow["id"])

    current = db.workflow(workflow["id"])
    assert current is not None and current["status"] == "running"
    assert current["pause_pending"] == 1
    assert active_process_count(workflow_id=workflow["id"]) == 1

    for _ in range(100):
        current = db.workflow(workflow["id"])
        if current and current["status"] == "paused":
            break
        await asyncio.sleep(0.02)
    assert current is not None and current["status"] == "paused"
    assert current["steps"][0]["status"] == "running"
    workflow_run = db.one(
        "SELECT status FROM workflow_runs WHERE workflow_id=? ORDER BY created_at DESC LIMIT 1",
        (workflow["id"],),
    )
    assert workflow_run is not None and workflow_run["status"] == "paused"
    step_run = db.one(
        "SELECT status,overlay_dir,last_safe_point FROM step_runs "
        "WHERE workflow_id=? ORDER BY created_at DESC LIMIT 1",
        (workflow["id"],),
    )
    assert step_run is not None and step_run["status"] == "paused"
    assert step_run["last_safe_point"] == "candidate_generated"
    overlay_dir = Path(step_run["overlay_dir"])
    assert (overlay_dir / "view" / "code" / "main.py").read_text(encoding="utf-8") == (
        "print('draft survives pause')\n"
    )
    # The SDK-only runtime persists StepRun/session state; the retired legacy
    # AgentTask table is intentionally not part of pause or recovery semantics.
    assert db.one(
        "SELECT 1 AS found FROM agent_sessions WHERE workflow_id=?",
        (workflow["id"],),
    ) is None
    assert active_process_count(workflow_id=workflow["id"]) == 0
    await engine.stop(workflow["id"])


@pytest.mark.asyncio
async def test_pause_force_interrupts_a_wedged_turn_that_never_reaches_safe_point(
    tmp_path: Path, seeded_user_connection: str
) -> None:
    """The pause button must work even when the turn is wedged (never reaches a
    safe_point) — the reported '暂停失效' bug. pause() escalates in the background:
    after the grace window it hard-interrupts and marks the step resumable.
    """
    async def wedged_runner(workflow: dict, step: dict) -> None:
        # Simulates a turn stuck in a long tool/gateway wait: no safe_point ever.
        await run_bounded_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=Path(workflow["workspace_dir"]),
            timeout=60,
        )

    engine.runner = wedged_runner
    engine._pause_grace_seconds = 0.5  # keep the test fast
    workflow = engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title="wedged pause",
            params={"skip_improvement_loop": True, "validation_mode": "fast"},
        )
    )
    try:
        await engine.start(workflow["id"])
        await _wait_for_registration(workflow["id"])

        await engine.pause(workflow["id"])  # returns immediately; escalates in bg

        # Within the grace + interrupt window the wedged workflow must become paused.
        for _ in range(100):
            current = db.workflow(workflow["id"])
            if current and current["status"] == "paused":
                break
            await asyncio.sleep(0.05)
        assert current is not None and current["status"] == "paused"
        # The interrupted step is left in a resumable state so Resume re-runs
        # exactly that unit from the durable journal (interrupted/paused/stalled
        # are all picked up by _latest_resumable_step_run).
        step_run = db.one(
            "SELECT status FROM step_runs WHERE workflow_id=? ORDER BY created_at DESC LIMIT 1",
            (workflow["id"],),
        )
        assert step_run is not None and step_run["status"] in {"paused", "interrupted", "stalled"}
        assert active_process_count(workflow_id=workflow["id"]) == 0
    finally:
        engine._pause_grace_seconds = 8.0
        await engine.stop(workflow["id"])


@pytest.mark.asyncio
async def test_cancellation_releases_execution_waiting_for_process_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        process_control,
        "resource_limits",
        lambda: SimpleNamespace(local_process_concurrency=1, process_memory_mb=512),
    )
    blocker_id = "workflow-slot-blocker"
    queued_id = "workflow-slot-queued"
    blocker = asyncio.create_task(
        run_bounded_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=tmp_path,
            timeout=30,
            owner=ProcessOwner(workflow_id=blocker_id),
        )
    )
    await _wait_for_registration(blocker_id)
    queued = asyncio.create_task(
        run_bounded_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=tmp_path,
            timeout=30,
            owner=ProcessOwner(workflow_id=queued_id),
        )
    )
    await _wait_for_registration(queued_id)

    assert await cancel_processes(workflow_id=queued_id, reason="test_queued_cancel") == 1
    queued_result = await asyncio.wait_for(queued, timeout=2)
    assert queued_result.cancelled is True
    assert active_process_count(workflow_id=queued_id) == 0

    await cancel_processes(workflow_id=blocker_id, reason="test_cleanup")
    await blocker
