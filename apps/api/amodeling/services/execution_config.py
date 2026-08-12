from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from ..database import db, now


def _bindings(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    provider = str(workflow.get("provider_group") or "openai")
    rows = db.all("SELECT * FROM agent_model_bindings ORDER BY skill_name,role")
    bindings = {
        f"{row['skill_name']}:{row['role']}": {
            "connection_id": row["connection_id"],
            "model_id": row.get("model_id"),
            "temperature": float(row.get("temperature") or 0.2),
            "max_output_tokens": int(row.get("max_output_tokens") or 16384),
            "provider_group": provider,
        }
        for row in rows
    }
    for row in db.all("SELECT * FROM step_model_bindings ORDER BY skill_name"):
        bindings.setdefault(
            f"{row['skill_name']}:default",
            {
                "connection_id": row["connection_id"],
                "model_id": row.get("model_id"),
                "temperature": float(row.get("temperature") or 0.2),
                "max_output_tokens": int(row.get("max_output_tokens") or 16384),
                "provider_group": provider,
            },
        )
    return bindings


def _connection_snapshots(provider: str, bindings: dict[str, dict[str, Any]]) -> tuple[str | None, dict[str, dict[str, Any]]]:
    ids = {str(value["connection_id"]) for value in bindings.values() if value.get("connection_id")}
    if not ids:
        default = db.one("SELECT id FROM connection_profiles WHERE provider_group=? ORDER BY created_at LIMIT 1", (provider,))
        if default:
            ids.add(str(default["id"]))
    snapshots: dict[str, dict[str, Any]] = {}
    for connection_id in sorted(ids):
        row = db.one("SELECT * FROM connection_profiles WHERE id=?", (connection_id,))
        if not row:
            continue
        snapshots[connection_id] = {
            "id": connection_id,
            "provider_group": str(row.get("provider_group") or provider),
            "base_url": str(row["base_url"]),
            "api_key_encrypted": str(row.get("api_key_encrypted") or ""),
            "default_model": str(row["default_model"]),
            "custom_headers": json.loads(row.get("custom_headers") or "{}"),
            "timeout": int(row.get("timeout") or 300),
            "context_window": int(row.get("context_window") or (1_000_000 if provider == "claude" else 270_000)),
            "context_window_source": str(row.get("context_window_source") or "group_default"),
            "tool_reserve_tokens": int(row.get("tool_reserve_tokens") or 16384),
            "max_concurrency": int(row.get("max_concurrency") or 4),
            "requests_per_minute": int(row.get("requests_per_minute") or 0),
            "tokens_per_minute": int(row.get("tokens_per_minute") or 0),
            "protocol_mode": str(row.get("protocol_mode") or "auto"),
        }
    return next(iter(sorted(snapshots)), None), snapshots


def create_execution_revision(workflow: dict[str, Any], workflow_run_id: str, *, force: bool = False) -> dict[str, Any]:
    current = db.one("SELECT * FROM execution_config_revisions WHERE workflow_id=? ORDER BY revision DESC LIMIT 1", (workflow["id"],))
    provider = str(workflow.get("provider_group") or "openai")
    bindings = _bindings(workflow)
    connection_id, connections = _connection_snapshots(provider, bindings)
    if not connection_id:
        raise RuntimeError(f"未配置 {provider} 本地 API 连接。请在设置中添加并测试连接档。")
    material = {"provider_group": provider, "template": workflow.get("template"), "bindings": bindings, "connections": connections}
    signature = hashlib.sha256(json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if current and current.get("configuration_signature") == signature and not force:
        db.execute("UPDATE workflow_runs SET execution_config_revision_id=? WHERE id=?", (current["id"], workflow_run_id))
        return current
    revision_id = f"execfg_{uuid.uuid4().hex}"
    revision_no = int((current or {}).get("revision") or 0) + 1
    event = db.one("SELECT COALESCE(MAX(id),0) AS id FROM event_log WHERE workflow_id=?", (workflow["id"],)) or {}
    db.execute(
        """INSERT INTO execution_config_revisions(
               id,workflow_id,workflow_run_id,revision,connection_id,provider_group,
               step_agent_bindings,context_window_snapshot,connection_snapshot,
               configuration_signature,effective_from_event_id,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            revision_id, workflow["id"], workflow_run_id, revision_no, connection_id,
            provider, json.dumps(bindings, ensure_ascii=False),
            json.dumps({provider: 1_000_000 if provider == "claude" else 270_000}),
            json.dumps(connections, ensure_ascii=False), signature, int(event.get("id") or 0), now(),
        ),
    )
    db.execute("UPDATE workflow_runs SET execution_config_revision_id=? WHERE id=?", (revision_id, workflow_run_id))
    db.append_event(workflow["id"], "execution_config_revision_created", payload={"revision_id": revision_id, "revision": revision_no, "provider_group": provider}, workflow_run_id=workflow_run_id)
    return db.one("SELECT * FROM execution_config_revisions WHERE id=?", (revision_id,)) or {}


def revision_for_step(step: dict[str, Any]) -> str | None:
    row = db.one("SELECT execution_config_revision_id FROM workflow_runs WHERE id=?", (step.get("workflow_run_id"),))
    return str(row.get("execution_config_revision_id")) if row and row.get("execution_config_revision_id") else None
