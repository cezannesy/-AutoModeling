from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from amodeling.database import db, now
from amodeling.schemas import StepStatus, WorkflowCreate, WorkflowStatus
from amodeling.services.execution_runtime import (
    StepOverlay,
    finalize_step_commit,
    recover_workspace_commits,
)
from amodeling.services.policy import StepPolicy
from amodeling.services.workflow_engine import WorkflowControl, engine


def _analysis_text(suffix: str) -> str:
    return "\n".join(
        f"## Section {index}\n" + ((f"Evidence and analysis {suffix}. " * 35) + "\n")
        for index in range(1, 7)
    )


def _workflow(title: str) -> dict:
    return engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title=title,
            params={"skip_improvement_loop": True, "validation_mode": "fast"},
            enable_checkpoints=True,
        )
    )


def test_step_overlay_rejects_unauthorized_changes_without_touching_workspace(
    tmp_path: Path,
) -> None:
    (tmp_path / "input.txt").write_text("authoritative", encoding="utf-8")
    policy = StepPolicy(
        skill_name="test",
        allowed_tools=frozenset(),
        read_globs=("input.txt",),
        write_globs=("output.txt",),
        execute_globs=(),
        required_outputs=("output.txt",),
    )
    overlay = StepOverlay(tmp_path, "run-1", policy)
    view = overlay.prepare()
    (view / "output.txt").write_text("candidate", encoding="utf-8")
    (view / "input.txt").write_text("tampered", encoding="utf-8")

    # 2026-07-27 redesign: stage_permissions is advisory — an out-of-scope write is
    # DETECTED (returned in the change set) and logged, but no longer raises, so an
    # unattended run never stalls. Overlay isolation still holds: the base
    # workspace is never mutated in place (writes live only in the overlay view).
    changed, _deleted = overlay.validate_policy()
    assert "input.txt" in changed
    assert not overlay.policy.can_write("input.txt")
    assert (tmp_path / "input.txt").read_text(encoding="utf-8") == "authoritative"
    assert not (tmp_path / "output.txt").exists()
    overlay.discard()


def test_step_overlay_resumes_original_sparse_draft_without_copying_workspace(
    tmp_path: Path,
) -> None:
    (tmp_path / "input.txt").write_text("authoritative", encoding="utf-8")
    policy = StepPolicy(
        skill_name="test",
        allowed_tools=frozenset(),
        read_globs=("input.txt",),
        write_globs=("output.txt",),
        execute_globs=(),
        required_outputs=("output.txt",),
    )
    resumed = StepOverlay(tmp_path, "run-interrupted", policy)
    resumed_view = resumed.prepare()
    (resumed_view / "output.txt").write_text("retained draft", encoding="utf-8")
    resumed_view = resumed.prepare(seed_view=resumed_view)

    assert (resumed_view / "input.txt").read_text(encoding="utf-8") == "authoritative"
    assert (resumed_view / "output.txt").read_text(encoding="utf-8") == "retained draft"
    assert resumed.changes() == (["output.txt"], [])


def test_interrupted_multi_file_commit_rolls_back_from_journal() -> None:
    workflow = _workflow("commit rollback")
    root = Path(workflow["workspace_dir"])
    (root / "existing.txt").write_text("before", encoding="utf-8")
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    step = workflow["steps"][0]
    step_run = db.create_step_run(
        workflow_run["id"],
        step["skill_name"],
        workflow_step_id=step["id"],
        status="running",
    )
    policy = StepPolicy(
        skill_name="journal-test",
        allowed_tools=frozenset(),
        read_globs=("existing.txt",),
        write_globs=("existing.txt", "created.txt"),
        execute_globs=(),
        required_outputs=("existing.txt", "created.txt"),
    )
    overlay = StepOverlay(root, step_run["id"], policy)
    view = overlay.prepare()
    (view / "existing.txt").write_text("after", encoding="utf-8")
    (view / "created.txt").write_text("new", encoding="utf-8")

    result = overlay.commit(workflow["id"], workflow_run["id"])

    assert set(result.changed_paths) == {"created.txt", "existing.txt"}
    assert (root / "existing.txt").read_text(encoding="utf-8") == "after"
    assert (root / ".mas" / "commits" / step_run["id"] / "journal.json").is_file()
    recovered = recover_workspace_commits(root, workflow["id"])
    assert recovered["rolled_back"] == [step_run["id"]]
    assert (root / "existing.txt").read_text(encoding="utf-8") == "before"
    assert not (root / "created.txt").exists()
    assert not (root / ".mas" / "commits" / step_run["id"]).exists()
    assert db.one(
        "SELECT COUNT(*) AS count FROM artifact_versions WHERE step_run_id=? AND state='invalidated'",
        (step_run["id"],),
    )["count"] == 2


def test_acknowledged_commit_is_finalized_without_rollback() -> None:
    workflow = _workflow("commit finalize")
    root = Path(workflow["workspace_dir"])
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    step = workflow["steps"][0]
    step_run = db.create_step_run(
        workflow_run["id"],
        step["skill_name"],
        workflow_step_id=step["id"],
        status="completed",
    )
    policy = StepPolicy(
        skill_name="journal-test",
        allowed_tools=frozenset(),
        read_globs=(),
        write_globs=("result.txt",),
        execute_globs=(),
        required_outputs=("result.txt",),
    )
    overlay = StepOverlay(root, step_run["id"], policy)
    view = overlay.prepare()
    (view / "result.txt").write_text("committed", encoding="utf-8")
    overlay.commit(workflow["id"], workflow_run["id"])
    db.execute(
        "UPDATE workflow_steps SET status='completed' WHERE id=?", (step["id"],)
    )

    recovered = recover_workspace_commits(root, workflow["id"])

    assert recovered["finalized"] == [step_run["id"]]
    assert (root / "result.txt").read_text(encoding="utf-8") == "committed"
    assert not (root / ".mas" / "backups" / step_run["id"]).exists()
    assert finalize_step_commit(root, step_run["id"]) is False


def test_comp_code_result_versions_use_immutable_run_filenames() -> None:
    workflow = _workflow("versioned code results")
    root = Path(workflow["workspace_dir"])
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    code_step = next(
        step for step in workflow["steps"] if step["skill_name"] == "comp-code"
    )
    policy = StepPolicy(
        skill_name="comp-code",
        allowed_tools=frozenset(),
        read_globs=(),
        write_globs=("RESULTS.md", "figures/all_results.json", "code/main.py"),
        execute_globs=(),
        required_outputs=("RESULTS.md", "figures/all_results.json"),
    )

    def commit_version(step_run_id: str, label: str) -> None:
        step_run = db.create_step_run(
            workflow_run["id"],
            code_step["skill_name"],
            step_run_id=step_run_id,
            workflow_step_id=code_step["id"],
            status="running",
        )
        overlay = StepOverlay(root, step_run["id"], policy)
        view = overlay.prepare()
        (view / "RESULTS.md").write_text(label, encoding="utf-8")
        (view / "figures" / "all_results.json").write_text(
            json.dumps({"version": label}), encoding="utf-8"
        )
        (view / "code" / "main.py").write_text(
            f"print({label!r})\n", encoding="utf-8"
        )
        overlay.commit(workflow["id"], workflow_run["id"])
        overlay.finalize_commit()

    commit_version("code-run-one", "first")
    first_root = root / ".mas" / "artifact_store" / "code-run-one"
    first_results = first_root / "RESULTS.code-run-one.md"
    first_json = first_root / "all_results.code-run-one.json"
    assert first_results.read_text(encoding="utf-8") == "first"
    assert json.loads(first_json.read_text(encoding="utf-8")) == {"version": "first"}
    assert (first_root / "code" / "main.py").is_file()

    commit_version("code-run-two", "second")
    second_root = root / ".mas" / "artifact_store" / "code-run-two"

    assert (root / "RESULTS.md").read_text(encoding="utf-8") == "second"
    assert json.loads(
        (root / "figures" / "all_results.json").read_text(encoding="utf-8")
    ) == {"version": "second"}
    assert first_results.read_text(encoding="utf-8") == "first"
    assert json.loads(first_json.read_text(encoding="utf-8")) == {"version": "first"}
    assert (second_root / "RESULTS.code-run-two.md").read_text(encoding="utf-8") == "second"
    assert json.loads(
        (second_root / "all_results.code-run-two.json").read_text(encoding="utf-8")
    ) == {"version": "second"}

    versions = db.all(
        "SELECT file_path,version,storage_path FROM artifact_versions "
        "WHERE workflow_id=? AND file_path IN ('RESULTS.md','figures/all_results.json') "
        "ORDER BY file_path,version",
        (workflow["id"],),
    )
    assert versions == [
        {
            "file_path": "RESULTS.md",
            "version": 1,
            "storage_path": ".mas/artifact_store/code-run-one/RESULTS.code-run-one.md",
        },
        {
            "file_path": "RESULTS.md",
            "version": 2,
            "storage_path": ".mas/artifact_store/code-run-two/RESULTS.code-run-two.md",
        },
        {
            "file_path": "figures/all_results.json",
            "version": 1,
            "storage_path": ".mas/artifact_store/code-run-one/all_results.code-run-one.json",
        },
        {
            "file_path": "figures/all_results.json",
            "version": 2,
            "storage_path": ".mas/artifact_store/code-run-two/all_results.code-run-two.json",
        },
    ]


@pytest.mark.asyncio
async def test_checkpoint_feedback_creates_revision_and_requires_evidence() -> None:
    workflow = _workflow("revision")
    root = Path(workflow["workspace_dir"])
    initial = _analysis_text("before")
    (root / "PROBLEM_ANALYSIS.md").write_text(initial, encoding="utf-8")
    step = workflow["steps"][0]
    db.execute(
        "UPDATE workflow_steps SET status=? WHERE id=?",
        (StepStatus.waiting_checkpoint, step["id"]),
    )
    db.execute(
        "UPDATE workflows SET status=? WHERE id=?",
        (WorkflowStatus.paused, workflow["id"]),
    )
    checkpoint_id = db.execute(
        "INSERT INTO checkpoints(workflow_id,step_name,checkpoint_type,data,status,created_at) "
        "VALUES(?,?,'approve','{}','pending',?)",
        (workflow["id"], step["skill_name"], now()),
    )

    blocker = asyncio.create_task(asyncio.Event().wait())
    engine.tasks[workflow["id"]] = blocker
    try:
        await engine.resolve_checkpoint(
            workflow["id"], "revise", {"feedback": "Clarify every subproblem boundary"}
        )
    finally:
        blocker.cancel()
        await asyncio.gather(blocker, return_exceptions=True)
        engine.tasks.pop(workflow["id"], None)
    revision = db.one(
        "SELECT * FROM step_revisions WHERE checkpoint_id=?", (checkpoint_id,)
    )
    assert revision and revision["feedback"] == "Clarify every subproblem boundary"
    await engine._wait_checkpoint(workflow["id"], step, WorkflowControl())

    async def revision_runner(run_workflow: dict, run_step: dict) -> None:
        view = Path(run_workflow["workspace_dir"])
        (view / "PROBLEM_ANALYSIS.md").write_text(
            _analysis_text("after, with explicit subproblem boundaries"), encoding="utf-8"
        )
        evidence = view / ".mas" / "revisions" / f"{revision['id']}.json"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(
            json.dumps(
                {
                    "revision_id": revision["id"],
                    "items": [
                        {
                            "feedback": revision["feedback"],
                            "status": "satisfied",
                            "reason": "Each section now states its boundary.",
                            "evidence": ["PROBLEM_ANALYSIS.md:1"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

    engine.runner = revision_runner
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    current = db.workflow(workflow["id"])
    assert current
    await engine._execute_step_v3(current, current["steps"][0], workflow_run["id"])

    applied = db.one("SELECT * FROM step_revisions WHERE id=?", (revision["id"],))
    feedback = db.one(
        "SELECT * FROM checkpoint_feedback WHERE revision_id=?", (revision["id"],)
    )
    assert applied and applied["status"] == "applied"
    assert "output_hash_before" not in applied
    assert "output_hash_after" not in applied
    assert feedback and feedback["status"] == "satisfied"
    assert "after" in (root / "PROBLEM_ANALYSIS.md").read_text(encoding="utf-8")
    step_run = db.one(
        "SELECT id FROM step_runs WHERE workflow_id=? AND step_name=? ORDER BY created_at DESC LIMIT 1",
        (workflow["id"], step["skill_name"]),
    )
    assert step_run is not None
    gate_events = db.all(
        "SELECT payload FROM event_log WHERE step_run_id=? AND event_type='step_gate_passed' ORDER BY id",
        (step_run["id"],),
    )
    assert [json.loads(item["payload"])["gate"] for item in gate_events] == [
        "candidate_generation",
        "stage_permissions",
        "required_outputs",
        "stage_contract",
        "semantic_quality",
        "feedback",
        "atomic_commit",
    ]


@pytest.mark.asyncio
async def test_resolved_unapplied_checkpoint_is_consumed_after_restart() -> None:
    workflow = _workflow("checkpoint-recovery")
    step = workflow["steps"][0]
    db.execute(
        "UPDATE workflow_steps SET status=? WHERE id=?",
        (StepStatus.waiting_checkpoint, step["id"]),
    )
    checkpoint_id = db.execute(
        "INSERT INTO checkpoints(workflow_id,step_name,checkpoint_type,data,status,response,created_at,resolved_at) "
        "VALUES(?,?,'approve','{}','resolved',?, ?, ?)",
        (
            workflow["id"],
            step["skill_name"],
            json.dumps({"action": "approve", "data": {"recovered": True}}),
            now(),
            now(),
        ),
    )

    await engine._wait_checkpoint(workflow["id"], step, WorkflowControl())

    assert db.one("SELECT status FROM workflow_steps WHERE id=?", (step["id"],))["status"] == StepStatus.completed
    assert db.one("SELECT applied_at FROM checkpoints WHERE id=?", (checkpoint_id,))["applied_at"]


@pytest.mark.asyncio
async def test_restart_clears_the_safe_pause_marker(monkeypatch) -> None:
    workflow = _workflow("restart-clears-pause")
    db.execute(
        "UPDATE workflows SET status=?,pause_pending=1,pause_reason='user_requested' WHERE id=?",
        (WorkflowStatus.failed, workflow["id"]),
    )

    async def no_background_start(workflow_id: str, trigger: str = "start") -> None:
        assert workflow_id == workflow["id"]
        assert trigger == "restart"

    monkeypatch.setattr(engine, "start", no_background_start)
    await engine.restart(workflow["id"])

    restarted = db.workflow(workflow["id"])
    assert restarted is not None
    assert restarted["status"] == WorkflowStatus.pending
    assert restarted["pause_pending"] == 0
    assert restarted["pause_reason"] is None


@pytest.mark.asyncio
async def test_start_clears_orphaned_durable_pause_flag(monkeypatch) -> None:
    """Regression: a failed workflow left with an orphaned durable pause flag
    must be re-startable. Previously start() cleared only the in-memory
    control.pause_pending; if the user paused (DB pause_pending=1) then hit
    start within the escalation grace, the escalation early-returned WITHOUT
    writing pause_pending=0, so the flag stayed 1 forever. lifecycle.before_model
    then rejected every turn ("Workflow pause is pending before model") and the
    workflow could never leave the failed state. start() must clear the DURABLE
    flag too — this reproduces the exact 2026-07-27 incident (workflow stuck
    failed with pause_pending=1, pause_reason='user_requested')."""
    workflow = _workflow("start-clears-orphaned-pause")
    db.execute(
        "UPDATE workflows SET status=?,pause_pending=1,pause_reason='user_requested',"
        "current_step='comp-modeling' WHERE id=?",
        (WorkflowStatus.failed, workflow["id"]),
    )

    ran: dict[str, str] = {}

    async def fake_run(workflow_id: str) -> None:
        ran["id"] = workflow_id

    # start() also builds an execution revision (needs a configured API
    # connection) and launches the real _run task; neither is under test here.
    # The durable-flag clear happens BEFORE both, so stub them out to isolate it.
    import amodeling.services.execution_config as execution_config

    monkeypatch.setattr(
        execution_config, "create_execution_revision", lambda *a, **k: None
    )
    monkeypatch.setattr(engine, "_run", fake_run)
    await engine.start(workflow["id"], trigger="start")
    await asyncio.sleep(0)  # let the created _run task get scheduled once

    started = db.workflow(workflow["id"])
    assert started is not None
    assert started["pause_pending"] == 0
    assert started["pause_reason"] is None
    assert ran.get("id") == workflow["id"]


def test_downstream_invalidation_quarantines_committed_artifacts() -> None:
    workflow = _workflow("lineage")
    root = Path(workflow["workspace_dir"])
    db.execute(
        "UPDATE workflow_steps SET status=?,completed_at=? WHERE workflow_id=?",
        (StepStatus.completed, now(), workflow["id"]),
    )
    figure_step = next(
        step for step in workflow["steps"] if step["skill_name"] == "paper-figure"
    )
    asset = root / "figures" / "chart.svg"
    asset.write_text("<svg><text>result</text></svg>", encoding="utf-8")
    workflow_run = db.create_workflow_run(workflow["id"], status="completed")
    step_run = db.create_step_run(
        workflow_run["id"],
        "paper-figure",
        workflow_step_id=figure_step["id"],
        status="completed",
    )
    artifact = db.record_artifact_version(
        workflow["id"],
        "figures/chart.svg",
        "hash",
        workflow_run_id=workflow_run["id"],
        step_run_id=step_run["id"],
        state="committed",
    )

    engine._invalidate_from_order(
        workflow["id"], int(figure_step["step_order"]), "upstream_changed"
    )

    assert not asset.exists()
    assert db.one("SELECT state FROM artifact_versions WHERE id=?", (artifact["id"],))["state"] == "invalidated"
    refreshed = db.workflow(workflow["id"])
    assert refreshed
    assert refreshed["steps"][int(figure_step["step_order"]) - 2]["status"] == StepStatus.completed
    assert refreshed["steps"][int(figure_step["step_order"]) - 1]["status"] == StepStatus.pending
