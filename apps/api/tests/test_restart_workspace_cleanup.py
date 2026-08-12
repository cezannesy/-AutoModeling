"""Regression: restarting a workflow must clear prior-run files but keep user_data.

Before the fix, `engine.restart` only invalidated DB artifact_versions and left
the workspace on disk untouched, so a fresh run from step one started on top of
the previous run's PROBLEM_ANALYSIS.md / code / figures / paper, and stale files
could be mistaken for new outputs. This asserts generated files are removed while
user-provided inputs (user_data/**) survive, and the standard directories are
re-established.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from amodeling.database import db
from amodeling.schemas import WorkflowCreate
from amodeling.services.workflow_engine import engine
from amodeling.services.workspace_catalog import workspace_catalog


@pytest.mark.asyncio
async def test_restart_clears_generated_files_but_keeps_user_data() -> None:
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="restart cleanup"))
    workspace = Path(workflow["workspace_dir"])

    # User input that MUST survive a restart.
    user_input = workspace / "user_data" / "problem.txt"
    user_input.parent.mkdir(parents=True, exist_ok=True)
    user_input.write_text("the competition problem", encoding="utf-8")

    # Generated artifacts from a prior run that MUST be cleared.
    analysis = workspace / "PROBLEM_ANALYSIS.md"
    analysis.write_text("stale analysis", encoding="utf-8")
    code_file = workspace / "code" / "main.py"
    code_file.parent.mkdir(parents=True, exist_ok=True)
    code_file.write_text("print('stale')", encoding="utf-8")
    figure = workspace / "figures" / "old.png"
    figure.parent.mkdir(parents=True, exist_ok=True)
    figure.write_bytes(b"stale-png")
    overlay = workspace / ".mas" / "overlays" / "old-run" / "candidate.md"
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text("stale overlay", encoding="utf-8")

    # Exercise the reset helper directly (the full restart() path also starts a
    # background run, which needs a seeded connection; the workspace-cleanup
    # behavior under test lives entirely in _reset_workspace_for_restart).
    removed = engine._reset_workspace_for_restart(db.workflow(workflow["id"]))

    assert removed >= 1
    # Inputs preserved.
    assert user_input.exists()
    assert user_input.read_text(encoding="utf-8") == "the competition problem"
    # Generated files gone.
    assert not analysis.exists()
    assert not code_file.exists()
    assert not figure.exists()
    assert not overlay.exists()
    # Standard directories re-established.
    for directory in ("user_data", "code", "figures", "paper"):
        assert (workspace / directory).is_dir()


@pytest.mark.asyncio
async def test_restart_reconciles_the_artifact_catalog() -> None:
    """The 正式产物区 lists from the workspace catalog, not the filesystem.

    Regression: a first fix cleared files on disk but never reconciled the
    catalog, so restart left stale MODELING_REPORT.md / code/** rows visible in
    the official artifacts panel even though the files were gone.
    """
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="catalog reconcile"))
    wid = workflow["id"]
    workspace = Path(workflow["workspace_dir"])

    user_input = workspace / "user_data" / "problem.txt"
    user_input.write_text("problem", encoding="utf-8")
    (workspace / "MODELING_REPORT.md").write_text("stale report", encoding="utf-8")
    code_file = workspace / "code" / "main.py"
    code_file.parent.mkdir(parents=True, exist_ok=True)
    code_file.write_text("print('stale')", encoding="utf-8")

    # Seed the catalog so the generated files are "committed" and listed, exactly
    # like the state the UI shows after a run.
    workspace_catalog.refresh(wid, workspace, reason="seed")
    listed_before = {item["path"] for item in workspace_catalog.list(wid, workspace)}
    assert "MODELING_REPORT.md" in listed_before
    assert "code/main.py" in listed_before

    engine._reset_workspace_for_restart(db.workflow(wid))

    listed_after = {item["path"] for item in workspace_catalog.list(wid, workspace)}
    # Generated artifacts no longer listed in the official-artifacts panel.
    assert "MODELING_REPORT.md" not in listed_after
    assert "code/main.py" not in listed_after
    # User input still listed.
    assert "user_data/problem.txt" in listed_after
