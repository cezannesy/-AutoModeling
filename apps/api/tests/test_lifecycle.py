from __future__ import annotations

import json

import pytest

from amodeling.database import db, now
from amodeling.schemas import WorkflowCreate
from amodeling.services.lifecycle import lifecycle
from amodeling.services.gate_registry import gate_engine
from amodeling.services.workflow_engine import engine


def _running_step() -> tuple[dict, dict, dict]:
    workflow = engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title="lifecycle",
            params={"skip_improvement_loop": True},
        )
    )
    db.execute(
        "UPDATE workflows SET status='running',updated_at=? WHERE id=?",
        (now(), workflow["id"]),
    )
    run = db.create_workflow_run(workflow["id"], status="running")
    step = workflow["steps"][0]
    step_run = db.create_step_run(
        run["id"],
        step["skill_name"],
        workflow_step_id=step["id"],
        status="running",
    )
    return workflow, run, step_run


def test_fixed_lifecycle_records_metrics_and_event() -> None:
    workflow, _run, step_run = _running_step()

    ticket = lifecycle.before_model(
        workflow["id"],
        name="test-model",
        step_run_id=step_run["id"],
    )
    lifecycle.after_model(
        ticket,
        status="completed",
        counters={"prompt_tokens": 12, "output_tokens": 3},
    )

    span = db.one("SELECT * FROM performance_spans WHERE id=?", (ticket.id,))
    assert span is not None
    assert span["category"] == "model"
    assert span["duration_ms"] >= 0
    assert json.loads(span["counters"]) == {
        "name": "test-model",
        "status": "completed",
        "prompt_tokens": 12,
        "output_tokens": 3,
    }
    event = db.one(
        "SELECT event_type FROM event_log WHERE workflow_id=? ORDER BY id DESC LIMIT 1",
        (workflow["id"],),
    )
    assert event == {"event_type": "after_model"}
    observation = db.one(
        "SELECT entity,operation FROM event_outbox WHERE workflow_id=? ORDER BY id DESC LIMIT 1",
        (workflow["id"],),
    )
    assert observation == {"entity": "performance", "operation": "after_model"}


def test_fixed_lifecycle_stops_new_work_when_pause_is_pending() -> None:
    workflow, _run, step_run = _running_step()
    db.execute(
        "UPDATE workflows SET pause_pending=1,updated_at=? WHERE id=?",
        (now(), workflow["id"]),
    )

    with pytest.raises(RuntimeError, match="pause is pending"):
        lifecycle.before_tool(
            workflow["id"],
            name="read_file",
            step_run_id=step_run["id"],
        )


def test_pause_pending_raises_typed_signal_not_bare_runtimeerror() -> None:
    """A pending user pause must raise the DISTINCT WorkflowPausePendingError so
    the step driver can catch it BEFORE the generic gate-repair handler and park
    the workflow cleanly. If it were a bare RuntimeError the driver would mistake
    it for a failed quality gate, retry the turn (re-hitting the flag), and fail
    the whole workflow — the 2026-07-27 "pause is pending before model" incident.
    The type still subclasses RuntimeError so legacy broad handlers degrade
    gracefully, and it carries the boundary kind for the resume marker."""
    from amodeling.services.lifecycle import WorkflowPausePendingError

    workflow, _run, step_run = _running_step()
    db.execute(
        "UPDATE workflows SET pause_pending=1,updated_at=? WHERE id=?",
        (now(), workflow["id"]),
    )

    with pytest.raises(WorkflowPausePendingError) as excinfo:
        lifecycle.before_model(
            workflow["id"],
            name="claude:root",
            step_run_id=step_run["id"],
        )
    assert isinstance(excinfo.value, RuntimeError)
    assert excinfo.value.kind == "model"
    assert excinfo.value.workflow_id == workflow["id"]


def test_commit_interceptor_rejects_ineligible_step_run() -> None:
    workflow, _run, step_run = _running_step()
    db.execute(
        "UPDATE step_runs SET status='completed',updated_at=? WHERE id=?",
        (now(), step_run["id"]),
    )

    with pytest.raises(RuntimeError, match="not eligible"):
        lifecycle.before_commit(
            workflow["id"],
            name="atomic_commit",
            step_run_id=step_run["id"],
        )


def test_gate_result_is_idempotent_across_safe_point_recovery() -> None:
    workflow, _run, step_run = _running_step()

    gate_engine.record_result(
        workflow_id=workflow["id"], step_run_id=step_run["id"],
        gate_name="stage_permissions", status="passed", evidence="first pass",
    )
    gate_engine.record_result(
        workflow_id=workflow["id"], step_run_id=step_run["id"],
        gate_name="stage_permissions", status="passed", evidence="reused on recovery",
    )

    rows = db.all(
        "SELECT status,evidence FROM gate_runs WHERE step_run_id=? AND gate_name=?",
        (step_run["id"], "stage_permissions"),
    )
    assert len(rows) == 1
    assert rows[0]["status"] == "passed"
    assert json.loads(rows[0]["evidence"]) == {"detail": "reused on recovery"}
