from __future__ import annotations

import io
import json
import uuid
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from amodeling.database import db, now
from amodeling.main import app
from amodeling.services import project_archive


API_KEY = "test-archive-key-0123456789abcdef"


def _create(client: TestClient, title: str = "archive") -> dict:
    response = client.post(
        "/api/workflows",
        json={
            "template": "comp_cumcm",
            "title": title,
            "params": {"skip_improvement_loop": True},
            "enable_checkpoints": True,
        },
    )
    assert response.status_code == 201
    return response.json()


def _seed_audit_records(workflow: dict) -> None:
    workflow_id = workflow["id"]
    workflow_run = db.create_workflow_run(workflow_id, status="completed", input_hash="input")
    step_run = db.create_step_run(
        workflow_run["id"],
        "comp-modeling",
        workflow_step_id=workflow["steps"][1]["id"],
        status="completed",
        input_hash="step-input",
    )
    db.execute(
        "UPDATE step_runs SET output_hash=?,completed_at=? WHERE id=?",
        ("step-output", now(), step_run["id"]),
    )
    db.record_artifact_version(
        workflow_id,
        "MODELING_REPORT.md",
        "a" * 64,
        workflow_run_id=workflow_run["id"],
        step_run_id=step_run["id"],
        size_bytes=12,
        state="committed",
    )
    revision = db.create_step_revision(
        workflow_id,
        "comp-modeling",
        "revise",
        run_id=step_run["id"],
        feedback="Add a sensitivity check",
    )
    db.add_checkpoint_feedback(revision["id"], "Add a sensitivity check")

    db.execute(
        "INSERT INTO editor_messages(workflow_id,role,message_type,content,metadata,created_at) "
        "VALUES(?,'editor','assistant',?,?,?)",
        (
            workflow_id,
            f"Never export Bearer {API_KEY}",
            json.dumps({"authorization": f"Bearer {API_KEY}"}),
            now(),
        ),
    )
    db.execute(
        "INSERT INTO quality_issues(id,workflow_id,round,category,severity,status,evidence,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (f"quality_{uuid.uuid4().hex}", workflow_id, 1, "numeric", "P1", "open", "Mismatch", now()),
    )
    db.execute(
        "INSERT INTO citation_records(id,workflow_id,citation_key,title,authors,status,sources,evidence,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (
            f"citation_{uuid.uuid4().hex}",
            workflow_id,
            "smith2024",
            "Verified article",
            "[]",
            "verified",
            "[]",
            "{}",
            now(),
        ),
    )


def _zip_names_and_data(raw: bytes) -> tuple[list[str], dict[str, bytes]]:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = archive.namelist()
        return names, {name: archive.read(name) for name in names if not name.endswith("/")}


def test_export_is_versioned_redacted_and_excludes_execution_internals() -> None:
    with TestClient(app) as client:
        workflow = _create(client)
        root = Path(workflow["workspace_dir"])
        (root / "MODELING_REPORT.md").write_text("model", encoding="utf-8")
        (root / "code" / "secret.py").write_text(f'API_KEY = "{API_KEY}"\n', encoding="utf-8")
        (root / ".env").write_text(f"OPENAI_API_KEY={API_KEY}\n", encoding="utf-8")
        (root / ".mas" / "handoffs").mkdir(parents=True)
        (root / ".mas" / "handoffs" / "modeling.json").write_text("{}", encoding="utf-8")
        for internal in ("overlays", "commits", "backups"):
            target = root / ".mas" / internal / "run" / "private.txt"
            target.parent.mkdir(parents=True)
            target.write_text(API_KEY, encoding="utf-8")
        _seed_audit_records(workflow)

        response = client.get(f"/api/workflows/{workflow['id']}/export")
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/zip"
        names, data = _zip_names_and_data(response.content)

        assert "workflow.json" in names
        assert "archive_manifest.json" in names
        assert "workspace/.mas/handoffs/modeling.json" in names
        assert not any(name.startswith("workspace/.mas/overlays/") for name in names)
        assert not any(name.startswith("workspace/.mas/commits/") for name in names)
        assert not any(name.startswith("workspace/.mas/backups/") for name in names)
        assert "workspace/.env" not in names
        assert API_KEY.encode() not in b"\n".join(data.values())
        assert b"<redacted>" in data["workspace/code/secret.py"]

        manifest = json.loads(data["archive_manifest.json"])
        assert manifest["format"] == "amodeling-project"
        assert manifest["schema_version"] == 3
        for required in (
            "workflow_runs",
            "step_runs",
            "checkpoint_feedback",
            "artifact_versions",
            "quality_issues",
            "citation_records",
            "editor_messages",
        ):
            assert required in manifest["records"]
            assert manifest["records"][required]["sha256"]
        assert manifest["records"]["editor_messages"]["count"] == 1


def test_new_archive_import_restores_workspace_and_audit_history() -> None:
    with TestClient(app) as client:
        source = _create(client, "round trip")
        root = Path(source["workspace_dir"])
        (root / "MODELING_REPORT.md").write_text("round-trip", encoding="utf-8")
        _seed_audit_records(source)
        exported = client.get(f"/api/workflows/{source['id']}/export")
        assert exported.status_code == 200

        imported_response = client.post(
            "/api/workflows/import",
            files={"file": ("project.zip", exported.content, "application/zip")},
        )
        assert imported_response.status_code == 201, imported_response.text
        imported = imported_response.json()
        assert imported["id"] != source["id"]
        imported_root = Path(imported["workspace_dir"])
        assert (imported_root / "MODELING_REPORT.md").read_text(encoding="utf-8") == "round-trip"
        assert db.one("SELECT COUNT(*) AS n FROM workflow_runs WHERE workflow_id=?", (imported["id"],))["n"] == 1
        assert db.one("SELECT COUNT(*) AS n FROM step_revisions WHERE workflow_id=?", (imported["id"],))["n"] == 1
        assert db.one("SELECT COUNT(*) AS n FROM checkpoint_feedback cf JOIN step_revisions sr ON sr.id=cf.revision_id WHERE sr.workflow_id=?", (imported["id"],))["n"] == 1
        assert db.one("SELECT COUNT(*) AS n FROM artifact_versions WHERE workflow_id=?", (imported["id"],))["n"] == 1
        assert db.one("SELECT COUNT(*) AS n FROM quality_issues WHERE workflow_id=?", (imported["id"],))["n"] == 1
        assert db.one("SELECT COUNT(*) AS n FROM citation_records WHERE workflow_id=?", (imported["id"],))["n"] == 1
        message = db.one("SELECT content FROM editor_messages WHERE workflow_id=?", (imported["id"],))
        assert message and API_KEY not in message["content"]


def test_legacy_archive_remains_importable() -> None:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "workflow.json",
            json.dumps(
                {
                    "template": "comp_cumcm",
                    "title": "legacy",
                    "params": {"skip_improvement_loop": True},
                    "enable_checkpoints": False,
                }
            ),
        )
        archive.writestr("workspace/user_data/legacy.txt", "legacy data")

    with TestClient(app) as client:
        response = client.post(
            "/api/workflows/import",
            files={"file": ("legacy.zip", output.getvalue(), "application/zip")},
        )
        assert response.status_code == 201, response.text
        workflow = response.json()
        assert (Path(workflow["workspace_dir"]) / "user_data" / "legacy.txt").read_text() == "legacy data"


@pytest.mark.parametrize(
    "unsafe_name",
    ["workspace/../escaped.txt", "/workspace/absolute.txt", "C:/workspace/drive.txt", "workspace/CON/file.txt"],
)
def test_import_rejects_unsafe_paths_without_creating_workflow(unsafe_name: str) -> None:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("workflow.json", json.dumps({"template": "comp_cumcm", "title": "unsafe"}))
        archive.writestr(unsafe_name, "bad")

    with TestClient(app) as client:
        before = db.one("SELECT COUNT(*) AS n FROM workflows")["n"]
        response = client.post(
            "/api/workflows/import",
            files={"file": ("unsafe.zip", output.getvalue(), "application/zip")},
        )
        assert response.status_code == 400
        assert db.one("SELECT COUNT(*) AS n FROM workflows")["n"] == before


def test_import_rejects_case_insensitive_duplicate_paths() -> None:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("workflow.json", json.dumps({"template": "comp_cumcm", "title": "dupe"}))
        archive.writestr("workspace/Result.txt", "one")
        archive.writestr("workspace/result.txt", "two")
    with TestClient(app) as client:
        response = client.post(
            "/api/workflows/import",
            files={"file": ("duplicate.zip", output.getvalue(), "application/zip")},
        )
        assert response.status_code == 400
        assert "duplicate Windows path" in response.text


def test_import_rejects_compression_bomb_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(project_archive, "MAX_COMPRESSION_RATIO", 10.0)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("workflow.json", json.dumps({"template": "comp_cumcm", "title": "bomb"}))
        archive.writestr("workspace/zeros.bin", b"0" * 1_000_000)
    with TestClient(app) as client:
        response = client.post(
            "/api/workflows/import",
            files={"file": ("bomb.zip", output.getvalue(), "application/zip")},
        )
        assert response.status_code == 413
        assert "compression ratio" in response.text


def test_import_rejects_manifest_hash_tampering() -> None:
    with TestClient(app) as client:
        workflow = _create(client, "hash")
        root = Path(workflow["workspace_dir"])
        (root / "RESULTS.md").write_text("authentic", encoding="utf-8")
        exported = client.get(f"/api/workflows/{workflow['id']}/export").content

        tampered = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(exported)) as source, zipfile.ZipFile(tampered, "w") as target:
            for info in source.infolist():
                data = source.read(info)
                if info.filename == "workspace/RESULTS.md":
                    data = b"inauthent"
                target.writestr(info.filename, data)
        before = db.one("SELECT COUNT(*) AS n FROM workflows")["n"]
        response = client.post(
            "/api/workflows/import",
            files={"file": ("tampered.zip", tampered.getvalue(), "application/zip")},
        )
        assert response.status_code == 400
        assert "hash mismatch" in response.text
        assert db.one("SELECT COUNT(*) AS n FROM workflows")["n"] == before


def test_import_rejects_member_omitted_from_versioned_manifest() -> None:
    with TestClient(app) as client:
        workflow = _create(client, "unlisted")
        exported = client.get(f"/api/workflows/{workflow['id']}/export").content

        altered = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(exported)) as source, zipfile.ZipFile(altered, "w") as target:
            for info in source.infolist():
                target.writestr(info.filename, source.read(info))
            target.writestr("workspace/unlisted.py", "print('not inventoried')")
        before = db.one("SELECT COUNT(*) AS n FROM workflows")["n"]
        response = client.post(
            "/api/workflows/import",
            files={"file": ("unlisted.zip", altered.getvalue(), "application/zip")},
        )
        assert response.status_code == 400
        assert "does not inventory every project member" in response.text
        assert db.one("SELECT COUNT(*) AS n FROM workflows")["n"] == before


def test_import_stream_enforces_upload_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(project_archive, "MAX_UPLOAD_BYTES", 32)
    with TestClient(app) as client:
        response = client.post(
            "/api/workflows/import",
            files={"file": ("large.zip", b"x" * 64, "application/zip")},
        )
        assert response.status_code == 413
        assert "upload limit" in response.text


def test_failed_record_restore_removes_database_row_and_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(app) as client:
        source = _create(client, "rollback source")
        _seed_audit_records(source)
        exported = client.get(f"/api/workflows/{source['id']}/export").content
        before_ids = {row["id"] for row in db.all("SELECT id FROM workflows")}
        before_dirs = {path.name for path in project_archive.settings.workspaces_dir.iterdir() if path.is_dir()}

        def fail_restore(*_args, **_kwargs):
            raise project_archive.ArchiveError("injected restore failure")

        monkeypatch.setattr(project_archive, "restore_records", fail_restore)
        response = client.post(
            "/api/workflows/import",
            files={"file": ("rollback.zip", exported, "application/zip")},
        )
        assert response.status_code == 400
        assert {row["id"] for row in db.all("SELECT id FROM workflows")} == before_ids
        after_dirs = {path.name for path in project_archive.settings.workspaces_dir.iterdir() if path.is_dir()}
        assert after_dirs == before_dirs
