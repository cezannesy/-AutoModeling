from __future__ import annotations

from pathlib import Path

import pytest

from amodeling.database import db
from amodeling.schemas import WorkflowCreate
from amodeling.services.execution_runtime import StepOverlay
from amodeling.services.policy import policy_for_step
from amodeling.services.recovery import workflow_recovery_status
from amodeling.services.skill_triggers import (
    SkillTriggerContext, triggered_skills, workflow_capabilities,
)
from amodeling.services.skill_catalog import compile_catalog
from amodeling.services.workflow_engine import (
    WorkflowStalledError,
    _release_snapshot,
    engine,
)


def test_source_build_snapshot_is_local_and_stable() -> None:
    snapshot = _release_snapshot()

    assert snapshot["coreVersion"] == "source"
    assert snapshot["skillCatalogId"] == "source-skills"


def test_workflow_create_rejects_cross_provider_runtime() -> None:
    with pytest.raises(ValueError, match="claude_sdk"):
        WorkflowCreate(
            template="comp_cumcm", title="invalid",
            provider_group="claude", agent_runtime="codex_sdk",
        )


def test_sparse_overlay_materializes_only_policy_visible_paths() -> None:
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="sparse overlay"))
    root = Path(workflow["workspace_dir"])
    visible = root / "user_data" / "problem.txt"
    invisible = root / "results" / "private-large.bin"
    visible.parent.mkdir(parents=True, exist_ok=True)
    invisible.parent.mkdir(parents=True, exist_ok=True)
    visible.write_text("problem", encoding="utf-8")
    invisible.write_bytes(b"x" * 1024)
    policy = policy_for_step("comp-prob-analysis", workflow["steps"][0]["output_files"])
    overlay = StepOverlay(root, "sparse-test", policy, workflow["id"])

    view = overlay.prepare()

    assert (view / "user_data" / "problem.txt").is_file()
    assert not (view / "results" / "private-large.bin").exists()


def test_sparse_overlay_refreshes_files_added_after_catalog_creation() -> None:
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="late upload"))
    root = Path(workflow["workspace_dir"])
    # Workflow creation initializes the catalog before this upload exists.
    uploaded = root / "user_data" / "late-problem.txt"
    uploaded.parent.mkdir(parents=True, exist_ok=True)
    uploaded.write_text("late problem statement", encoding="utf-8")
    policy = policy_for_step("comp-prob-analysis", workflow["steps"][0]["output_files"])

    view = StepOverlay(root, "late-upload-test", policy, workflow["id"]).prepare()

    assert (view / "user_data" / "late-problem.txt").read_text(encoding="utf-8") == (
        "late problem statement"
    )


def test_recovery_diagnostic_reports_pinned_versions_and_same_step_run() -> None:
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="recovery"))
    workflow_run = db.create_workflow_run(workflow["id"], status="paused")
    step_run = db.create_step_run(
        workflow_run["id"], workflow["steps"][0]["skill_name"],
        workflow_step_id=workflow["steps"][0]["id"], status="paused",
        overlay_dir=str(Path(workflow["workspace_dir"]) / ".mas" / "overlays" / "resume"),
    )
    db.execute(
        "UPDATE step_runs SET last_safe_point='model_completed',pending_action='resume_sdk_session' WHERE id=?",
        (step_run["id"],),
    )

    status = workflow_recovery_status(db.workflow(workflow["id"]) or workflow)

    assert status["step_run"]["id"] == step_run["id"]
    assert status["step_run"]["last_safe_point"] == "model_completed"
    assert status["skill_catalog"] == "source-skills"
    assert status["next_action"] == "resume_sdk_session"


def test_conditional_skills_use_deterministic_evidence() -> None:
    context = SkillTriggerContext(
        template="comp_stats",
        params={"output_format": "docx", "reference_template": "template.docx"},
        stage_handoff={"proof_obligations": ["convexity"], "experiment_matrix": [1]},
        artifact_schema={"training_metrics": {"loss": [1, 0.5]}},
        gate_results=({"severity": "P1"},), citations=(),
        processes=({"status": "running"},), domain_tags=frozenset({"wireless"}),
    )

    skills = set(triggered_skills(context))

    assert {
        "comp-stats-topic", "docx-template-map", "docx-format-check",
        "comm-lit-review", "proof-writer", "experiment-plan",
        "monitor-experiment", "training-check", "auto-review-loop",
    } <= skills


def test_conditional_capabilities_are_injected_only_at_their_actionable_step() -> None:
    workflow = engine.create(WorkflowCreate(
        template="comp_cumcm", title="scoped capabilities",
        params={"output_format": "docx", "reference_template": "template.docx"},
    ))
    analysis = workflow["steps"][0]
    code = next(step for step in workflow["steps"] if step["skill_name"] == "comp-code")
    paper = next(step for step in workflow["steps"] if step["skill_name"].endswith("-docx"))

    _, analysis_conditional = workflow_capabilities(workflow, analysis)
    _, code_conditional = workflow_capabilities(workflow, code)
    _, paper_conditional = workflow_capabilities(workflow, paper)

    assert "paper-write-docx" not in analysis_conditional
    assert "docx-template-map" not in code_conditional
    assert {"paper-write-docx", "docx-template-map"} <= set(paper_conditional)
    assert "auto-paper-improvement-loop" not in paper_conditional


def test_production_workflow_engine_has_no_legacy_runner_import() -> None:
    text = Path(__file__).parents[1].joinpath(
        "amodeling", "services", "workflow_engine.py"
    ).read_text(encoding="utf-8")
    active = text[text.index("async def _execute_step_v3") :]
    assert "from .agent import run_skill" not in active
    assert "from .orchestrator" not in active


def test_core_package_excludes_legacy_runner_modules() -> None:
    root = Path(__file__).parents[3]
    text = (root / "apps" / "desktop" / "package.json").read_text(encoding="utf-8")
    assert "services/agent.py" not in text
    assert "services/orchestrator.py" not in text
    assert "services/improvement.py" not in text


def test_legacy_runner_sources_are_deleted() -> None:
    services = Path(__file__).parents[1] / "amodeling" / "services"
    for name in ("agent.py", "orchestrator.py", "improvement.py"):
        assert not (services / name).exists()


@pytest.mark.asyncio
async def test_stalled_agent_is_recoverable_and_not_marked_failed(seeded_user_connection: str) -> None:
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="stalled"))

    async def stalled_runner(_workflow: dict, _step: dict) -> None:
        raise WorkflowStalledError("no productive activity")

    previous = engine.runner
    engine.runner = stalled_runner
    try:
        await engine.start(workflow["id"])
        await engine.tasks[workflow["id"]]
    finally:
        engine.runner = previous

    current = db.workflow(workflow["id"])
    assert current and current["status"] == "stalled"
    assert current["steps"][0]["status"] == "stalled"
    diagnostic = workflow_recovery_status(current)
    assert diagnostic["safe_to_resume"] is True


def test_compiled_catalog_is_self_contained(tmp_path: Path) -> None:
    catalog = compile_catalog(tmp_path / "catalog")

    assert "audit_classification" not in catalog
    assert {"openai", "claude"} == set(catalog["providers"])
    assert catalog["provenance"]["catalog_origin"] == "mas_clean_room"
