from __future__ import annotations

import json
import uuid

from fastapi import APIRouter, HTTPException, Query

from ..database import db, now
from ..schemas import AgentModelBinding, ConnectionProfileCreate, ConnectionProfileUpdate, ConnectionTestRequest, StepModelBinding
from ..secrets import decrypt_secret, encrypt_secret
from ..services.llm import LLMConfig, connection_capabilities, normalize_api_url, probe_connection, reset_connection_capabilities, test_connection
from ..services.provider_runtime import default_context_window, normalize_provider_group

router = APIRouter(prefix="/api/connections", tags=["connections"])


def _config(row: dict, model_id: str | None = None) -> LLMConfig:
    provider = normalize_provider_group(row.get("provider_group"), model_id or row.get("default_model"))
    protocol = str(row.get("protocol_mode") or "auto")
    base_url = str(row["base_url"]).strip().rstrip("/")
    return LLMConfig(
        base_url=base_url if provider == "claude" else normalize_api_url(base_url, protocol),
        api_key=decrypt_secret(str(row.get("api_key_encrypted") or "")), model=model_id or str(row["default_model"]),
        custom_headers=json.loads(row.get("custom_headers") or "{}"), timeout=int(row.get("timeout") or 300),
        context_window=int(row.get("context_window") or default_context_window(provider)), provider_group=provider,
        context_window_source=str(row.get("context_window_source") or "group_default"), tool_reserve_tokens=int(row.get("tool_reserve_tokens") or 16384),
        max_concurrency=int(row.get("max_concurrency") or 4), requests_per_minute=int(row.get("requests_per_minute") or 0),
        tokens_per_minute=int(row.get("tokens_per_minute") or 0), connection_id=str(row["id"]), tool_protocol=protocol,
    )


def _public(row: dict) -> dict:
    provider = normalize_provider_group(row.get("provider_group"), row.get("default_model"))
    return {
        "id": row["id"], "kind": "user", "provider_group": provider, "name": row["name"], "base_url": row["base_url"],
        "default_model": row["default_model"], "custom_headers": json.loads(row.get("custom_headers") or "{}"), "timeout": int(row.get("timeout") or 300),
        "context_window": int(row.get("context_window") or default_context_window(provider)), "context_window_source": str(row.get("context_window_source") or "group_default"),
        "tool_reserve_tokens": int(row.get("tool_reserve_tokens") or 16384), "verified_context_window": row.get("verified_context_window"),
        "learned_context_window": row.get("learned_context_window"), "runtime_capabilities": json.loads(row.get("runtime_capabilities") or "{}"),
        "max_concurrency": int(row.get("max_concurrency") or 4), "requests_per_minute": int(row.get("requests_per_minute") or 0),
        "tokens_per_minute": int(row.get("tokens_per_minute") or 0), "protocol_mode": str(row.get("protocol_mode") or "auto"),
        "has_api_key": bool(row.get("api_key_encrypted")), "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


@router.get("")
def list_connections() -> dict:
    return {"connections": [_public(row) for row in db.all("SELECT * FROM connection_profiles WHERE kind='user' ORDER BY created_at")]}


@router.post("")
def create_connection(body: ConnectionProfileCreate) -> dict:
    connection_id, timestamp = uuid.uuid4().hex[:12], now()
    db.execute(
        """INSERT INTO connection_profiles(id,name,base_url,api_key_encrypted,default_model,custom_headers,timeout,context_window,max_concurrency,requests_per_minute,tokens_per_minute,protocol_mode,kind,provider_group,context_window_source,tool_reserve_tokens,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (connection_id, body.name, body.base_url, encrypt_secret(body.api_key), body.default_model, json.dumps(body.custom_headers, ensure_ascii=False), body.timeout,
         body.context_window or default_context_window(body.provider_group), body.max_concurrency, body.requests_per_minute, body.tokens_per_minute, body.protocol_mode,
         "user", body.provider_group, body.context_window_source, body.tool_reserve_tokens, timestamp, timestamp),
    )
    return _public(db.one("SELECT * FROM connection_profiles WHERE id=?", (connection_id,)) or {})


@router.put("/{connection_id}")
def update_connection(connection_id: str, body: ConnectionProfileUpdate) -> dict:
    current = db.one("SELECT * FROM connection_profiles WHERE id=? AND kind='user'", (connection_id,))
    if not current:
        raise HTTPException(404, "连接档不存在")
    values = body.model_dump(exclude_unset=True)
    values.pop("kind", None)
    if "provider_group" in values and "context_window" not in values and str(values.get("context_window_source") or current.get("context_window_source")) == "group_default":
        values["context_window"] = default_context_window(values["provider_group"])
    if "base_url" in values and values["base_url"]:
        normalize_api_url(str(values["base_url"]), str(values.get("protocol_mode") or current.get("protocol_mode") or "auto"))
    if "api_key" in values:
        values["api_key_encrypted"] = encrypt_secret(values.pop("api_key") or "")
    if "custom_headers" in values:
        values["custom_headers"] = json.dumps(values["custom_headers"], ensure_ascii=False)
    if values:
        values["updated_at"] = now()
        db.execute("UPDATE connection_profiles SET " + ",".join(f"{key}=?" for key in values) + " WHERE id=?", tuple(values.values()) + (connection_id,))
    return _public(db.one("SELECT * FROM connection_profiles WHERE id=?", (connection_id,)) or {})


@router.delete("/{connection_id}")
def delete_connection(connection_id: str) -> dict:
    if not db.one("SELECT id FROM connection_profiles WHERE id=? AND kind='user'", (connection_id,)):
        raise HTTPException(404, "连接档不存在")
    db.execute("DELETE FROM connection_profiles WHERE id=?", (connection_id,))
    return {"ok": True}


@router.post("/{connection_id}/test")
async def test_profile(connection_id: str, body: ConnectionTestRequest) -> dict:
    row = db.one("SELECT * FROM connection_profiles WHERE id=? AND kind='user'", (connection_id,))
    if not row:
        raise HTTPException(404, "连接档不存在")
    try:
        from ..services.sdk_runtime import probe_sdk_connection
        config = _config(row, body.model_id)
        result = await test_connection(config) if config.provider_group == "openai" else {"ok": True, "model": config.model, "protocol": "claude_agent_sdk"}
        capabilities = await probe_sdk_connection(config)
        db.execute("UPDATE connection_profiles SET runtime_capabilities=?,updated_at=? WHERE id=?", (json.dumps(capabilities, ensure_ascii=False), now(), connection_id))
        result["runtime_capabilities"] = capabilities
        result["message"] = f"{config.provider_group} SDK MCP tool roundtrip succeeded ({capabilities.get('version', 'unknown')})"
        return result
    except Exception as exc:
        return {"ok": False, "message": str(exc)}


@router.post("/{connection_id}/probe")
async def probe_profile(connection_id: str, body: ConnectionTestRequest) -> dict:
    row = db.one("SELECT * FROM connection_profiles WHERE id=? AND kind='user'", (connection_id,))
    if not row:
        raise HTTPException(404, "连接档不存在")
    try:
        return await probe_connection(_config(row, body.model_id))
    except Exception as exc:
        return {"ok": False, "message": str(exc)}


@router.get("/{connection_id}/capabilities")
def get_capabilities(connection_id: str, model_id: str | None = Query(default=None)) -> dict:
    row = db.one("SELECT * FROM connection_profiles WHERE id=? AND kind='user'", (connection_id,))
    if not row:
        raise HTTPException(404, "连接档不存在")
    config = _config(row, model_id)
    return {"connection_id": connection_id, "model": config.model, "endpoint": config.base_url, "capabilities": connection_capabilities(config)}


@router.delete("/{connection_id}/capabilities")
def clear_capabilities(connection_id: str, model_id: str | None = Query(default=None)) -> dict:
    row = db.one("SELECT * FROM connection_profiles WHERE id=? AND kind='user'", (connection_id,))
    if not row:
        raise HTTPException(404, "连接档不存在")
    reset_connection_capabilities(_config(row, model_id))
    return {"ok": True}


@router.get("/bindings/all")
def list_bindings() -> dict:
    return {"bindings": db.all("SELECT * FROM step_model_bindings ORDER BY skill_name")}


@router.put("/bindings/{skill_name}")
def put_binding(skill_name: str, body: StepModelBinding) -> dict:
    if skill_name != body.skill_name:
        raise HTTPException(400, "路径与请求中的 skill_name 不一致")
    if not db.one("SELECT id FROM connection_profiles WHERE id=? AND kind='user'", (body.connection_id,)):
        raise HTTPException(400, "连接档不存在")
    db.execute("""INSERT INTO step_model_bindings(skill_name,connection_id,model_id,temperature,max_output_tokens,updated_at)
                  VALUES(?,?,?,?,?,?) ON CONFLICT(skill_name) DO UPDATE SET connection_id=excluded.connection_id,model_id=excluded.model_id,temperature=excluded.temperature,max_output_tokens=excluded.max_output_tokens,updated_at=excluded.updated_at""", (body.skill_name, body.connection_id, body.model_id, body.temperature, body.max_output_tokens, now()))
    return db.one("SELECT * FROM step_model_bindings WHERE skill_name=?", (skill_name,)) or {}


@router.get("/role-bindings/all")
def list_role_bindings() -> dict:
    return {"bindings": db.all("SELECT * FROM agent_model_bindings ORDER BY skill_name,role")}


@router.put("/role-bindings/{skill_name}/{role}")
def put_role_binding(skill_name: str, role: str, body: AgentModelBinding) -> dict:
    if skill_name != body.skill_name or role != body.role:
        raise HTTPException(400, "路径与绑定身份不一致")
    if not db.one("SELECT id FROM connection_profiles WHERE id=? AND kind='user'", (body.connection_id,)):
        raise HTTPException(400, "连接档不存在")
    db.execute("""INSERT INTO agent_model_bindings(skill_name,role,connection_id,model_id,temperature,max_output_tokens,updated_at)
                  VALUES(?,?,?,?,?,?,?) ON CONFLICT(skill_name,role) DO UPDATE SET connection_id=excluded.connection_id,model_id=excluded.model_id,temperature=excluded.temperature,max_output_tokens=excluded.max_output_tokens,updated_at=excluded.updated_at""", (body.skill_name, body.role, body.connection_id, body.model_id, body.temperature, body.max_output_tokens, now()))
    return db.one("SELECT * FROM agent_model_bindings WHERE skill_name=? AND role=?", (skill_name, role)) or {}
