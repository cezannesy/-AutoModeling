from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse

from ..database import db
from ..schemas import CheckpointResponse, WorkflowCreate
from ..services.project_archive import (
    ArchiveError,
    ArchiveLimitError,
    build_batch_archive,
    build_project_archive,
    import_project,
    remove_temp_file,
)
from ..services.workflow_engine import engine
from ..services.recovery import workflow_recovery_status
from ..templates import COMPETITIONS, serialize_template


router = APIRouter(prefix="/api", tags=["workflows"])


def _workflow_or_404(workflow_id: str) -> dict:
    workflow = db.workflow(workflow_id)
    if not workflow:
        raise HTTPException(404, "Workflow not found")
    return workflow


@router.get("/templates")
def templates() -> dict:
    return {"templates": [serialize_template(item) for item in COMPETITIONS.values()]}


@router.get("/workflows")
def list_workflows() -> dict:
    rows = db.all("SELECT * FROM workflows ORDER BY created_at DESC")
    workflows = [db.workflow(row["id"]) for row in rows]
    return {"workflows": [row for row in workflows if row is not None]}


@router.post("/workflows", status_code=201)
def create_workflow(body: WorkflowCreate) -> dict:
    try:
        return engine.create(body)
    except KeyError:
        raise HTTPException(400, "Unknown competition template") from None


@router.get("/workflows/{workflow_id}")
def get_workflow(workflow_id: str) -> dict:
    return _workflow_or_404(workflow_id)


@router.get("/workflows/{workflow_id}/recovery")
def workflow_recovery(workflow_id: str) -> dict:
    return workflow_recovery_status(_workflow_or_404(workflow_id))


@router.get("/v2/workflows/{workflow_id}/view")
def workflow_view(workflow_id: str) -> dict:
    """Return only the state required to render an interactive first frame."""
    workflow = _workflow_or_404(workflow_id)
    checkpoint = db.one(
        "SELECT id,step_name,checkpoint_type,data,created_at FROM checkpoints "
        "WHERE workflow_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
        (workflow_id,),
    )
    if checkpoint:
        checkpoint["data"] = json.loads(checkpoint.get("data") or "{}")
    counts = db.one(
        """SELECT
             (SELECT COUNT(*) FROM agent_sessions WHERE workflow_id=?) AS agent_sessions,
             ((SELECT COUNT(*) FROM agent_sessions WHERE workflow_id=? AND state IN ('created','running')) +
              (SELECT COUNT(*) FROM subagent_runs WHERE workflow_id=? AND status='running')) AS running_agents,
             (SELECT COUNT(*) FROM quality_issues WHERE workflow_id=? AND status='open') AS open_quality,
             (SELECT COUNT(*) FROM citation_records WHERE workflow_id=? AND status NOT IN ('verified','deleted')) AS unresolved_citations,
             (SELECT COUNT(*) FROM artifact_current WHERE workflow_id=?) AS artifacts
        """,
        (workflow_id, workflow_id, workflow_id, workflow_id, workflow_id, workflow_id),
    ) or {}
    activity = db.one(
        """SELECT MAX(value) AS last_activity_at FROM (
             SELECT MAX(created_at) AS value FROM workflow_logs WHERE workflow_id=?
             UNION ALL SELECT MAX(updated_at) FROM step_runs WHERE workflow_id=?
             UNION ALL SELECT MAX(updated_at) FROM workflows WHERE id=?
        )""",
        (workflow_id, workflow_id, workflow_id),
    ) or {}
    execution = db.one(
        """SELECT r.id AS workflow_run_id,r.execution_config_revision_id,c.revision,
                  c.provider_group,c.step_agent_bindings,c.created_at
           FROM workflow_runs r LEFT JOIN execution_config_revisions c
             ON c.id=r.execution_config_revision_id
           WHERE r.workflow_id=? ORDER BY r.attempt DESC LIMIT 1""",
        (workflow_id,),
    )
    if execution and execution.get("step_agent_bindings"):
        execution["step_agent_bindings"] = json.loads(execution["step_agent_bindings"])
    return {
        "workflow": workflow,
        "checkpoint": checkpoint,
        "counts": counts,
        "last_activity_at": activity.get("last_activity_at") or workflow.get("updated_at"),
        "execution_config": execution,
    }


@router.delete("/workflows/{workflow_id}")
async def delete_workflow(workflow_id: str) -> dict:
    workflow = _workflow_or_404(workflow_id)
    await engine.stop(workflow_id)
    # Terminate detached background jobs and drop their state before removing the
    # workflow, so no orphaned job keeps running after the workflow is gone.
    from ..services.python_jobs import stop_workflow_jobs, jobs_dir_for_workflow

    stop_workflow_jobs(workflow_id)
    db.execute("DELETE FROM workflows WHERE id=?", (workflow_id,))
    workspace = Path(workflow["workspace_dir"])
    if workspace.exists():
        shutil.rmtree(workspace, ignore_errors=True)
    jobs_dir = jobs_dir_for_workflow(workflow_id)
    if jobs_dir.exists():
        shutil.rmtree(jobs_dir, ignore_errors=True)
    return {"ok": True}


@router.post("/workflows/{workflow_id}/start")
async def start_workflow(workflow_id: str) -> dict:
    _workflow_or_404(workflow_id)
    try:
        await engine.start(workflow_id)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "status": "running"}


@router.post("/workflows/{workflow_id}/pause")
async def pause_workflow(workflow_id: str) -> dict:
    _workflow_or_404(workflow_id)
    await engine.pause(workflow_id)
    workflow = _workflow_or_404(workflow_id)
    return {
        "ok": True,
        "status": workflow["status"],
        "pause_pending": bool(workflow.get("pause_pending")),
    }


@router.post("/workflows/{workflow_id}/resume")
async def resume_workflow(workflow_id: str) -> dict:
    _workflow_or_404(workflow_id)
    await engine.resume(workflow_id)
    return {"ok": True, "status": "running"}


@router.post("/workflows/{workflow_id}/restart")
async def restart_workflow(workflow_id: str) -> dict:
    _workflow_or_404(workflow_id)
    await engine.restart(workflow_id)
    return {"ok": True, "status": "running"}


@router.post("/workflows/{workflow_id}/steps/{skill_name}/rerun")
async def rerun_step(workflow_id: str, skill_name: str) -> dict:
    _workflow_or_404(workflow_id)
    try:
        await engine.rerun_step(workflow_id, skill_name)
    except KeyError:
        raise HTTPException(404, "Workflow step not found") from None
    return {"ok": True}


@router.get("/workflows/{workflow_id}/logs")
def workflow_logs(
    workflow_id: str,
    limit: int = Query(500, ge=1, le=5000),
    order: Literal["asc", "desc"] = Query("asc"),
    before_id: int | None = Query(None, ge=1),
    after_id: int | None = Query(None, ge=0),
    after: int | None = Query(None, ge=0, deprecated=True),
) -> dict:
    _workflow_or_404(workflow_id)
    clauses = ["workflow_id=?"]
    params: list[object] = [workflow_id]

    # ``after`` was the original cursor. Keep it while adding a named two-way cursor.
    lower_bound = max(value for value in (after, after_id, 0) if value is not None)
    if lower_bound:
        clauses.append("id>?")
        params.append(lower_bound)
    if before_id is not None:
        clauses.append("id<?")
        params.append(before_id)

    params.append(limit)
    rows = db.all(
        f"SELECT * FROM workflow_logs WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?",
        tuple(params),
    )
    if order == "asc":
        rows.reverse()
    return {
        "logs": rows,
        "order": order,
        "before_id": min((row["id"] for row in rows), default=None),
        "after_id": max((row["id"] for row in rows), default=None),
    }


@router.get("/workflows/{workflow_id}/checkpoints/current")
def current_checkpoint(workflow_id: str) -> dict:
    _workflow_or_404(workflow_id)
    row = db.one(
        "SELECT * FROM checkpoints WHERE workflow_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
        (workflow_id,),
    )
    if not row:
        return {"checkpoint": None}
    row["data"] = json.loads(row["data"] or "{}")
    return {"checkpoint": row}


@router.post("/workflows/{workflow_id}/checkpoints/resolve")
@router.post("/workflows/{workflow_id}/checkpoint")
async def resolve_checkpoint(workflow_id: str, body: CheckpointResponse) -> dict:
    _workflow_or_404(workflow_id)
    try:
        await engine.resolve_checkpoint(workflow_id, body.action, body.data)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


@router.get("/workflows/{workflow_id}/export")
@router.get("/workflows/{workflow_id}/artifacts/export")
def export_workflow(workflow_id: str, background_tasks: BackgroundTasks) -> FileResponse:
    workflow = _workflow_or_404(workflow_id)
    try:
        archive = build_project_archive(workflow)
    except ArchiveError as exc:
        raise HTTPException(409, str(exc)) from exc
    background_tasks.add_task(remove_temp_file, archive)
    return FileResponse(archive, filename=f"{workflow_id}.zip", media_type="application/zip")


@router.post("/workflows/export-batch")
def export_batch(payload: dict, background_tasks: BackgroundTasks) -> FileResponse:
    ids = payload.get("ids") or []
    if not isinstance(ids, list) or len(ids) > 100:
        raise HTTPException(400, "ids must be an array containing at most 100 workflow IDs")
    normalized_ids = [str(workflow_id) for workflow_id in ids]
    if len(set(normalized_ids)) != len(normalized_ids):
        raise HTTPException(400, "ids must not contain duplicate workflow IDs")
    workflows = [_workflow_or_404(workflow_id) for workflow_id in normalized_ids]
    try:
        archive = build_batch_archive(workflows)
    except ArchiveError as exc:
        raise HTTPException(409, str(exc)) from exc
    background_tasks.add_task(remove_temp_file, archive)
    return FileResponse(archive, filename="workflows.zip", media_type="application/zip")


@router.post("/workflows/import", status_code=201)
async def import_workflow(file: UploadFile = File(...)) -> dict:
    try:
        return await import_project(file)
    except ArchiveLimitError as exc:
        raise HTTPException(413, str(exc)) from exc
    except (ArchiveError, KeyError, ValueError, TypeError) as exc:
        raise HTTPException(400, f"Invalid project archive: {exc}") from exc
