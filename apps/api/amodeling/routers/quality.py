from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

from ..database import db, now
from ..schemas import CitationResolveBody
from ..services.citations import remove_citation, verify_citations


router = APIRouter(prefix="/api/workflows/{workflow_id}", tags=["agents-quality"])


def _usage_totals(rows: list[dict]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for row in rows:
        try:
            usage = json.loads(row.get("usage") or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(usage, dict):
            continue
        for key in (
            "input_tokens", "output_tokens", "cached_input_tokens",
            "cache_read_input_tokens", "cache_creation_input_tokens", "total_tokens",
        ):
            value = usage.get(key)
            if isinstance(value, (int, float)):
                totals[key] = totals.get(key, 0) + value
    return totals


def _workflow(workflow_id: str) -> dict:
    row = db.workflow(workflow_id)
    if not row:
        raise HTTPException(404, "Workflow does not exist")
    return row


@router.get("/agents")
def agent_status(
    workflow_id: str,
    message_limit: int = Query(20, ge=0, le=2000),
    after_message_id: int | None = Query(None, ge=0),
    before_message_id: int | None = Query(None, ge=1),
) -> dict:
    _workflow(workflow_id)
    clauses = [
        "re.workflow_id=?",
        "re.event_type IN ('session_started','turn_started','assistant_delta','reasoning_summary',"
        "'tool_started','tool_completed','turn_completed','turn_failed','session_interrupted')",
    ]
    params: list[object] = [workflow_id]
    if after_message_id is not None:
        clauses.append("re.id>?")
        params.append(after_message_id)
    if before_message_id is not None:
        clauses.append("re.id<?")
        params.append(before_message_id)
    params.append(message_limit)
    event_rows = db.all(
        "SELECT re.id,re.event_type,re.event_origin,re.payload,re.created_at,s.role "
        "FROM runtime_events re LEFT JOIN agent_sessions s ON s.id=re.session_id "
        f"WHERE {' AND '.join(clauses)} ORDER BY re.id DESC LIMIT ?",
        tuple(params),
    )
    event_rows.reverse()
    messages = [
        {
            "id": row["id"],
            "role": row.get("role") or "runtime",
            "message_type": row["event_type"],
            "content": row.get("payload") or "{}",
            "metadata": json.dumps({"origin": row["event_origin"]}),
            "created_at": row["created_at"],
        }
        for row in event_rows
    ]
    runtime_sessions = db.all(
        "SELECT id,step_run_id,provider_group,runtime_type,runtime_version,role,is_root,"
        "model_id,skill_name,state,event_cursor,created_at,updated_at "
        "FROM agent_sessions WHERE workflow_id=? ORDER BY created_at",
        (workflow_id,),
    )
    subagent_runs = db.all(
        "SELECT id,step_run_id,provider_group,runtime_kind,role,phase,status,issue_count,"
        "session_id,created_at,started_at,completed_at "
        "FROM subagent_runs WHERE workflow_id=? ORDER BY created_at",
        (workflow_id,),
    )
    for row in runtime_sessions:
        row["is_root"] = bool(row.get("is_root"))
        row["usage"] = _usage_totals(db.all(
            "SELECT usage FROM agent_session_turns WHERE session_id=? AND usage IS NOT NULL",
            (row["id"],),
        ))
    for row in subagent_runs:
        row["cache_reused"] = not bool(row.get("session_id"))
        row["usage"] = _usage_totals(db.all(
            "SELECT usage FROM agent_session_turns WHERE session_id=? AND usage IS NOT NULL",
            (row.get("session_id"),),
        )) if row.get("session_id") else {}
    return {
        "messages": messages,
        "runtime_sessions": runtime_sessions,
        "subagent_runs": subagent_runs,
        "before_message_id": min((row["id"] for row in messages), default=None),
        "after_message_id": max((row["id"] for row in messages), default=None),
    }


@router.get("/quality")
def quality_status(
    workflow_id: str,
    after_id: int | None = Query(None, ge=0),
    limit: int = Query(100, ge=1, le=1000),
) -> dict:
    _workflow(workflow_id)
    clauses = ["workflow_id=?"]
    params: list[object] = [workflow_id]
    if after_id is not None:
        clauses.append("rowid>?")
        params.append(after_id)
    params.append(limit)
    return {
        "issues": db.all(
            f"SELECT rowid AS cursor,* FROM quality_issues WHERE {' AND '.join(clauses)} "
            "ORDER BY rowid LIMIT ?",
            tuple(params),
        ),
    }


@router.get("/memory")
def memory_status(
    workflow_id: str,
    before_id: int | None = Query(None, ge=1),
    limit: int = Query(20, ge=1, le=200),
) -> dict:
    _workflow(workflow_id)
    clauses = ["workflow_id=?"]
    params: list[object] = [workflow_id]
    if before_id is not None:
        clauses.append("rowid<?")
        params.append(before_id)
    params.append(limit)
    rows = db.all(
        "SELECT rowid AS cursor,id,scope,summary,source_refs,facts,token_estimate,created_at "
        f"FROM memory_snapshots WHERE {' AND '.join(clauses)} ORDER BY rowid DESC LIMIT ?",
        tuple(params),
    )
    return {"memory": rows, "before_id": min((row["cursor"] for row in rows), default=None)}


def _citation_payload(row: dict) -> dict:
    result = dict(row)
    for key in ("authors", "sources", "evidence"):
        try:
            result[key] = json.loads(result.get(key) or ("{}" if key == "evidence" else "[]"))
        except json.JSONDecodeError:
            pass
    result["user_confirmed"] = bool(result.get("user_confirmed"))
    return result


@router.get("/citations")
def citations(workflow_id: str) -> dict:
    _workflow(workflow_id)
    rows = db.all(
        "SELECT * FROM citation_records WHERE workflow_id=? ORDER BY citation_key", (workflow_id,)
    )
    return {"citations": [_citation_payload(row) for row in rows]}


@router.post("/citations/{citation_key}/resolve")
async def resolve_citation(
    workflow_id: str, citation_key: str, body: CitationResolveBody
) -> dict:
    workflow = _workflow(workflow_id)
    row = db.one(
        "SELECT * FROM citation_records WHERE workflow_id=? AND citation_key=?",
        (workflow_id, citation_key),
    )
    if not row:
        raise HTTPException(404, "Citation does not exist")
    if body.action == "confirm":
        db.execute(
            """UPDATE citation_records SET status='verified',user_confirmed=1,
               sources=?,checked_at=? WHERE workflow_id=? AND citation_key=?""",
            (json.dumps(["user_confirmation"]), now(), workflow_id, citation_key),
        )
    elif body.action == "delete":
        remove_citation(workflow_id, Path(workflow["workspace_dir"]), citation_key)
    else:
        await verify_citations(workflow_id, Path(workflow["workspace_dir"]))
    updated = db.one(
        "SELECT * FROM citation_records WHERE workflow_id=? AND citation_key=?",
        (workflow_id, citation_key),
    )
    return _citation_payload(updated or row)
