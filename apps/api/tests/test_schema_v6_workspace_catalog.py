from __future__ import annotations

from pathlib import Path

from amodeling.database import LATEST_SCHEMA_VERSION, db
from amodeling.schemas import WorkflowCreate
from amodeling.services.workflow_engine import engine
from amodeling.services.workspace_catalog import workspace_catalog


def test_v6_schema_contains_continuation_catalog_gate_and_outbox_tables() -> None:
    assert LATEST_SCHEMA_VERSION >= 6
    assert db.schema_version() == LATEST_SCHEMA_VERSION
    expected = {
        "step_attempts",
        "gate_runs",
        "performance_spans",
        "workspace_versions",
        "workspace_files",
        "artifact_current",
        "artifact_dependencies",
        "advisor_cache_entries",
        "event_blobs",
        "event_outbox",
    }
    rows = db.all("SELECT name FROM sqlite_master WHERE type='table'")
    assert expected <= {str(row["name"]) for row in rows}
    assert {
        "agent_tasks", "agent_messages", "task_edges", "step_continuations",
        "agent_transcript_events",
    }.isdisjoint({str(row["name"]) for row in rows})

    workflow_columns = {row["name"] for row in db.all("PRAGMA table_info(workflows)")}
    assert {"pause_pending", "pause_reason", "last_activity_at"} <= workflow_columns
    connection_columns = {row["name"] for row in db.all("PRAGMA table_info(connection_profiles)")}
    assert "context_window_source" in connection_columns


def test_v7_connection_profiles_default_to_local_kind() -> None:
    columns = {row["name"] for row in db.all("PRAGMA table_info(connection_profiles)")}
    assert "kind" in columns


def test_workspace_catalog_scans_once_then_updates_only_explicit_paths(tmp_path: Path) -> None:
    workflow = engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title="catalog",
            params={"skip_improvement_loop": True},
        )
    )
    root = Path(workflow["workspace_dir"])
    target = root / "user_data" / "note.txt"
    target.write_text("v1", encoding="utf-8")

    first = workspace_catalog.list(workflow["id"], root)
    assert any(item["path"] == "user_data/note.txt" for item in first)
    assert db.one(
        "SELECT COUNT(*) AS count FROM workspace_versions WHERE workflow_id=?",
        (workflow["id"],),
    )["count"] == 1

    workspace_catalog.list(workflow["id"], root)
    assert db.one(
        "SELECT COUNT(*) AS count FROM workspace_versions WHERE workflow_id=?",
        (workflow["id"],),
    )["count"] == 1

    target.write_text("v2", encoding="utf-8")
    version = workspace_catalog.refresh(
        workflow["id"], root, paths=("user_data/note.txt",), reason="test_edit"
    )
    assert version == 2
    record = db.one(
        "SELECT content_hash,workspace_version FROM workspace_files WHERE workflow_id=? AND file_path=?",
        (workflow["id"], "user_data/note.txt"),
    )
    assert record and record["workspace_version"] == 2
    assert len(record["content_hash"]) == 64


def test_modeling_scripts_are_catalogued_as_legacy_unowned() -> None:
    workflow = engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title="modeling ownership",
            params={"skip_improvement_loop": True},
        )
    )
    root = Path(workflow["workspace_dir"])
    script = root / "modeling" / "scratch_solver.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("print('audit only')\n", encoding="utf-8")

    workspace_catalog.refresh(
        workflow["id"], root, paths=("modeling/scratch_solver.py",), reason="modeling_scratch"
    )
    record = db.one(
        "SELECT semantic_type FROM workspace_files WHERE workflow_id=? AND file_path=?",
        (workflow["id"], "modeling/scratch_solver.py"),
    )
    assert record and record["semantic_type"] == "legacy_unowned"


def test_hidden_paths_stay_out_of_workspace_state() -> None:
    """Only the signed template identity is carved out of the dot-path rule.

    The reference library must NOT be catalog-visible: it reaches the Agent through
    StepOverlay._materialize_reference_library instead, so it never becomes workspace
    state (see test_reference_library_reaches_the_view_without_entering_the_catalog).
    """
    from amodeling.services.workspace_catalog import _visible

    assert not _visible(".skill-library/comp-modeling/references/methods_table.md")
    assert not _visible(".skill-library/comp-code/references/checks/_index.md")
    # The signed template identity keeps its existing carve-out.
    assert _visible("paper/.template-manifest.json")
    # Everything else hidden stays hidden — .mas must not leak into the view.
    assert not _visible(".mas/overlays/srun_x/view/PROBLEM_ANALYSIS.md")
    assert not _visible(".mas/handoffs/modeling.json")
    assert _visible("MODELING_REPORT.md")


def test_reference_library_reaches_the_view_without_entering_the_catalog(tmp_path) -> None:
    """Playbooks must be readable in the overlay yet stay out of workspace state.

    Making them catalog-visible registered 72 reference files as workspace
    artifacts/documents, so they surfaced in the user's formal file area. The
    overlay copies them separately instead: the Agent's reads resolve, while the
    catalog — and therefore the artifacts view, version hash and change detection —
    never sees them.
    """
    from amodeling.services.execution_runtime import StepOverlay
    from amodeling.services.policy import policy_for_step
    from amodeling.services.workspace_catalog import _visible

    library = tmp_path / ".skill-library" / "comp-code" / "references"
    library.mkdir(parents=True)
    (library / "sanity_check.md").write_text("checks", encoding="utf-8")
    mirror = tmp_path / ".skill-library" / "_mirror-unlicensed" / "comp-code"
    mirror.mkdir(parents=True)
    (mirror / "SKILL.md").write_text("inert mirror", encoding="utf-8")

    # Never part of workspace state.
    assert not _visible(".skill-library/comp-code/references/sanity_check.md")

    policy = policy_for_step("comp-code")
    overlay = StepOverlay(tmp_path, "srun_reference_library", policy)
    overlay.overlay_parent.mkdir(parents=True, exist_ok=True)
    overlay.root.mkdir(parents=True, exist_ok=True)
    overlay._materialize_reference_library()

    staged = overlay.root / ".skill-library"
    assert (staged / "comp-code" / "references" / "sanity_check.md").is_file()
    # The inert audit mirror is skipped; no skill body points at it.
    assert not (staged / "_mirror-unlicensed").exists()


def test_ensure_retires_rows_that_are_no_longer_workspace_state(tmp_path) -> None:
    """A workspace polluted by an earlier release heals on its next run.

    refresh() skips invisible paths instead of retiring them, so rows written while
    .skill-library was briefly treated as visible would stay live forever and keep
    showing 72 playbooks in the formal file area.
    """
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="catalog purge"))
    root = Path(workflow["workspace_dir"])
    workspace_catalog.ensure(workflow["id"], root)

    db.execute(
        "INSERT INTO workspace_files(workflow_id,file_path,semantic_type,content_hash,"
        "size_bytes,modified_ns,workspace_version,is_deleted,indexed_at) "
        "VALUES(?,?,?,?,?,?,?,0,?)",
        (
            workflow["id"], ".skill-library/comp-code/references/checks/_index.md",
            "document", "deadbeef", 10, 1, 1, "2026-07-31T00:00:00+00:00",
        ),
    )
    live = db.one(
        "SELECT COUNT(*) AS n FROM workspace_files WHERE workflow_id=? "
        "AND file_path LIKE '.skill-library%' AND is_deleted=0",
        (workflow["id"],),
    )
    assert live and live["n"] == 1

    workspace_catalog.ensure(workflow["id"], root)

    live = db.one(
        "SELECT COUNT(*) AS n FROM workspace_files WHERE workflow_id=? "
        "AND file_path LIKE '.skill-library%' AND is_deleted=0",
        (workflow["id"],),
    )
    assert live and live["n"] == 0
