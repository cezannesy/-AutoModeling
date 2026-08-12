from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from amodeling.database import db, now
from amodeling.main import app
from amodeling.schemas import EditorAIRequest, WorkflowCreate
from amodeling.services.code_execution import CleanPythonResult
from amodeling.services.editor_ai import apply_editor_proposal, content_hash, create_editor_proposal, proposal_payload
from amodeling.services.llm import LLMConfig
from amodeling.services.workflow_engine import engine


def _workflow(title: str = "editor provenance") -> dict:
    workflow = engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title=title,
            params={"skip_improvement_loop": True},
            enable_checkpoints=True,
        )
    )
    db.execute(
        "UPDATE workflow_steps SET status='completed',started_at=?,completed_at=? WHERE workflow_id=?",
        (now(), now(), workflow["id"]),
    )
    db.execute(
        "UPDATE workflows SET status='completed',current_step=NULL WHERE id=?", (workflow["id"],)
    )
    return db.workflow(workflow["id"]) or {}


def _proposal(
    workflow_id: str,
    path: str,
    original: str,
    proposed: str,
    *,
    mode: str = "rewrite",
) -> str:
    proposal_id = uuid.uuid4().hex
    db.execute(
        """INSERT INTO editor_proposals(id,workflow_id,file_path,mode,instruction,original_hash,
           original_content,proposed_content,explanation,status,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,'pending',?)""",
        (
            proposal_id,
            workflow_id,
            path,
            mode,
            "change",
            content_hash(original),
            original,
            proposed,
            "changed",
            now(),
        ),
    )
    return proposal_id


def test_proposal_diff_carries_base_and_result_hashes():
    original = "value = 1\n"
    proposed = "value = 2\n"
    payload = proposal_payload(
        {
            "id": "proposal",
            "file_path": "code/main.py",
            "original_hash": content_hash(original),
            "original_content": original,
            "proposed_content": proposed,
        }
    )

    assert payload["original_hash"] == content_hash(original)
    assert payload["proposed_hash"] == content_hash(proposed)
    assert "-value = 1" in payload["diff"]
    assert "+value = 2" in payload["diff"]


def test_applying_code_proposal_snapshots_and_invalidates_all_downstream_outputs():
    workflow = _workflow("code mutation")
    root = Path(workflow["workspace_dir"])
    original = "value = 1\n"
    proposed = "value = 2\n"
    (root / "code" / "main.py").write_text(original, encoding="utf-8")
    (root / "paper" / "main.pdf").write_bytes(b"old pdf")
    old_code = db.record_artifact_version(
        workflow["id"], "code/main.py", content_hash(original), state="committed"
    )
    old_pdf = db.record_artifact_version(
        workflow["id"], "paper/main.pdf", "old-pdf", state="committed"
    )
    workflow_run = db.create_workflow_run(workflow["id"], status="completed")
    figure_step = next(
        step for step in workflow["steps"] if step["skill_name"] == "paper-figure"
    )
    figure_run = db.create_step_run(
        workflow_run["id"],
        "paper-figure",
        workflow_step_id=figure_step["id"],
        status="completed",
    )
    old_chart = db.record_artifact_version(
        workflow["id"],
        "figures/generated-chart.png",
        "old-chart",
        workflow_run_id=workflow_run["id"],
        step_run_id=figure_run["id"],
        state="committed",
    )
    proposal_id = _proposal(workflow["id"], "code/main.py", original, proposed)

    result = apply_editor_proposal(workflow["id"], root, proposal_id)

    assert (root / "code" / "main.py").read_text(encoding="utf-8") == proposed
    assert result["original_hash"] == content_hash(original)
    assert result["content_hash"] == content_hash(proposed)
    assert result["invalidated_steps"] == [
        "paper-figure",
        "paper-figure-html",
        "comp-paper-zh",
        "comp-compile-zh",
    ]
    steps = db.all(
        "SELECT skill_name,status FROM workflow_steps WHERE workflow_id=? ORDER BY step_order",
        (workflow["id"],),
    )
    statuses = {row["skill_name"]: row["status"] for row in steps}
    assert statuses["comp-code"] == "completed"
    assert all(statuses[name] == "pending" for name in result["invalidated_steps"])
    assert db.one("SELECT state FROM artifact_versions WHERE id=?", (old_code["id"],))["state"] == "invalidated"
    assert db.one("SELECT state FROM artifact_versions WHERE id=?", (old_pdf["id"],))["state"] == "invalidated"
    assert db.one("SELECT state FROM artifact_versions WHERE id=?", (old_chart["id"],))["state"] == "invalidated"
    current = db.one(
        """SELECT * FROM artifact_versions WHERE workflow_id=? AND file_path='code/main.py'
           ORDER BY version DESC LIMIT 1""",
        (workflow["id"],),
    )
    assert current and current["state"] == "committed"
    assert current["content_hash"] == content_hash(proposed)
    snapshot = db.one("SELECT * FROM file_versions WHERE id=?", (result["version_id"],))
    assert snapshot and snapshot["content"] == original
    assert (db.workflow(workflow["id"]) or {})["status"] == "pending"


def test_paper_proposal_reopens_citations_and_only_invalidates_later_steps():
    workflow = _workflow("paper mutation")
    root = Path(workflow["workspace_dir"])
    target = root / "paper" / "main.tex"
    original = "\\documentclass{article}\n\\begin{document}Old\\end{document}\n"
    proposed = "\\documentclass{article}\n\\begin{document}New\\end{document}\n"
    target.write_text(original, encoding="utf-8")
    db.execute(
        """INSERT INTO citation_records(id,workflow_id,citation_key,title,status,evidence,user_confirmed,checked_at,created_at)
           VALUES(?,?,?,?,?,'{\"source\":\"crossref\"}',1,?,?)""",
        (uuid.uuid4().hex, workflow["id"], "verified", "Verified", "verified", now(), now()),
    )
    proposal_id = _proposal(workflow["id"], "paper/main.tex", original, proposed)

    result = apply_editor_proposal(workflow["id"], root, proposal_id)

    assert result["invalidated_steps"] == ["comp-compile-zh"]
    statuses = {
        row["skill_name"]: row["status"]
        for row in db.all(
            "SELECT skill_name,status FROM workflow_steps WHERE workflow_id=?", (workflow["id"],)
        )
    }
    assert statuses["comp-paper-zh"] == "completed"
    assert statuses["comp-compile-zh"] == "pending"
    citation = db.one("SELECT * FROM citation_records WHERE workflow_id=?", (workflow["id"],))
    assert citation and citation["status"] == "pending"
    assert citation["checked_at"] is None
    assert citation["user_confirmed"] == 0
    assert json.loads(citation["evidence"]) == {}


def test_editor_routes_return_hash_and_reject_stale_manual_save_with_409():
    workflow = _workflow("manual conflict")
    root = Path(workflow["workspace_dir"])
    target = root / "code" / "main.py"
    target.write_text("value = 1\n", encoding="utf-8")

    with TestClient(app) as client:
        loaded = client.get(
            f"/api/editor/{workflow['id']}/file", params={"path": "code/main.py"}
        )
        assert loaded.status_code == 200
        original_hash = loaded.json()["content_hash"]
        assert original_hash == content_hash("value = 1\n")

        target.write_text("value = 3\n", encoding="utf-8")
        stale = client.put(
            f"/api/editor/{workflow['id']}/file",
            json={"path": "code/main.py", "content": "value = 2\n", "original_hash": original_hash},
        )
        assert stale.status_code == 409
        assert target.read_text(encoding="utf-8") == "value = 3\n"


def test_editor_proposal_apply_route_returns_409_when_base_is_stale():
    workflow = _workflow("proposal conflict")
    root = Path(workflow["workspace_dir"])
    target = root / "code" / "main.py"
    original = "value = 1\n"
    target.write_text(original, encoding="utf-8")
    proposal_id = _proposal(workflow["id"], "code/main.py", original, "value = 2\n")
    target.write_text("value = 3\n", encoding="utf-8")

    with TestClient(app) as client:
        response = client.post(
            f"/api/editor/{workflow['id']}/proposals/{proposal_id}/apply"
        )
    assert response.status_code == 409
    assert target.read_text(encoding="utf-8") == "value = 3\n"


def test_code_fix_apply_runs_isolated_python_and_returns_validation(monkeypatch):
    workflow = _workflow("editor code validation")
    root = Path(workflow["workspace_dir"])
    target = root / "code" / "main.py"
    original = "print('old')\n"
    proposed = "print('new')\n"
    target.write_text(original, encoding="utf-8")
    proposal_id = _proposal(
        workflow["id"], "code/main.py", original, proposed, mode="code_fix"
    )
    observed: dict[str, object] = {}

    async def clean_run(workspace, script_path, policy, **kwargs):
        observed.update(
            workspace=workspace,
            script_path=script_path,
            policy=policy.skill_name,
            kwargs=kwargs,
        )
        return CleanPythonResult(
            returncode=0,
            stdout="clean run passed",
            stderr="",
            changed_paths=("RESULTS.md",),
            output_hashes=(("RESULTS.md", "a" * 64),),
        )

    monkeypatch.setattr("amodeling.services.editor_ai.run_clean_python", clean_run)
    with TestClient(app) as client:
        response = client.post(
            f"/api/editor/{workflow['id']}/proposals/{proposal_id}/apply"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["applied"] is True
    assert payload["validation"]["status"] == "passed"
    assert payload["validation"]["checks"][1]["name"] == "controlled_python_run"
    assert observed == {
        "workspace": root,
        "script_path": "code/main.py",
        "policy": "comp-code",
        "kwargs": {"timeout": 300, "copy_outputs": False},
    }
    assert target.read_text(encoding="utf-8") == proposed
    event = db.one(
        "SELECT * FROM event_log WHERE workflow_id=? AND event_type='editor_validation'",
        (workflow["id"],),
    )
    assert event and json.loads(event["payload"])["validation"]["status"] == "passed"


def test_compile_fix_failure_keeps_applied_change_and_returns_blocking_validation(monkeypatch):
    workflow = _workflow("editor compile validation")
    root = Path(workflow["workspace_dir"])
    target = root / "paper" / "main.tex"
    target.parent.mkdir(parents=True, exist_ok=True)
    original = "\\documentclass{article}\n\\begin{document}Old\\end{document}\n"
    proposed = "\\documentclass{article}\n\\begin{document}New\\end{document}\n"
    target.write_text(original, encoding="utf-8")
    proposal_id = _proposal(
        workflow["id"], "paper/main.tex", original, proposed, mode="compile_fix"
    )

    async def failed_compile(*args, **kwargs):
        raise RuntimeError("PDF layout still has a 24pt horizontal overflow")

    monkeypatch.setattr("amodeling.services.editor_ai.compile_latex", failed_compile)
    with TestClient(app) as client:
        response = client.post(
            f"/api/editor/{workflow['id']}/proposals/{proposal_id}/apply"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False
    assert payload["applied"] is True
    assert payload["validation"]["status"] == "failed"
    assert payload["validation"]["blocking"] is True
    assert "24pt" in payload["validation"]["checks"][1]["message"]
    assert target.read_text(encoding="utf-8") == proposed
    assert db.one("SELECT status FROM editor_proposals WHERE id=?", (proposal_id,))["status"] == "applied"


def test_compile_fix_runs_preflight_compile_and_pdf_review(monkeypatch):
    workflow = _workflow("editor compile success")
    root = Path(workflow["workspace_dir"])
    target = root / "paper" / "main.tex"
    target.parent.mkdir(parents=True, exist_ok=True)
    original = "\\documentclass{article}\n\\begin{document}Old\\end{document}\n"
    proposed = "\\documentclass{article}\n\\begin{document}New\\end{document}\n"
    target.write_text(original, encoding="utf-8")
    proposal_id = _proposal(
        workflow["id"], "paper/main.tex", original, proposed, mode="compile_fix"
    )
    observed: dict[str, object] = {}

    async def successful_compile(workspace, *, english, max_pages):
        observed.update(workspace=workspace, english=english, max_pages=max_pages)
        paper = workspace / "paper"
        (paper / "main.pdf").write_bytes(b"%PDF" + b"x" * 1200)
        (paper / "COMPILE_REPORT.md").write_text("passed", encoding="utf-8")
        (paper / "LATEX_PREFLIGHT_REPORT.md").write_text("passed", encoding="utf-8")

    monkeypatch.setattr("amodeling.services.editor_ai.compile_latex", successful_compile)
    with TestClient(app) as client:
        response = client.post(
            f"/api/editor/{workflow['id']}/proposals/{proposal_id}/apply"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["validation"]["checks"][1]["name"] == "latex_compile_and_pdf_review"
    assert payload["validation"]["checks"][1]["details"]["pdf_bytes"] == 1204
    assert observed == {
        "workspace": root,
        "english": False,
        "max_pages": workflow["params"]["max_pages"],
    }


def test_citation_fix_rebuilds_ledger_and_blocks_unverified_records(monkeypatch):
    workflow = _workflow("editor citation validation")
    root = Path(workflow["workspace_dir"])
    target = root / "paper" / "references.bib"
    target.parent.mkdir(parents=True, exist_ok=True)
    original = "@article{old, title={Old}}\n"
    proposed = "@article{new, title={Unverified Study}}\n"
    target.write_text(original, encoding="utf-8")
    proposal_id = _proposal(
        workflow["id"], "paper/references.bib", original, proposed, mode="citation_fix"
    )
    stale_id = uuid.uuid4().hex
    db.execute(
        """INSERT INTO citation_records(
           id,workflow_id,citation_key,title,status,created_at)
           VALUES(?,?,?,?,?,?)""",
        (stale_id, workflow["id"], "old", "Old", "verified", now()),
    )

    async def unresolved_citations(*args, **kwargs):
        record = {
            "citation_key": "new",
            "title": "Unverified Study",
            "status": "unverified",
        }
        return {"records": [record], "unresolved": [record], "unavailable": True}

    monkeypatch.setattr("amodeling.services.editor_ai.verify_citations", unresolved_citations)
    with TestClient(app) as client:
        response = client.post(
            f"/api/editor/{workflow['id']}/proposals/{proposal_id}/apply"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False
    assert payload["applied"] is True
    assert payload["validation"]["status"] == "blocked"
    details = payload["validation"]["checks"][1]["details"]
    assert details["unresolved"][0]["citation_key"] == "new"
    assert details["providers_unavailable"] is True
    assert target.read_text(encoding="utf-8") == proposed
    assert db.one("SELECT status FROM citation_records WHERE id=?", (stale_id,))["status"] == "deleted"


def test_rewrite_with_invalid_json_is_applied_but_not_reported_as_success():
    workflow = _workflow("editor syntax validation")
    root = Path(workflow["workspace_dir"])
    target = root / "metadata.json"
    original = '{"valid": true}\n'
    proposed = '{"broken": }\n'
    target.write_text(original, encoding="utf-8")
    proposal_id = _proposal(workflow["id"], "metadata.json", original, proposed)

    with TestClient(app) as client:
        response = client.post(
            f"/api/editor/{workflow['id']}/proposals/{proposal_id}/apply"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False
    assert payload["applied"] is True
    assert payload["validation"]["status"] == "failed"
    assert payload["validation"]["checks"][0]["name"] == "basic_syntax"
    assert target.read_text(encoding="utf-8") == proposed


def test_validation_audit_failure_does_not_make_applied_proposal_look_retryable(monkeypatch):
    workflow = _workflow("editor audit persistence")
    root = Path(workflow["workspace_dir"])
    target = root / "notes.md"
    original = "old\n"
    proposed = "new\n"
    target.write_text(original, encoding="utf-8")
    proposal_id = _proposal(workflow["id"], "notes.md", original, proposed)

    def failed_persistence(*args, **kwargs):
        raise RuntimeError("database audit unavailable")

    monkeypatch.setattr(
        "amodeling.services.editor_ai._persist_editor_validation", failed_persistence
    )
    with TestClient(app) as client:
        response = client.post(
            f"/api/editor/{workflow['id']}/proposals/{proposal_id}/apply"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["applied"] is True
    assert payload["ok"] is False
    assert payload["validation"]["checks"][-1]["name"] == "validation_audit_persistence"
    assert target.read_text(encoding="utf-8") == proposed
    assert db.one("SELECT status FROM editor_proposals WHERE id=?", (proposal_id,))["status"] == "applied"


@pytest.mark.asyncio
async def test_full_file_ai_edit_rejects_truncated_source(monkeypatch, tmp_path: Path):
    target = tmp_path / "paper" / "main.tex"
    target.parent.mkdir(parents=True)
    target.write_text("x" * 20_000, encoding="utf-8")
    monkeypatch.setattr(
        "amodeling.services.editor_ai.resolve_llm_config",
        lambda *_, **__: LLMConfig(
            base_url="https://example.test/v1/chat/completions",
            api_key="test",
            model="test",
            custom_headers={},
            context_window=12_000,
            max_output_tokens=1_000,
        ),
    )

    with pytest.raises(ValueError, match="too large"):
        await create_editor_proposal(
            "workflow",
            tmp_path,
            EditorAIRequest(
                path="paper/main.tex",
                instruction="rewrite",
                mode="rewrite",
            ),
        )
