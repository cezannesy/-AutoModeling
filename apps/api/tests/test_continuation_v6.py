from __future__ import annotations

from pathlib import Path

import pytest

from amodeling.database import db
from amodeling.schemas import WorkflowCreate
from amodeling.services.continuation import append_message, load_messages
from amodeling.services.execution_runtime import StepOverlay
from amodeling.services.events import EventHub
from amodeling.services.policy import policy_for_step
from amodeling.services.workflow_engine import engine


def _workflow(title: str) -> dict:
    return engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title=title,
            params={"skip_improvement_loop": True, "validation_mode": "fast"},
        )
    )


def _analysis_text() -> str:
    return "\n".join(
        f"## Section {index}\n" + ("Evidence, assumptions, constraints, and analysis. " * 45)
        for index in range(1, 7)
    )


def test_large_transcript_payload_is_external_and_round_trips() -> None:
    workflow = _workflow("transcript")
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    step = workflow["steps"][0]
    step_run = db.create_step_run(
        workflow_run["id"],
        step["skill_name"],
        workflow_step_id=step["id"],
        status="running",
    )
    message = {"role": "tool", "tool_call_id": "call-1", "content": "x" * 70000}

    append_message(workflow["id"], step_run["id"], step_run["id"], message)

    row = db.one(
        "SELECT payload FROM runtime_events WHERE step_run_id=? AND event_type='transcript_message'",
        (step_run["id"],),
    )
    assert row
    envelope = __import__("json").loads(row["payload"])
    assert envelope["message"] is None
    assert envelope["payload_ref"].startswith(".mas/event_store/")
    assert load_messages(workflow["id"], step_run["id"]) == [message]


@pytest.mark.asyncio
async def test_interrupted_step_reuses_same_logical_step_run_and_overlay() -> None:
    workflow = _workflow("resume same run")
    root = Path(workflow["workspace_dir"])
    step = workflow["steps"][0]
    workflow_run = db.create_workflow_run(workflow["id"], status="interrupted")
    step_run = db.create_step_run(
        workflow_run["id"],
        step["skill_name"],
        workflow_step_id=step["id"],
        status="interrupted",
        overlay_dir=str(root / ".mas" / "overlays" / "same-step-run"),
    )
    db.execute(
        "UPDATE step_runs SET overlay_dir=? WHERE id=?",
        (str(root / ".mas" / "overlays" / step_run["id"]), step_run["id"]),
    )
    overlay = StepOverlay(
        root,
        step_run["id"],
        policy_for_step(step["skill_name"], step["output_files"]),
    )
    draft = overlay.prepare()
    (draft / "PROBLEM_ANALYSIS.md").write_text(_analysis_text(), encoding="utf-8")
    observed: dict[str, str] = {}

    async def runner(run_workflow: dict, run_step: dict) -> None:
        observed["step_run_id"] = run_step["run_id"]
        observed["workspace"] = run_workflow["workspace_dir"]

    engine.runner = runner
    await engine._execute_step_v3(workflow, step, workflow_run["id"])

    assert observed["step_run_id"] == step_run["id"]
    assert Path(observed["workspace"]) == draft
    assert db.one(
        "SELECT COUNT(*) AS count FROM step_runs WHERE workflow_id=? AND step_name=?",
        (workflow["id"], step["skill_name"]),
    )["count"] == 1
    resumed = db.one("SELECT status,resume_count FROM step_runs WHERE id=?", (step_run["id"],))
    assert resumed == {"status": "completed", "resume_count": 1}
    attempts = db.all(
        "SELECT trigger,status FROM step_attempts WHERE step_run_id=?", (step_run["id"],)
    )
    assert attempts == [{"trigger": "resume", "status": "completed"}]


@pytest.mark.asyncio
async def test_event_outbox_replays_monotonic_events_after_cursor() -> None:
    workflow = _workflow("outbox")
    events = EventHub()

    await events.publish(workflow["id"], {"type": "step_started", "step": "comp-code"})
    await events.publish(workflow["id"], {"type": "tool_started", "tool": "read_file"})
    rows = db.all(
        "SELECT id,status,entity,payload FROM event_outbox WHERE workflow_id=? ORDER BY id",
        (workflow["id"],),
    )
    assert [row["entity"] for row in rows] == ["step", "agent"]
    assert all(row["status"] == "published" for row in rows)

    class Socket:
        def __init__(self) -> None:
            self.sent: list[dict] = []

        async def send_json(self, value: dict) -> None:
            self.sent.append(value)

    socket = Socket()
    last_id = await events.replay(workflow["id"], socket, int(rows[0]["id"]))

    assert last_id == int(rows[1]["id"])
    assert len(socket.sent) == 1
    assert socket.sent[0]["event_id"] == int(rows[1]["id"])
    assert socket.sent[0]["cursor"] == str(rows[1]["id"])
