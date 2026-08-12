from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from ..database import db, now


_INLINE_LIMIT = 64 * 1024


def _event_root(workflow_id: str) -> Path:
    workflow = db.one("SELECT workspace_dir FROM workflows WHERE id=?", (workflow_id,))
    if not workflow:
        raise KeyError(workflow_id)
    root = Path(str(workflow["workspace_dir"])) / ".mas" / "event_store"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _store_payload(workflow_id: str, encoded: str) -> tuple[str | None, str | None, str]:
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    if len(encoded.encode("utf-8")) <= _INLINE_LIMIT:
        return encoded, None, digest
    root = _event_root(workflow_id)
    target = root / f"{digest}.json"
    if not target.is_file():
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        temporary.write_text(encoded, encoding="utf-8")
        os.replace(temporary, target)
    relative = target.relative_to(root.parent.parent).as_posix()
    db.execute(
        "INSERT OR IGNORE INTO event_blobs(content_hash,storage_path,size_bytes,created_at) "
        "VALUES(?,?,?,?)",
        (digest, relative, target.stat().st_size, now()),
    )
    return None, relative, digest


def append_message(
    workflow_id: str,
    step_run_id: str,
    run_key: str,
    message: dict[str, Any],
    *,
    usage: dict[str, Any] | None = None,
    model_response_id: str | None = None,
    session_id: str | None = None,
) -> int:
    encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    payload, payload_ref, digest = _store_payload(workflow_id, encoded)
    session = (
        db.one("SELECT id FROM agent_sessions WHERE id=?", (session_id,))
        if session_id
        else db.one(
            "SELECT id FROM agent_sessions WHERE step_run_id=? AND is_root=1 "
            "ORDER BY created_at DESC LIMIT 1",
            (step_run_id,),
        )
    )
    event_payload = {
        "message": json.loads(payload) if payload else None,
        "payload_ref": payload_ref,
        "content_hash": digest,
        "run_key": run_key,
        "model_response_id": model_response_id,
        "usage": usage or {},
    }
    event_id = db.execute(
        "INSERT INTO runtime_events(workflow_id,session_id,turn_id,event_type,event_origin,payload,created_at,step_run_id) "
        "VALUES(?,?,NULL,'transcript_message','mas_runtime',?,?,?)",
        (
            workflow_id,
            (session or {}).get("id"),
            json.dumps(event_payload, ensure_ascii=False, separators=(",", ":")),
            now(),
            step_run_id,
        ),
    )
    db.execute(
        "UPDATE step_runs SET last_safe_event_id=?,updated_at=? WHERE id=?",
        (event_id, now(), step_run_id),
    )
    return event_id


def load_messages(workflow_id: str, step_run_id: str) -> list[dict[str, Any]]:
    workflow = db.one("SELECT workspace_dir FROM workflows WHERE id=?", (workflow_id,))
    if not workflow:
        return []
    workspace = Path(str(workflow["workspace_dir"])).resolve()
    result: list[dict[str, Any]] = []
    rows = db.all(
        "SELECT payload FROM runtime_events WHERE step_run_id=? "
        "AND event_type='transcript_message' ORDER BY id",
        (step_run_id,),
    )
    for row in rows:
        try:
            envelope = json.loads(str(row.get("payload") or "{}"))
        except json.JSONDecodeError:
            continue
        encoded = None
        if isinstance(envelope.get("message"), dict):
            encoded = json.dumps(envelope["message"], ensure_ascii=False)
        payload_ref = envelope.get("payload_ref")
        if not encoded and payload_ref:
            path = (workspace / str(payload_ref)).resolve()
            try:
                path.relative_to(workspace / ".mas")
                encoded = path.read_text(encoding="utf-8")
            except (OSError, ValueError):
                continue
        try:
            message = json.loads(str(encoded or ""))
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and message.get("role"):
            result.append(message)
    return result


def reconstruction_brief(
    workflow_id: str,
    step_run_id: str,
    *,
    session_id: str,
    max_messages: int = 8,
) -> str:
    """Build a bounded provider-neutral resume brief from durable local events."""

    messages = load_messages(workflow_id, step_run_id)
    excerpts: list[str] = []
    for message in messages[-max_messages:]:
        role = str(message.get("role") or "event")
        content = message.get("content")
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        excerpts.append(f"[{role}] {content[:2500]}")
    tools = db.all(
        "SELECT tool_name,status,completed_at FROM tool_executions "
        "WHERE step_run_id=? AND status='completed' ORDER BY rowid DESC LIMIT 20",
        (step_run_id,),
    )
    tool_summary = ", ".join(
        f"{row.get('tool_name')}@{row.get('completed_at') or 'completed'}"
        for row in reversed(tools)
    ) or "none"
    action = pending_action(step_run_id) or "continue from the last complete local event"
    return (
        "The provider-native session could not be resumed. AModeling rebuilt this turn "
        "from its durable local transcript; do not repeat completed side effects.\n"
        f"Local session: {session_id}\nPending action: {action}\n"
        f"Completed tools: {tool_summary}\nRecent durable transcript:\n"
        + ("\n".join(excerpts) if excerpts else "(no prior message body was recorded)")
    )


def pending_action(step_run_id: str) -> str:
    row = db.one(
        "SELECT pending_action FROM step_runs WHERE id=?", (step_run_id,)
    )
    return str((row or {}).get("pending_action") or "").strip()


def clear_pending_action(step_run_id: str) -> None:
    db.execute(
        "UPDATE step_runs SET pending_action=NULL,updated_at=? WHERE id=?",
        (now(), step_run_id),
    )
