from __future__ import annotations

import json
from pathlib import Path

import pytest

from amodeling.database import db, now
from amodeling.schemas import WorkflowCreate
from amodeling.services.workflow_engine import (
    AUTO_COMPILE_REPAIR_ACTION,
    engine,
)


def _pdf_template_workflow() -> dict:
    # The PDF/LaTeX line contains comp-paper-zh -> comp-compile-zh, which is the
    # writer/compile pair the autonomous repair loop drives.
    return engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title="自动编译修复样例",
            params={"skip_improvement_loop": True, "validation_mode": "fast"},
        )
    )


def _compile_step(workflow: dict) -> dict:
    return next(s for s in workflow["steps"] if s["skill_name"] == "comp-compile-zh")


def test_writer_skill_mapping_and_pending_predicate(seeded_user_connection):
    workflow = _pdf_template_workflow()
    writer = engine._writer_skill_for_compile(workflow, "comp-compile-zh")
    assert writer == "comp-paper-zh"
    # No repair open yet.
    assert engine._compile_repair_pending_for(workflow["id"], "comp-paper-zh") is False


def test_findings_prefers_report_over_raw_error(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "COMPILE_REPORT.md").write_text(
        "# 编译排版审查失败\n\n## 字体审计\n\n| 用途 | 字体 |\n| --- | --- |\n"
        "- 发现 1 处横向溢出超过 10pt，最大 73.10pt\n"
        "- 第 7 页存在贴近或超出纸张边界的文字对象\n",
        encoding="utf-8",
    )
    findings = engine._compile_findings_text(tmp_path, "raw error fallback")
    assert "横向溢出" in findings
    assert "第 7 页" in findings
    # The boilerplate font-audit table row must be dropped.
    assert "用途" not in findings
    # Falls back to the raw error when no report exists.
    assert engine._compile_findings_text(tmp_path / "nope", "raw fallback") == "raw fallback"


@pytest.mark.asyncio
async def test_trigger_creates_revision_and_rearms_steps(seeded_user_connection):
    workflow = _pdf_template_workflow()
    compile_step = _compile_step(workflow)
    view = Path(workflow["workspace_dir"])
    (view / "paper").mkdir(parents=True, exist_ok=True)
    (view / "paper" / "COMPILE_REPORT.md").write_text(
        "# 编译排版审查失败\n- 发现 1 处横向溢出超过 10pt，最大 73.10pt\n",
        encoding="utf-8",
    )

    await engine._trigger_compile_repair(
        workflow, workflow["id"], "comp-paper-zh", compile_step, view, "LaTeX 排版合规检查失败",
    )

    # A pending auto-repair revision now targets the writer, carrying the findings.
    rev = db.one(
        "SELECT * FROM step_revisions WHERE workflow_id=? AND step_name=? AND action=?",
        (workflow["id"], "comp-paper-zh", AUTO_COMPILE_REPAIR_ACTION),
    )
    assert rev is not None
    assert rev["status"] == "pending"
    assert "横向溢出" in rev["feedback"]
    assert engine._compile_repair_pending_for(workflow["id"], "comp-paper-zh") is True

    # Both the writer and the compile step are re-armed to pending; workflow runs.
    steps = {
        row["skill_name"]: row["status"]
        for row in db.all(
            "SELECT skill_name,status FROM workflow_steps WHERE workflow_id=?",
            (workflow["id"],),
        )
    }
    assert steps["comp-paper-zh"] == "pending"
    assert steps["comp-compile-zh"] == "pending"
    wf = db.workflow(workflow["id"])
    assert wf["status"] == "running"


@pytest.mark.asyncio
async def test_repeated_findings_supersede_and_increment_round(seeded_user_connection):
    workflow = _pdf_template_workflow()
    compile_step = _compile_step(workflow)
    view = Path(workflow["workspace_dir"])
    (view / "paper").mkdir(parents=True, exist_ok=True)
    same = "# 编译排版审查失败\n- 发现 1 处横向溢出超过 10pt，最大 73.10pt\n"
    (view / "paper" / "COMPILE_REPORT.md").write_text(same, encoding="utf-8")

    await engine._trigger_compile_repair(
        workflow, workflow["id"], "comp-paper-zh", compile_step, view, "err",
    )
    await engine._trigger_compile_repair(
        workflow, workflow["id"], "comp-paper-zh", compile_step, view, "err",
    )

    revs = db.all(
        "SELECT revision_no,status FROM step_revisions WHERE workflow_id=? AND step_name=? AND action=? "
        "ORDER BY revision_no",
        (workflow["id"], "comp-paper-zh", AUTO_COMPILE_REPAIR_ACTION),
    )
    # Two rounds recorded; only the newest stays open, the earlier is superseded.
    assert [r["revision_no"] for r in revs] == [1, 2]
    assert revs[0]["status"] == "superseded"
    assert revs[1]["status"] == "pending"
    # Exactly one open repair revision at any time.
    open_count = sum(1 for r in revs if r["status"] in {"pending", "running"})
    assert open_count == 1

    # A stuck loop (identical findings) is journaled as a warning but never stops.
    warned = db.all(
        "SELECT message FROM workflow_logs WHERE workflow_id=? AND level='warning'",
        (workflow["id"],),
    )
    assert any("停滞" in row["message"] for row in warned)


@pytest.mark.asyncio
async def test_driver_loops_writer_then_compile_until_pass_without_pausing(
    seeded_user_connection, monkeypatch
):
    """End-to-end driver proof: a failing compile re-runs the writer and re-compiles
    autonomously (no human pause), and the loop closes once compile accepts."""
    workflow = _pdf_template_workflow()
    workflow_id = workflow["id"]
    view = Path(workflow["workspace_dir"])
    (view / "paper").mkdir(parents=True, exist_ok=True)

    # Start every step completed except the writer/compile pair, so the driver
    # begins at comp-paper-zh and we exercise exactly the repair loop.
    for row in db.all(
        "SELECT id,skill_name FROM workflow_steps WHERE workflow_id=?", (workflow_id,)
    ):
        if row["skill_name"] not in {"comp-paper-zh", "comp-compile-zh"}:
            db.execute(
                "UPDATE workflow_steps SET status='completed',completed_at=? WHERE id=?",
                ("2020-01-01T00:00:00", row["id"]),
            )

    calls = {"comp-paper-zh": 0, "comp-compile-zh": 0}

    async def fake_execute_step(self, wf, step, run_id):
        skill = step["skill_name"]
        calls[skill] += 1
        db.execute(
            "UPDATE workflow_steps SET status='running',started_at=? WHERE id=?",
            (now(), step["id"]),
        )
        if skill == "comp-compile-zh" and calls[skill] == 1:
            # First compile fails on a content finding -> hand back to the writer.
            (view / "paper" / "COMPILE_REPORT.md").write_text(
                "# 编译排版审查失败\n- 发现 1 处横向溢出超过 10pt，最大 73.10pt\n",
                encoding="utf-8",
            )
            await self._trigger_compile_repair(
                wf, workflow_id, "comp-paper-zh", step, view, "LaTeX 排版合规检查失败",
            )
            return
        if skill == "comp-compile-zh":
            # Second compile accepts the repaired document -> close the revision.
            db.execute(
                "UPDATE step_revisions SET status='applied',applied_at=? "
                "WHERE workflow_id=? AND step_name=? AND action=? AND status IN ('pending','running')",
                (now(), workflow_id, "comp-paper-zh", AUTO_COMPILE_REPAIR_ACTION),
            )
        # Writer runs (or compile succeeds): leave the step 'running' so the driver
        # applies its normal completion/checkpoint decision.

    monkeypatch.setattr(type(engine), "_execute_step", fake_execute_step)

    await engine.start(workflow_id)
    completed = await wait_for(workflow_id, lambda item: item["status"] == "completed", timeout=15)

    # The writer ran twice (initial + one repair), compile ran twice (fail + pass).
    assert calls == {"comp-paper-zh": 2, "comp-compile-zh": 2}
    # The workflow completed autonomously — it never entered a paused/business hold.
    assert completed["status"] == "completed"
    assert all(s["status"] == "completed" for s in completed["steps"])
    # No pause event was published, and the repair revision is closed.
    open_repair = db.one(
        "SELECT 1 FROM step_revisions WHERE workflow_id=? AND action=? AND status IN ('pending','running')",
        (workflow_id, AUTO_COMPILE_REPAIR_ACTION),
    )
    assert open_repair is None


@pytest.mark.asyncio
async def test_writer_checkpoint_is_suppressed_while_repair_is_active(
    seeded_user_connection, monkeypatch
):
    """With checkpoints ON, a writer re-run under an active compile-repair must NOT
    create a fresh approval checkpoint — otherwise the loop could never close."""
    workflow = _pdf_template_workflow()
    workflow_id = workflow["id"]

    # Only the writer is left to run; compile already marked done for this probe.
    for row in db.all(
        "SELECT id,skill_name FROM workflow_steps WHERE workflow_id=?", (workflow_id,)
    ):
        if row["skill_name"] != "comp-paper-zh":
            db.execute(
                "UPDATE workflow_steps SET status='completed',completed_at=? WHERE id=?",
                ("2020-01-01T00:00:00", row["id"]),
            )
    db.execute("UPDATE workflows SET enable_checkpoints=1 WHERE id=?", (workflow_id,))

    # Pre-arm an open compile-repair revision for the writer.
    db.execute(
        "INSERT INTO step_revisions(id,workflow_id,step_name,checkpoint_id,revision_no,action,feedback,status,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        ("revision_probe", workflow_id, "comp-paper-zh", None, 1,
         AUTO_COMPILE_REPAIR_ACTION, "- findings", "pending", now()),
    )

    async def fake_execute_step(self, wf, step, run_id):
        db.execute(
            "UPDATE workflow_steps SET status='running',started_at=? WHERE id=?",
            (now(), step["id"]),
        )  # writer "ran"; leave running for the driver's completion decision

    monkeypatch.setattr(type(engine), "_execute_step", fake_execute_step)

    await engine.start(workflow_id)
    done = await wait_for(workflow_id, lambda item: item["status"] == "completed", timeout=10)

    writer = next(s for s in done["steps"] if s["skill_name"] == "comp-paper-zh")
    # Suppressed: the writer completed straight through, never parked on approval.
    assert writer["status"] == "completed"
    assert not db.one(
        "SELECT 1 FROM checkpoints WHERE workflow_id=? AND status='pending'", (workflow_id,)
    )


@pytest.mark.asyncio
async def test_post_gate_review_is_noop_for_manifestless_system_steps(seeded_user_connection):
    """A deterministic system-policy step (comp-compile-*, docx-*) has no skill
    manifest and no SDK reviewers. Post-gate review must return a no-op, not crash
    with 'unknown Skill' — that KeyError previously deadlocked the compile step the
    moment it first passed the earlier delivery/semantic gates."""
    from amodeling.services.sdk_runtime import run_post_gate_subagents, runtime_enabled

    workflow = _pdf_template_workflow()
    wf = db.workflow(workflow["id"])
    # The guard only matters when the SDK runtime is active; otherwise the very
    # first early-return fires and the test proves nothing.
    assert runtime_enabled(wf) is True
    for skill in ("comp-compile-zh", "docx-export", "docx-format-check"):
        step = {"skill_name": skill, "run_id": "srun_probe", "output_files": ["paper/main.pdf"]}
        result = await run_post_gate_subagents(wf, step)
        assert result == {"ran": False, "repaired": False, "issue_count": 0}


@pytest.mark.asyncio
async def test_supervisor_auto_resumes_recoverable_but_not_terminal(seeded_user_connection):
    """The auto-resume supervisor must resume a recoverable pause/stall (business
    gate, agent stall) but NEVER a terminal reason (billing / user-requested) or a
    workflow with a pending human checkpoint. This is what makes an unattended run
    continue past a transient stall within one watchdog tick."""
    from amodeling.services.workflow_engine import WorkflowStatus

    engine._auto_resume_counts.clear()
    engine._auto_resume_marks.clear()
    resumed: list[str] = []

    async def fake_resume(workflow_id: str) -> None:
        resumed.append(workflow_id)

    # recoverable: agent stall
    stalled = _pdf_template_workflow()
    db.execute(
        "UPDATE workflows SET status=?,pause_reason=? WHERE id=?",
        (WorkflowStatus.stalled, "agent_stalled", stalled["id"]),
    )
    # recoverable: business gate
    gated = _pdf_template_workflow()
    db.execute(
        "UPDATE workflows SET status=?,pause_reason=? WHERE id=?",
        (WorkflowStatus.paused, "business_gate:required_outputs", gated["id"]),
    )
    # terminal: user-requested
    user_paused = _pdf_template_workflow()
    db.execute(
        "UPDATE workflows SET status=?,pause_reason=? WHERE id=?",
        (WorkflowStatus.paused, "user_requested", user_paused["id"]),
    )

    ids = [stalled["id"], gated["id"], user_paused["id"]]
    workflows = [db.workflow(i) for i in ids]

    import types

    engine.resume = types.MethodType(lambda self, wid: fake_resume(wid), engine)  # type: ignore
    try:
        await engine._auto_resume_recoverable(workflows)
    finally:
        del engine.resume  # restore the class method

    assert stalled["id"] in resumed
    assert gated["id"] in resumed
    assert user_paused["id"] not in resumed


@pytest.mark.asyncio
async def test_supervisor_parks_after_max_auto_resumes(seeded_user_connection):
    """A hard-dead stall (no progress) must stop being auto-resumed after
    MAX_AUTO_RESUMES and park with a loud warning — per the user's 'N then
    pause+alert' choice — instead of looping forever."""
    from amodeling.services.workflow_engine import MAX_AUTO_RESUMES, WorkflowStatus

    engine._auto_resume_counts.clear()
    engine._auto_resume_marks.clear()
    resumed: list[str] = []

    async def fake_resume(workflow_id: str) -> None:
        resumed.append(workflow_id)

    wf = _pdf_template_workflow()
    db.execute(
        "UPDATE workflows SET status=?,pause_reason=? WHERE id=?",
        (WorkflowStatus.stalled, "agent_stalled", wf["id"]),
    )

    import types

    engine.resume = types.MethodType(lambda self, wid: fake_resume(wid), engine)  # type: ignore
    try:
        # Same no-progress fingerprint every pass → count climbs, then caps.
        for _ in range(MAX_AUTO_RESUMES + 3):
            await engine._auto_resume_recoverable([db.workflow(wf["id"])])
    finally:
        del engine.resume

    # Resumed at most MAX_AUTO_RESUMES times, then parked.
    assert len(resumed) == MAX_AUTO_RESUMES
    parked = db.all(
        "SELECT message FROM workflow_logs WHERE workflow_id=? AND level='warning'",
        (wf["id"],),
    )
    assert any("保持暂停" in row["message"] for row in parked)


# wait_for lives in test_workflow; reuse it without duplication.
from tests.test_workflow import wait_for  # noqa: E402
