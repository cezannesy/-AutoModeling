"""Regression: stall-recovery must read tool_executions.result_text.

Before the fix, `_failed_recoverable_tool_at_stall` selected a nonexistent
`result` column (and read `.get("result")`), raising
`sqlite3.OperationalError: no such column: result` inside the root-turn
reconnect handler. That masked the original stall error and defeated the
30-attempt recovery for run_python/write_file/replace_text/apply_patch_batch.

This test seeds a durable failed business-tool followed by an SDK stall and
asserts the helper returns the tool name + the diagnostic taken from
`result_text` (error_message is NULL on the SDK MCP failure path, so the
result_text fallback is what actually carries the detail).
"""
from __future__ import annotations

from amodeling.database import db, now
from amodeling.schemas import WorkflowCreate
from amodeling.services.sdk_runtime import _failed_recoverable_tool_at_stall
from amodeling.services.workflow_engine import engine


def _seed_failed_tool_after_stall(tool_name: str, result_text: str) -> str:
    """Create workflow→run→step_run→session→failed turn→failed tool. Returns step_run_id."""
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="stall recovery"))
    run = db.create_workflow_run(workflow["id"], status="running")
    step_run = db.create_step_run(run["id"], "comp-code", status="running")

    session_id = "sess_stall_recovery"
    db.execute(
        "INSERT INTO agent_sessions(id,workflow_id,workflow_run_id,step_run_id,provider_group,"
        "runtime_type,runtime_version,role,is_root,model_id,skill_name,skill_version,policy_hash,"
        "context_window,context_window_source,state,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            session_id, workflow["id"], run["id"], step_run["id"], "openai",
            "codex_sdk", "0.145.0-mas-http-v5", "implementer", 1, "gpt-5.6-sol",
            "comp-code", "1", "policyhash", 270000, "group_default", "stalled",
            now(), now(),
        ),
    )
    # Failed turn with an explicitly early started_at so the tool (started via now())
    # always satisfies the `started_at >= failed_turn.started_at` filter.
    db.execute(
        "INSERT INTO agent_session_turns(id,session_id,turn_no,status,input_hash,started_at,completed_at) "
        "VALUES(?,?,?,?,?,?,?)",
        ("turn_stall", session_id, 1, "failed", "inhash", "2020-01-01T00:00:00+00:00", now()),
    )
    execution, _created = db.begin_tool_execution(
        workflow["id"], tool_name, "idem_stall_recovery",
        workflow_run_id=run["id"], step_run_id=step_run["id"], transport="mcp_stdio",
    )
    # SDK MCP failure path sets result_text but leaves error_message NULL.
    db.complete_tool_execution(
        execution["id"], status="failed", result=result_text, error_message=None,
    )
    return step_run["id"]


def test_failed_tool_at_stall_reads_result_text_not_result() -> None:
    detail_text = "Traceback: ZeroDivisionError in code/main.py line 42"
    step_run_id = _seed_failed_tool_after_stall("run_python", detail_text)

    # Must not raise sqlite3.OperationalError: no such column: result.
    recovered = _failed_recoverable_tool_at_stall(
        step_run_id, "SDK runtime stalled: no event for 300s"
    )

    assert recovered is not None, "recovery helper should detect the failed run_python"
    tool_name, detail = recovered
    assert tool_name == "run_python"
    # Detail comes from result_text (error_message was NULL), not the generic fallback.
    assert detail_text in detail
    assert detail != "tool failed"


def test_failed_tool_at_stall_ignores_non_stall_errors() -> None:
    step_run_id = _seed_failed_tool_after_stall("write_file", "disk write failed")
    # A non-stall error must short-circuit to None (no recovery attempt).
    assert _failed_recoverable_tool_at_stall(step_run_id, "401 Unauthorized") is None
