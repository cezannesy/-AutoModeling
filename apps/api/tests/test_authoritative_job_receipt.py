from __future__ import annotations

import json
import uuid

from amodeling.database import db, now
from amodeling.schemas import WorkflowCreate
from amodeling.services.sdk_runtime import _authoritative_receipt
from amodeling.services.workflow_engine import _validate_authoritative_execution_receipt, engine


def _tool_row(workflow_id, step_run_id, name, arguments, result, status="completed", result_hash=None):
    tid = f"texec_{uuid.uuid4().hex}"
    db.execute(
        "INSERT INTO tool_executions(id,workflow_id,step_run_id,tool_name,arguments,status,"
        "result_text,result_hash,idempotency_key,created_at,started_at,completed_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, workflow_id, step_run_id, name, json.dumps(arguments), status,
         json.dumps(result), result_hash or uuid.uuid4().hex, uuid.uuid4().hex, now(), now(), now()),
    )
    return tid


def _seed_workflow():
    # tool_executions has FK to workflows(id) [NOT NULL] and step_runs(id), so
    # create real rows via the engine/DB helpers, then hang tool rows off them.
    workflow = engine.create(
        WorkflowCreate(template="comp_cumcm", title="权威回执测试",
                       params={"skip_improvement_loop": True, "validation_mode": "fast"})
    )
    run = db.create_workflow_run(workflow["id"], status="running")
    step = next(s for s in workflow["steps"] if s["skill_name"] == "comp-code")
    step_run = db.create_step_run(
        run["id"], "comp-code", workflow_step_id=step["id"], status="running",
    )
    return workflow["id"], step_run["id"]


def test_background_job_execution_is_authoritative_when_sync_run_python_timed_out(seeded_user_connection):
    wid, srid = _seed_workflow()
    step = {"skill_name": "comp-code", "run_id": srid}
    # 1) sync run_python for code/main.py TIMED OUT → failed row (the real case)
    _tool_row(wid, srid, "run_python", {"path": "code/main.py", "timeout": 600},
              {"error": "Clean Python execution timed out"}, status="failed")
    # gate finds nothing yet
    assert _authoritative_receipt(step) is None
    # 2) agent falls back to a background job that completes exit 0
    _tool_row(wid, srid, "start_python_job", {"path": "code/main.py", "timeout": 1200},
              {"job_id": "job_abc", "status": "running"})
    _tool_row(wid, srid, "poll_python_job", {"job_id": "job_abc", "wait_seconds": 240},
              {"job_id": "job_abc", "status": "completed", "exit_code": 0, "changed_paths": ["RESULTS.md"]})

    receipt = _authoritative_receipt(step)
    assert receipt is not None and receipt["execution_kind"] == "background_job"
    # and the engine validator ACCEPTS it (no exception)
    validated = _validate_authoritative_execution_receipt(wid, srid, receipt)
    assert validated["execution_kind"] == "background_job"


def test_background_job_still_rejected_if_exit_nonzero(seeded_user_connection):
    wid, srid = _seed_workflow()
    step = {"skill_name": "comp-code", "run_id": srid}
    _tool_row(wid, srid, "start_python_job", {"path": "code/main.py"}, {"job_id": "job_x", "status": "running"})
    _tool_row(wid, srid, "poll_python_job", {"job_id": "job_x"},
              {"job_id": "job_x", "status": "failed", "exit_code": 1})
    assert _authoritative_receipt(step) is None


def test_background_job_rejected_if_it_ran_a_different_script(seeded_user_connection):
    wid, srid = _seed_workflow()
    step = {"skill_name": "comp-code", "run_id": srid}
    _tool_row(wid, srid, "start_python_job", {"path": "code/scratch.py"}, {"job_id": "job_y", "status": "running"})
    _tool_row(wid, srid, "poll_python_job", {"job_id": "job_y"},
              {"job_id": "job_y", "status": "completed", "exit_code": 0})
    assert _authoritative_receipt(step) is None


def test_sync_run_python_receipt_still_works(seeded_user_connection):
    wid, srid = _seed_workflow()
    step = {"skill_name": "comp-code", "run_id": srid}
    rid = _tool_row(wid, srid, "run_python", {"path": "code/main.py", "args": []},
                    {"exit_code": 0, "clean_workspace": True, "changed_paths": []})
    receipt = _authoritative_receipt(step)
    assert receipt is not None and receipt["execution_kind"] == "run_python"
    validated = _validate_authoritative_execution_receipt(wid, srid, receipt)
    assert validated["exit_code"] == 0
