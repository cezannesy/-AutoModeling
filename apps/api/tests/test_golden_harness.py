from __future__ import annotations

import copy
import contextlib
import hashlib
import importlib.util
import json
import sqlite3
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parents[3]
RUNNER_PATH = ROOT / "scripts" / "golden_runner.py"
SPEC = importlib.util.spec_from_file_location("amodeling_golden_runner", RUNNER_PATH)
assert SPEC and SPEC.loader
golden = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = golden
SPEC.loader.exec_module(golden)


def _contract() -> dict[str, Any]:
    return golden.load_contract(ROOT / "tests" / "golden" / "golden-case.json")


def _fixture_archive(tmp_path: Path, contract: dict[str, Any], *, unsafe: bool = False) -> Path:
    archive = tmp_path / "fixture.zip"
    prefix = contract["source"]["archive_prefix"]
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for index, member in enumerate(contract["source"]["required_members"]):
            bundle.writestr(prefix + member, f"fixture-{index}".encode())
        if unsafe:
            bundle.writestr("../outside.txt", b"must never be extracted")
    contract["source"]["archive_sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    contract["source"]["archive_url"] = "https://www.mcm.edu.cn/fixture.zip"
    return archive


def test_frozen_golden_contract_enables_strict_real_improvement() -> None:
    contract = _contract()
    assert contract["title"] == "2024 国赛 C 题 - 农作物的种植策略"
    assert contract["params"]["validation_mode"] == "strict"
    assert contract["params"]["skip_improvement_loop"] is False
    assert contract["params"]["improvement_rounds"] == 2
    assert contract["params"]["checkpoint_timeout_seconds"] == 600
    assert contract["expected_steps"][-1] == "auto-paper-improvement-loop"
    assert contract["minimum_verified_citations"] >= 1


def test_official_input_extraction_is_hash_checked_and_manifested(tmp_path: Path) -> None:
    contract = copy.deepcopy(_contract())
    archive = _fixture_archive(tmp_path, contract)
    destination = tmp_path / "prepared" / "input"

    manifest = golden.prepare_official_input(contract, destination, archive)

    assert manifest["archive_sha256"] == contract["source"]["archive_sha256"]
    assert [item["path"] for item in manifest["files"]] == contract["source"][
        "required_members"
    ]
    assert golden.require_prepared_input(contract, destination)["case_id"] == "cumcm-2024-c"
    second = golden.prepare_official_input(contract, destination, archive)
    assert second["archive_sha256"] == manifest["archive_sha256"]


def test_official_input_rejects_zip_traversal_before_extraction(tmp_path: Path) -> None:
    contract = copy.deepcopy(_contract())
    archive = _fixture_archive(tmp_path, contract, unsafe=True)
    destination = tmp_path / "prepared" / "input"

    with pytest.raises(golden.GoldenError, match="Unsafe ZIP member"):
        golden.prepare_official_input(contract, destination, archive)

    assert not (tmp_path / "outside.txt").exists()
    assert not destination.exists()


def test_citation_checkpoint_is_never_automatically_resolved() -> None:
    with pytest.raises(golden.CitationCheckpointError, match="explicit human review"):
        golden.checkpoint_action(
            {"id": 9, "checkpoint_type": "citation_verification", "step_name": "paper"}
        )
    action, data = golden.checkpoint_action(
        {"id": 4, "checkpoint_type": "approve", "step_name": "comp-code"}
    )
    assert action == "approve"
    assert data["checkpoint_id"] == 4


def _saved_connection_database(
    data_dir: Path, *, connection_count: int = 1, encrypted_key: str = "dpapi:opaque-test"
) -> Path:
    database = data_dir / "db" / "studio.db"
    database.parent.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(database)) as connection:
        connection.executescript(
            """
            CREATE TABLE connection_profiles (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                base_url TEXT NOT NULL,
                api_key_encrypted TEXT NOT NULL,
                default_model TEXT NOT NULL,
                custom_headers TEXT NOT NULL,
                timeout INTEGER NOT NULL,
                protocol_mode TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                context_window INTEGER NOT NULL,
                max_concurrency INTEGER NOT NULL,
                requests_per_minute INTEGER NOT NULL,
                tokens_per_minute INTEGER NOT NULL
            );
            CREATE TABLE settings (key TEXT PRIMARY KEY,value TEXT NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE private_project_marker (value TEXT NOT NULL);
            INSERT INTO private_project_marker(value) VALUES('must-not-be-copied');
            """
        )
        for index in range(connection_count):
            connection.execute(
                "INSERT INTO connection_profiles VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"saved-{index}",
                    f"Saved {index}",
                    "https://gateway.example/v1",
                    encrypted_key,
                    "gpt-test",
                    '{"X-Test":"opaque-header"}',
                    300,
                    "auto",
                    f"2026-01-0{index + 1}T00:00:00+00:00",
                    f"2026-01-0{index + 1}T00:00:00+00:00",
                    65536,
                    2,
                    0,
                    0,
                ),
            )
        connection.row_factory = sqlite3.Row
        selected = dict(
            connection.execute(
                "SELECT * FROM connection_profiles WHERE id='saved-0'"
            ).fetchone()
        )
        key = golden._capability_key(selected)
        connection.execute(
            "INSERT INTO settings VALUES(?,?,?)",
            (key, '{"preferred_protocol":"chat_native_serial"}', "2026-01-01"),
        )
        connection.commit()
    return database


@pytest.mark.skipif(golden.os.name != "nt", reason="DPAPI reuse is Windows-only")
def test_saved_dpapi_profile_is_cloned_without_project_data_or_source_write(
    tmp_path: Path,
) -> None:
    source_data = tmp_path / "source" / "AModeling"
    target_data = tmp_path / "isolated" / "data"
    source_db = _saved_connection_database(source_data)
    source_hash = hashlib.sha256(source_db.read_bytes()).hexdigest()

    public = golden.stage_saved_connection(source_data, target_data)

    assert public == {
        "id": "saved-0",
        "model": "gpt-test",
        "capability_cache_copied": True,
    }
    assert hashlib.sha256(source_db.read_bytes()).hexdigest() == source_hash
    target_db = target_data / "db" / "studio.db"
    with contextlib.closing(sqlite3.connect(target_db)) as connection:
        row = connection.execute(
            "SELECT id,api_key_encrypted,custom_headers FROM connection_profiles"
        ).fetchone()
        assert row == ("saved-0", "dpapi:opaque-test", '{"X-Test":"opaque-header"}')
        assert connection.execute("SELECT COUNT(*) FROM workflows").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM step_model_bindings").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM agent_model_bindings").fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM settings WHERE key LIKE 'llm_capability:%'"
        ).fetchone()[0] == 1

    golden.scrub_staged_connection(target_data)
    with contextlib.closing(sqlite3.connect(target_db)) as connection:
        assert connection.execute(
            "SELECT api_key_encrypted,custom_headers FROM connection_profiles"
        ).fetchone() == ("", "{}")
        assert connection.execute(
            "SELECT COUNT(*) FROM settings WHERE key LIKE 'llm_capability:%'"
        ).fetchone()[0] == 0
    raw = target_db.read_bytes()
    assert b"dpapi:opaque-test" not in raw
    assert b"opaque-header" not in raw
    assert golden.staged_connection_is_scrubbed(target_data)


@pytest.mark.skipif(golden.os.name != "nt", reason="DPAPI reuse is Windows-only")
def test_saved_profile_requires_explicit_id_when_multiple_exist(tmp_path: Path) -> None:
    source_data = tmp_path / "source" / "AModeling"
    _saved_connection_database(source_data, connection_count=2)

    with pytest.raises(golden.PrerequisiteError, match="Multiple saved connections"):
        golden.stage_saved_connection(source_data, tmp_path / "isolated")

    staged = golden.stage_saved_connection(
        source_data, tmp_path / "selected", connection_id="saved-1"
    )
    assert staged["id"] == "saved-1"


@pytest.mark.skipif(golden.os.name != "nt", reason="DPAPI reuse is Windows-only")
def test_saved_profile_rejects_non_dpapi_secret(tmp_path: Path) -> None:
    source_data = tmp_path / "source" / "AModeling"
    _saved_connection_database(source_data, encrypted_key="plaintext-forbidden")

    with pytest.raises(golden.PrerequisiteError, match="not protected by Windows DPAPI"):
        golden.stage_saved_connection(source_data, tmp_path / "isolated")


class _FakeClient:
    def __init__(self, workflow: dict[str, Any], contract: dict[str, Any]) -> None:
        self.workflow = workflow
        self.files: dict[str, bytes] = {}
        for path, minimum in contract["minimum_output_bytes"].items():
            self.files[path] = b"x" * int(minimum)
        self.files["figures/all_results.json"] = json.dumps(
            {"objective": 12.5, "plans": [1, 2, 3]}, separators=(",", ":")
        ).encode()
        self.files["paper/PAPER_IMPROVEMENT_LOG.md"] = (
            b"# Paper Improvement Log\n\n## Round 1\n\n- Issues: 0\n- Blocking: 0\n"
        )
        self.files["CITATION_VERIFICATION_REPORT.md"] = (
            b"# Citation Verification Report\n\n- Cited records: 1\n"
            b"- Verified: 1\n- Unresolved: 0\n"
        )
        self.files["paper/main.pdf"] = b"%PDF-1.7\n" + b"x" * 30_000
        self.files["paper/COMPILE_REPORT.md"] = b"# Compile report\n\nStatus: success\n"
        for path, minimum in contract["minimum_output_bytes"].items():
            if len(self.files[path]) < int(minimum):
                self.files[path] += b"x" * (int(minimum) - len(self.files[path]))
        self.quality_issues: list[dict[str, Any]] = []
        self.citations = [{"citation_key": "verified-1", "status": "verified"}]

    def request_json(self, method: str, path: str, payload: Any = None) -> dict[str, Any]:
        del method, payload
        if path.endswith("/artifacts"):
            return {
                "artifacts": [
                    {"path": name, "size": len(value)} for name, value in self.files.items()
                ]
            }
        if path.endswith("/quality"):
            return {"issues": self.quality_issues, "memory": []}
        if path.endswith("/citations"):
            return {"citations": self.citations}
        if path.endswith("/agents"):
            return {"tasks": [{"status": "completed"}], "messages": []}
        raise AssertionError(path)

    def artifact_bytes(self, workflow_id: str, path: str) -> bytes:
        assert workflow_id == self.workflow["id"]
        return self.files[path]


def _completed_workflow(contract: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "golden-test",
        "status": "completed",
        "steps": [
            {"skill_name": name, "status": "completed"} for name in contract["expected_steps"]
        ],
    }


def _approvals(contract: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"id": index, "step": f"step-{index}", "type": "approve", "action": "approve"}
        for index in range(1, int(contract["expected_ordinary_checkpoints"]) + 1)
    ]


def test_completed_run_validator_enforces_full_strict_contract() -> None:
    contract = _contract()
    workflow = _completed_workflow(contract)
    client = _FakeClient(workflow, contract)

    result = golden.validate_completed_run(client, workflow, contract, _approvals(contract))

    assert result["status"] == "passed"
    assert result["improvement_rounds"] == 1
    assert result["verified_citations"] == 1
    assert set(result["artifact_hashes"]) == set(contract["required_outputs"])


def test_completed_run_validator_rejects_unresolved_quality_or_citations() -> None:
    contract = _contract()
    workflow = _completed_workflow(contract)
    client = _FakeClient(workflow, contract)
    client.quality_issues = [{"severity": "P1", "status": "open"}]
    client.citations = [{"citation_key": "invented", "status": "pending"}]

    with pytest.raises(golden.GoldenError, match="unresolved P0/P1"):
        golden.validate_completed_run(client, workflow, contract, _approvals(contract))
