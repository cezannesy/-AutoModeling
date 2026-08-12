from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from .policy import StepPolicy, policy_for_step
from .tools import WorkspaceTools
from ..database import db, now


READ_ONLY_TOOLS = frozenset({
    "list_files", "read_file", "read_files", "read_file_section", "search_files",
    "query_json", "profile_dataset", "query_dataset", "artifact_summary",
    "web_search", "web_fetch", "scholar_search",
    "read_document", "render_document_page", "extract_document_tables", "ocr_document_page",
})


def _debug_event(event: str, **fields: Any) -> None:
    """Write bounded MCP protocol diagnostics without request contents.

    This deliberately records only lifecycle metadata and method names.  It
    never records tool arguments, results, prompts, credentials, or user file
    contents, so a failed SDK bootstrap can be diagnosed safely in production.
    """
    target = os.environ.get("MAS_MCP_DEBUG_LOG", "").strip()
    if not target:
        return
    try:
        path = Path(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"event": event, "at": now(), **fields}
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:
        # Diagnostics must never alter the MCP transport or break a workflow.
        return

def _mcp_schema(openai_schema: dict[str, Any]) -> dict[str, Any]:
    function = openai_schema["function"]
    name = function["name"]
    return {
        "name": name,
        "description": function.get("description") or "",
        "inputSchema": function.get("parameters") or {"type": "object"},
    }


def _wire_safe_json(value: Any) -> str:
    """Serialize an MCP response even when an upstream model emitted lone surrogates.

    Responses tool arguments are model-produced JSON. A compatible gateway may
    occasionally pass through an unpaired UTF-16 surrogate. Python correctly
    refuses to encode that invalid Unicode scalar, but an uncaught refusal makes
    Codex wait for the MCP response until its five-minute timeout. ASCII JSON
    escaping is lossless for valid Unicode and keeps invalid scalars escaped on
    the wire so the tool can return an immediate, explicit error instead.
    """
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _replace_lone_surrogates(value: Any) -> Any:
    """Replace only invalid UTF-16 surrogate code points in model tool args."""
    if isinstance(value, str):
        return "".join("\ufffd" if 0xD800 <= ord(char) <= 0xDFFF else char for char in value)
    if isinstance(value, list):
        return [_replace_lone_surrogates(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _replace_lone_surrogates(item) for key, item in value.items()}
    return value


class McpStdioServer:
    def __init__(self, workspace: Path, policy: StepPolicy, workflow_id: str = "", step_run_id: str = "") -> None:
        self.tools = WorkspaceTools(workspace, policy, workflow_id=workflow_id)
        self.workflow_id = workflow_id
        self.step_run_id = step_run_id
        version = (
            db.one(
                "SELECT COALESCE(MAX(version),0) AS value FROM workspace_versions WHERE workflow_id=?",
                (workflow_id,),
            )
            if workflow_id
            else None
        )
        # A read made against an earlier sparse-overlay projection must not be
        # reused after an upload/catalog refresh. WorkspaceVersion is the cheap
        # durable invalidation key; no recursive hash or full-directory copy is
        # needed on resume.
        self.workspace_revision = int((version or {}).get("value") or 0)

    async def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        if "id" not in message:
            return None
        request_id = message["id"]
        method = message.get("method")
        if method == "initialize":
            params = message.get("params") or {}
            requested_protocol = str(params.get("protocolVersion") or "2025-03-26")
            return {
                "jsonrpc": "2.0", "id": request_id,
                "result": {
                    # MCP initialization is negotiated by echoing a protocol
                    # version supported by both peers.  MAS only uses the
                    # stable tools subset shared by the dated protocol
                    # revisions, so it can safely accept the client's current
                    # revision instead of pinning Codex/Claude to an obsolete
                    # value that newer SDKs silently reject.
                    "protocolVersion": requested_protocol,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "amodeling-workspace", "version": "1.0.0"},
                },
            }
        if method == "tools/list":
            return {
                "jsonrpc": "2.0", "id": request_id,
                "result": {"tools": [_mcp_schema(schema) for schema in self.tools.schemas()]},
            }
        if method == "tools/call":
            from .lifecycle import lifecycle

            params = message.get("params") or {}
            name = str(params.get("name") or "")
            arguments = params.get("arguments") or {}
            normalized_args = (
                _replace_lone_surrogates(arguments) if isinstance(arguments, dict) else {}
            )
            execution_id = f"tool_{uuid.uuid4().hex}"
            arguments_text = json.dumps(normalized_args, ensure_ascii=True, sort_keys=True)
            # Read-only calls are safely reusable by content within the current
            # MCP host. Side effects use the SDK call id so a later authoritative
            # run can never be mistaken for a previous run after source changes.
            # Durable write recovery is handled by WorkspaceTools/ArtifactVersion.
            mutation = (
                db.one(
                    "SELECT COALESCE(MAX(rowid),0) AS value FROM tool_executions "
                    "WHERE step_run_id=? AND status='completed' AND tool_name IN "
                    "('write_file','replace_text','apply_patch_batch','run_python')",
                    (self.step_run_id,),
                )
                if self.workflow_id and self.step_run_id
                else None
            )
            # Persist the read-cache generation across MCP process restarts.
            # A repair turn therefore cannot reuse a read made before a prior
            # turn changed the sparse overlay.
            mutation_revision = int((mutation or {}).get("value") or 0)
            call_scope = "read" if name in READ_ONLY_TOOLS else str(request_id)
            idempotency_key = hashlib.sha256(
                f"sdk-mcp\0{self.step_run_id}\0wv:{self.workspace_revision}\0"
                f"mut:{mutation_revision}\0{name}\0{call_scope}\0{arguments_text}".encode()
            ).hexdigest()
            previous = db.one(
                "SELECT * FROM tool_executions WHERE idempotency_key=? AND status='completed'",
                (idempotency_key,),
            ) if self.workflow_id and self.step_run_id else None
            if previous:
                output = str(previous.get("result_text") or "")
                execution_id = str(previous["id"])
            else:
                tool_ticket = lifecycle.before_tool(
                    self.workflow_id, name=name, step_run_id=self.step_run_id
                ) if self.workflow_id else None
                if self.workflow_id and self.step_run_id:
                    db.execute(
                        """INSERT INTO tool_executions(
                               id,workflow_id,step_run_id,tool_name,transport,call_id,idempotency_key,
                               arguments,arguments_hash,status,created_at,started_at)
                           VALUES(?,?,?,?,?,?,?,?,?,'running',?,?)""",
                        (
                            execution_id, self.workflow_id, self.step_run_id, name, "sdk_mcp",
                            str(request_id), idempotency_key, arguments_text,
                            hashlib.sha256(arguments_text.encode()).hexdigest(), now(), now(),
                        ),
                    )
                try:
                    output = await self.tools.call(name, normalized_args)
                except Exception:
                    if self.workflow_id and self.step_run_id:
                        db.execute(
                            "UPDATE tool_executions SET status='failed',completed_at=? WHERE id=?",
                            (now(), execution_id),
                        )
                    if tool_ticket:
                        lifecycle.after_tool(tool_ticket, status="failed", evidence={"execution_id": execution_id})
                    raise
                if self.workflow_id and self.step_run_id:
                    result_hash = hashlib.sha256(output.encode("utf-8")).hexdigest()
                    is_failure = False
                    try:
                        parsed_output = json.loads(output)
                        is_failure = isinstance(parsed_output, dict) and bool(parsed_output.get("error"))
                    except json.JSONDecodeError:
                        pass
                    db.execute(
                        "UPDATE tool_executions SET status=?,result_text=?,result_hash=?,completed_at=? WHERE id=?",
                        ("failed" if is_failure else "completed", output, result_hash, now(), execution_id),
                    )
                    db.execute(
                        "UPDATE step_runs SET last_productive_activity_at=?,updated_at=? WHERE id=?",
                        (now(), now(), self.step_run_id),
                    )
                    if is_failure:
                        error_text = str(parsed_output.get("error") or "Tool failed")[:2000]
                        db.add_log(
                            self.workflow_id,
                            self.tools.policy.skill_name if self.tools.policy else "tool",
                            "error",
                            f"Tool {name} failed but was returned to the Agent for recovery: {error_text}",
                        )
                if tool_ticket:
                    lifecycle.after_tool(
                        tool_ticket,
                        status="failed" if is_failure else "completed",
                        counters={"output_bytes": len(output.encode("utf-8"))},
                        evidence={"execution_id": execution_id},
                    )
            try:
                structured = json.loads(output)
            except json.JSONDecodeError:
                structured = None
            # Only a policy denial is an MCP terminal tool error. Ordinary
            # business/tool errors remain highly visible in the journal and UI
            # but are returned as normal content so the agent can recover.
            is_error = (
                isinstance(structured, dict)
                and structured.get("code") == "policy_denied"
            )
            content: list[dict[str, Any]] = [{"type": "text", "text": output}]
            # Some managed models read a tool result from `structuredContent` and
            # treat a present-but-null value as "the tool returned nothing",
            # ignoring content[0].text. Plain-text tools (read_file_section,
            # read_file) are not JSON, so `structured` is None — carry the raw
            # text as the structured value so the content is visible whichever
            # field the model consumes. (This was making every plain-text read
            # look "unreadable/empty" to reviewer subagents.)
            structured_value = structured if structured is not None else output
            if isinstance(structured, dict) and isinstance(structured.get("mcp_image"), dict):
                image = structured["mcp_image"]
                summary = {key: value for key, value in structured.items() if key != "mcp_image"}
                structured_value = summary
                content[0]["text"] = json.dumps(summary, ensure_ascii=False)
                content.append(
                    {
                        "type": "image",
                        "mimeType": str(image.get("mimeType") or "image/png"),
                        "data": str(image.get("data") or ""),
                    }
                )
            return {
                "jsonrpc": "2.0", "id": request_id,
                "result": {
                    "content": content,
                    # Avoid duplicating a potentially multi-megabyte base64
                    # image. The MCP image block is canonical; compact
                    # metadata remains available as structured content.
                    "structuredContent": {"value": structured_value, "tool_execution_id": execution_id},
                    "isError": is_error,
                },
            }
        return {
            "jsonrpc": "2.0", "id": request_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


async def main() -> None:
    # MCP stdio is UTF-8 on every supported SDK.  Embedded Windows Python may
    # otherwise inherit CP936 for redirected stdin and silently turn valid
    # Chinese tool arguments into mojibake before json.loads sees them.
    # Responses are ASCII-escaped below, but requests still need an explicit
    # UTF-8 decoder because write_file/replace_text carry user-visible text.
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="strict")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="strict")
    if len(sys.argv) < 6:
        raise SystemExit("usage: mcp_stdio.py WORKSPACE SKILL OUTPUTS_JSON WORKFLOW_ID STEP_RUN_ID [READ_ONLY_TOOLS_JSON]")
    workspace = Path(sys.argv[1]).resolve()
    skill_name = sys.argv[2]
    declared_outputs = json.loads(sys.argv[3])
    policy = policy_for_step(skill_name, declared_outputs)
    workflow_id = sys.argv[4]
    step_run_id = sys.argv[5]
    if len(sys.argv) > 6:
        tools = frozenset(json.loads(sys.argv[6]))
        policy = StepPolicy(
            skill_name=policy.skill_name,
            allowed_tools=policy.allowed_tools & tools,
            read_globs=policy.read_globs,
            write_globs=(),
            execute_globs=(),
            required_outputs=(),
            failure_conditions=policy.failure_conditions,
        )
    server = McpStdioServer(workspace, policy, workflow_id, step_run_id)
    _debug_event(
        "server_started",
        workflow_id=workflow_id,
        step_run_id=step_run_id,
        skill_name=skill_name,
        tool_count=len(server.tools.schemas()),
    )
    while line := await asyncio.to_thread(sys.stdin.readline):
        try:
            message = json.loads(line)
            error = message.get("error") if isinstance(message, dict) else None
            _debug_event(
                "request_received",
                request_id=str(message.get("id", "")),
                method=str(message.get("method", "")),
                message_kind=(
                    "request" if message.get("method") else
                    "error_response" if isinstance(error, dict) else
                    "response"
                ),
                error_code=error.get("code") if isinstance(error, dict) else None,
                error_message=str(error.get("message", ""))[:500] if isinstance(error, dict) else "",
            )
            response = await server.handle(message)
        except Exception as exc:
            _debug_event("request_failed", error_type=type(exc).__name__, error=str(exc)[:500])
            response = {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32603, "message": str(exc)},
            }
        if response is not None:
            # JSON-RPC stdio is a byte protocol consumed as UTF-8 by Codex and
            # Claude. Windows embedded Python can select a legacy console code
            # page for TextIOWrapper even when stdout is a pipe. Escaping all
            # non-ASCII characters keeps the wire representation valid ASCII
            # (and therefore valid UTF-8) without changing decoded Chinese
            # descriptions or tool results.
            sys.stdout.write(_wire_safe_json(response) + "\n")
            sys.stdout.flush()
            _debug_event(
                "response_sent",
                request_id=str(response.get("id", "")),
                is_error="error" in response,
                tool_names=(
                    [item.get("name") for item in response.get("result", {}).get("tools", [])]
                    if isinstance(response.get("result"), dict) else []
                ),
            )
    _debug_event("stdin_closed", workflow_id=workflow_id, step_run_id=step_run_id)


if __name__ == "__main__":
    asyncio.run(main())
