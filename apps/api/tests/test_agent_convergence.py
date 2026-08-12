from __future__ import annotations

import json
import hashlib
from pathlib import Path

import pytest

from amodeling.database import db
from amodeling.services.workflow_engine import _validate_authoritative_execution_receipt


def _persisted_execution() -> tuple[dict, dict]:
    result_text = json.dumps(
        {
            "exit_code": 0,
            "clean_workspace": True,
            "changed_paths": ["RESULTS.md", "figures/all_results.json"],
        }
    )
    result_hash = hashlib.sha256(result_text.encode("utf-8")).hexdigest()
    row = {
        "id": "tool-authoritative",
        "workflow_id": "wf",
        "step_run_id": "step-run",
        "execution_sequence": 7,
        "tool_name": "run_python",
        "status": "completed",
        "arguments": json.dumps(
            {"path": "code/main.py", "args": ["--seed", "42"]}
        ),
        "result_text": result_text,
        "result_hash": result_hash,
    }
    receipt = {
        "schema_version": 1,
        "tool_execution_id": row["id"],
        "entrypoint": "code/main.py",
        "args": ["--seed", "42"],
        "exit_code": 0,
        "clean_workspace": True,
        "changed_paths": ["RESULTS.md", "figures/all_results.json"],
        "mutation_revision": 1,
        "result_hash": result_hash,
    }
    return row, receipt


def test_receipt_validation_does_not_launch_a_second_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row, receipt = _persisted_execution()
    monkeypatch.setattr(db, "one", lambda *_args, **_kwargs: row)
    monkeypatch.setattr(db, "all", lambda *_args, **_kwargs: [])

    def forbidden_second_run(*_args, **_kwargs):
        raise AssertionError("receipt validation must not launch run_clean_python")

    monkeypatch.setattr(
        "amodeling.services.code_execution.run_clean_python",
        forbidden_second_run,
    )

    validated = _validate_authoritative_execution_receipt("wf", "step-run", receipt)

    assert validated == receipt


def test_persisted_code_mutation_after_receipt_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row, receipt = _persisted_execution()
    monkeypatch.setattr(db, "one", lambda *_args, **_kwargs: row)
    monkeypatch.setattr(
        db,
        "all",
        lambda *_args, **_kwargs: [
            {
                "execution_sequence": 8,
                "tool_name": "replace_text",
                "arguments": json.dumps({"path": "code/solver.py"}),
            }
        ],
    )

    with pytest.raises(RuntimeError, match="Code changed after"):
        _validate_authoritative_execution_receipt("wf", "step-run", receipt)
