from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..database import db


def workflow_recovery_status(workflow: dict[str, Any]) -> dict[str, Any]:
    step_run = db.one(
        "SELECT * FROM step_runs WHERE workflow_id=? "
        "ORDER BY created_at DESC LIMIT 1",
        (workflow["id"],),
    )
    if not step_run:
        return {
            "workflow_id": workflow["id"],
            "safe_to_resume": workflow["status"] in {"pending", "paused"},
            "next_action": "start" if workflow["status"] == "pending" else "resume",
            "step_run": None,
        }
    session = db.one(
        "SELECT id,runtime_type,sdk_session_id,state,event_cursor,resume_count,updated_at "
        "FROM agent_sessions WHERE step_run_id=? AND is_root=1 "
        "ORDER BY created_at DESC LIMIT 1",
        (step_run["id"],),
    )
    unfinished_tools = db.all(
        "SELECT id,tool_name,status,started_at FROM tool_executions "
        "WHERE step_run_id=? AND status NOT IN ('completed','failed') ORDER BY started_at",
        (step_run["id"],),
    )
    workspace = Path(workflow["workspace_dir"])
    commit_path = workspace / ".mas" / "commits" / str(step_run["id"]) / "journal.json"
    journal: dict[str, Any] | None = None
    if commit_path.is_file():
        try:
            value = json.loads(commit_path.read_text(encoding="utf-8"))
            journal = value if isinstance(value, dict) else {"state": "invalid"}
        except (OSError, json.JSONDecodeError):
            journal = {"state": "invalid"}
    overlay = Path(str(step_run.get("overlay_dir") or "")) / "view"
    safe = (
        str(step_run.get("status")) in {"paused", "interrupted", "waiting_checkpoint", "stalled"}
        and not unfinished_tools
        and (journal is None or journal.get("phase") in {"prepared", "applied", "committed"})
    )
    return {
        "workflow_id": workflow["id"],
        "runtime": workflow.get("runtime_snapshot") or {},
        "skill_catalog": workflow.get("skill_catalog_id") or "source-skills",
        "step_run": {
            "id": step_run["id"],
            "status": step_run["status"],
            "last_safe_point": step_run.get("last_safe_point"),
            "last_safe_event_id": step_run.get("last_safe_event_id"),
            "resume_count": step_run.get("resume_count"),
            "pending_action": step_run.get("pending_action"),
            "authoritative_receipt_id": step_run.get("authoritative_receipt_id"),
        },
        "sdk_session": session,
        "overlay": {"path": str(overlay), "present": overlay.is_dir()},
        "unfinished_tools": unfinished_tools,
        "commit_journal": journal,
        "safe_to_resume": safe,
        "next_action": step_run.get("pending_action") or ("resume" if safe else "inspect"),
    }
