from __future__ import annotations

import os
from pathlib import Path

from fastapi.testclient import TestClient

from amodeling.database import db
from amodeling.main import app
from amodeling.services.execution_runtime import StepOverlay
from amodeling.services.policy import policy_for_step


def test_health_templates_and_workflow_contract():
    with TestClient(app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["ok"] is True

        templates = client.get("/api/templates")
        assert templates.status_code == 200
        assert len(templates.json()["templates"]) == 22
        cumcm_template = next(item for item in templates.json()["templates"] if item["id"] == "comp_cumcm")
        assert cumcm_template["default_params"]["skip_improvement_loop"] is False
        assert cumcm_template["params_schema"]["properties"]["output_format"]["enum"] == ["pdf", "docx"]

        created = client.post(
            "/api/workflows",
            json={
                "template": "comp_cumcm",
                "title": "API contract",
                "params": {"skip_improvement_loop": True, "flowchart_engine": "html"},
                "enable_checkpoints": True,
            },
        )
        assert created.status_code == 201
        workflow = created.json()
        assert workflow["template"] == "comp_cumcm"
        assert workflow["steps"][4]["skill_name"] == "paper-figure-html"
        assert workflow["params"]["output_format"] == "pdf"
        assert workflow["params"]["document_contract_version"] == 2
        assert workflow["params"]["max_pages"] == 20
        assert workflow["params"]["min_figures"] == 5
        assert workflow["params"]["min_tables"] == 5
        assert workflow["params"]["checkpoint_timeout_seconds"] == 600

        fetched = client.get(f"/api/workflows/{workflow['id']}")
        assert fetched.status_code == 200
        assert fetched.json()["title"] == "API contract"
        view = client.get(f"/api/v2/workflows/{workflow['id']}/view")
        assert view.status_code == 200
        assert view.json()["workflow"]["id"] == workflow["id"]
        assert view.json()["counts"] == {
            "agent_sessions": 0,
            "running_agents": 0,
            "open_quality": 0,
            "unresolved_citations": 0,
            "artifacts": 0,
        }
        assert "last_activity_at" in view.json()
        listed = client.get("/api/workflows").json()["workflows"]
        listed_workflow = next(item for item in listed if item["id"] == workflow["id"])
        assert len(listed_workflow["steps"]) == len(workflow["steps"])


def test_invalid_template_is_rejected():
    with TestClient(app) as client:
        response = client.post("/api/workflows", json={"template": "unknown", "title": "bad"})
        assert response.status_code == 400


def test_invalid_template_parameters_are_rejected_before_workspace_creation():
    with TestClient(app) as client:
        before = len(client.get("/api/workflows").json()["workflows"])
        response = client.post(
            "/api/workflows",
            json={
                "template": "comp_cumcm",
                "title": "invalid params",
                "params": {"output_format": "odt", "max_pages": 999},
            },
        )
        assert response.status_code == 422
        assert len(client.get("/api/workflows").json()["workflows"]) == before


def test_legacy_improvement_flag_is_normalized_on_create():
    with TestClient(app) as client:
        response = client.post(
            "/api/workflows",
            json={
                "template": "comp_mcm",
                "title": "legacy params",
                "params": {"improvement_enabled": False, "output_format": "DOCX"},
            },
        )
        assert response.status_code == 201
        workflow = response.json()
        assert workflow["params"]["skip_improvement_loop"] is True
        assert "improvement_enabled" not in workflow["params"]
        assert len(workflow["steps"]) == 8
        assert workflow["steps"][-1]["skill_name"] == "docx-export"


def test_workflow_logs_support_order_and_bidirectional_cursors():
    with TestClient(app) as client:
        workflow = client.post(
            "/api/workflows",
            json={"template": "comp_cumcm", "title": "log cursors"},
        ).json()
        for number in range(1, 7):
            db.add_log(workflow["id"], None, "info", f"log-{number}")

        legacy = client.get(f"/api/workflows/{workflow['id']}/logs?limit=3")
        assert legacy.status_code == 200
        assert [row["message"] for row in legacy.json()["logs"]] == ["log-4", "log-5", "log-6"]

        descending = client.get(
            f"/api/workflows/{workflow['id']}/logs?limit=3&order=desc"
        )
        assert descending.status_code == 200
        assert [row["message"] for row in descending.json()["logs"]] == [
            "log-6",
            "log-5",
            "log-4",
        ]
        oldest_visible_id = descending.json()["logs"][-1]["id"]

        older = client.get(
            f"/api/workflows/{workflow['id']}/logs"
            f"?limit=2&order=desc&before_id={oldest_visible_id}"
        )
        assert [row["message"] for row in older.json()["logs"]] == ["log-3", "log-2"]

        first_id = legacy.json()["logs"][0]["id"]
        incremental = client.get(
            f"/api/workflows/{workflow['id']}/logs?order=asc&after_id={first_id}"
        )
        assert [row["message"] for row in incremental.json()["logs"]] == [
            "log-5",
            "log-6",
        ]
        legacy_cursor = client.get(
            f"/api/workflows/{workflow['id']}/logs?order=asc&after={first_id}"
        )
        assert legacy_cursor.json()["logs"] == incremental.json()["logs"]


def test_workflow_logs_reject_invalid_order():
    with TestClient(app) as client:
        workflow = client.post(
            "/api/workflows",
            json={"template": "comp_cumcm", "title": "bad log order"},
        ).json()
        response = client.get(f"/api/workflows/{workflow['id']}/logs?order=newest")
        assert response.status_code == 422


def test_non_secret_settings_are_persisted():
    with TestClient(app) as client:
        updated = client.put("/api/settings", json={"settings": {"disclaimer_v1_accepted": "accepted"}})
        assert updated.status_code == 200
        assert client.get("/api/settings").json()["settings"]["disclaimer_v1_accepted"] == "accepted"


def test_draft_artifacts_only_include_files_changed_from_authoritative_workspace():
    with TestClient(app) as client:
        workflow = client.post(
            "/api/workflows",
            json={
                "template": "comp_cumcm",
                "title": "draft artifact delta",
                "params": {"skip_improvement_loop": True},
            },
        ).json()
        root = Path(workflow["workspace_dir"])
        (root / "same.txt").write_text("same", encoding="utf-8")
        (root / "mtime.txt").write_text("base", encoding="utf-8")
        (root / "size.txt").write_text("short", encoding="utf-8")
        formal_mtime_ns = (root / "mtime.txt").stat().st_mtime_ns

        workflow_run = db.create_workflow_run(workflow["id"], status="paused")
        step = workflow["steps"][2]
        step_run = db.create_step_run(
            workflow_run["id"],
            step["skill_name"],
            step_run_id="draft-run",
            workflow_step_id=step["id"],
            status="interrupted",
            overlay_dir=str(root / ".mas" / "overlays" / "draft-run"),
        )
        overlay = StepOverlay(
            root,
            step_run["id"],
            policy_for_step(step["skill_name"], step["output_files"]),
        )
        view = overlay.prepare()
        (view / "size.txt").write_text("a different size", encoding="utf-8")
        (view / "mtime.txt").write_text("edit", encoding="utf-8")
        os.utime(
            view / "mtime.txt",
            ns=(formal_mtime_ns + 2_000_000_000, formal_mtime_ns + 2_000_000_000),
        )
        (view / "draft-only.txt").write_text("new", encoding="utf-8")

        response = client.get(f"/api/workflows/{workflow['id']}/artifacts/drafts")

        assert response.status_code == 200
        payload = response.json()
        assert payload["step_run_id"] == step_run["id"]
        assert payload["step_name"] == step["skill_name"]
        assert payload["status"] == "interrupted"
        assert {item["path"] for item in payload["artifacts"]} == {
            "draft-only.txt",
            "mtime.txt",
            "size.txt",
        }
