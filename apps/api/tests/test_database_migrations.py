from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from amodeling.database import Database, LATEST_SCHEMA_VERSION, SCHEMA, now


V3_TABLES = {
    "workflow_runs",
    "step_runs",
    "artifact_versions",
    "step_revisions",
    "checkpoint_feedback",
    "tool_executions",
    "event_log",
    "latex_package_requests",
}


def _create_v2_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(connection_profiles)")}
        for name, definition in {
            "context_window": "INTEGER NOT NULL DEFAULT 65536",
            "max_concurrency": "INTEGER NOT NULL DEFAULT 4",
            "requests_per_minute": "INTEGER NOT NULL DEFAULT 0",
            "tokens_per_minute": "INTEGER NOT NULL DEFAULT 0",
        }.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE connection_profiles ADD COLUMN {name} {definition}")
        conn.execute(
            "INSERT INTO schema_migrations(version,applied_at) VALUES(2,?)", (now(),)
        )
        conn.execute(
            "INSERT INTO workflows(id,template,title,params,status,workspace_dir,created_at,updated_at) "
            "VALUES('legacy','comp_cumcm','Legacy workflow','{}','paused','C:/legacy',?,?)",
            (now(), now()),
        )


def _table_names(database: Database) -> set[str]:
    return {
        row["name"]
        for row in database.all("SELECT name FROM sqlite_master WHERE type='table'")
    }


def test_fresh_database_applies_all_versioned_migrations(tmp_path: Path) -> None:
    database = Database(tmp_path / "fresh.db")

    database.initialize()
    database.initialize()

    assert database.schema_version() == LATEST_SCHEMA_VERSION
    assert V3_TABLES <= _table_names(database)
    assert [row["version"] for row in database.migration_history()] == list(
        range(1, LATEST_SCHEMA_VERSION + 1)
    )
    checkpoint_columns = {
        row["name"] for row in database.all("PRAGMA table_info(checkpoints)")
    }
    assert "applied_at" in checkpoint_columns
    table_names = _table_names(database)
    assert {
        "agent_tasks", "agent_messages", "task_edges", "step_continuations",
        "agent_transcript_events",
    }.isdisjoint(table_names)
    assert "editor_messages" in table_names
    assert not list(tmp_path.glob("*.bak"))


def test_v2_upgrade_audits_and_removes_legacy_rows_but_keeps_backup(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    _create_v2_database(path)
    database = Database(path)

    database.initialize()

    assert database.schema_version() == LATEST_SCHEMA_VERSION
    assert database.one("SELECT title FROM workflows WHERE id='legacy'") is None
    audits = list((tmp_path / "audit").glob("legacy-workflows-removed-v9-*.json"))
    assert len(audits) == 1
    manifest = json.loads(audits[0].read_text(encoding="utf-8"))
    assert manifest["workspace_directories_preserved"] is True
    assert manifest["workflows"][0]["workspace_dir"] == "C:/legacy"
    backups = list(
        tmp_path.glob(f"legacy.pre-v2-to-v{LATEST_SCHEMA_VERSION}-*.bak")
    )
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert backup.execute("SELECT title FROM workflows WHERE id='legacy'").fetchone()[0] == (
            "Legacy workflow"
        )
        assert backup.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 2


def test_v10_removes_legacy_runner_tables_and_preserves_editor_chat(tmp_path: Path) -> None:
    database = Database(tmp_path / "v9.db")
    database.initialize()
    timestamp = now()
    with database.connect() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version>=10")
        conn.executescript(
            """
            CREATE TABLE agent_tasks (
                id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE
            );
            CREATE TABLE agent_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                task_id TEXT REFERENCES agent_tasks(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                message_type TEXT NOT NULL,
                content TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            """
        )
        conn.execute("ALTER TABLE quality_issues ADD COLUMN source_task_id TEXT REFERENCES agent_tasks(id)")
        conn.execute("ALTER TABLE tool_executions ADD COLUMN agent_task_id TEXT REFERENCES agent_tasks(id)")
        conn.execute("ALTER TABLE event_log ADD COLUMN task_id TEXT REFERENCES agent_tasks(id)")
        conn.execute("ALTER TABLE performance_spans ADD COLUMN task_id TEXT REFERENCES agent_tasks(id)")
        conn.execute(
            "INSERT INTO workflows(id,template,title,params,status,workspace_dir,provider_group,agent_runtime,created_at,updated_at) "
            "VALUES('sdk','comp_cumcm','SDK','{}','paused','C:/sdk','openai','codex_sdk',?,?)",
            (timestamp, timestamp),
        )
        conn.execute("INSERT INTO agent_tasks(id,workflow_id) VALUES('task','sdk')")
        conn.execute(
            "INSERT INTO agent_messages(workflow_id,task_id,role,message_type,content,metadata,created_at) "
            "VALUES('sdk','task','editor','user','keep me','{}',?)",
            (timestamp,),
        )

    database.initialize()

    assert database.schema_version() == LATEST_SCHEMA_VERSION
    assert {
        "agent_tasks", "agent_messages", "task_edges", "step_continuations",
        "agent_transcript_events",
    }.isdisjoint(_table_names(database))
    assert database.one("SELECT content FROM editor_messages WHERE workflow_id='sdk'") == {
        "content": "keep me"
    }
    for table, removed_column in (
        ("quality_issues", "source_task_id"),
        ("tool_executions", "agent_task_id"),
        ("event_log", "task_id"),
        ("performance_spans", "task_id"),
    ):
        assert removed_column not in {
            row["name"] for row in database.all(f"PRAGMA table_info({table})")
        }


def test_failed_migration_rolls_back_schema_and_version(tmp_path: Path) -> None:
    path = tmp_path / "rollback.db"
    _create_v2_database(path)

    class FailingDatabase(Database):
        @staticmethod
        def _migrate_v3(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE must_be_rolled_back(id INTEGER PRIMARY KEY)")
            raise RuntimeError("injected migration failure")

    database = FailingDatabase(path)
    with pytest.raises(RuntimeError, match="injected migration failure"):
        database.initialize()

    assert database.schema_version() == 2
    assert database.one("SELECT title FROM workflows WHERE id='legacy'") == {
        "title": "Legacy workflow"
    }
    assert "must_be_rolled_back" not in _table_names(database)
    assert list(
        tmp_path.glob(f"rollback.pre-v2-to-v{LATEST_SCHEMA_VERSION}-*.bak")
    )


def test_failed_migration_restores_exact_legacy_schema(tmp_path: Path) -> None:
    path = tmp_path / "minimal-legacy.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            );
            CREATE TABLE connection_profiles (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                base_url TEXT NOT NULL,
                api_key_encrypted TEXT NOT NULL DEFAULT '',
                default_model TEXT NOT NULL,
                custom_headers TEXT NOT NULL DEFAULT '{}',
                timeout INTEGER NOT NULL DEFAULT 300,
                context_window INTEGER NOT NULL DEFAULT 65536,
                max_concurrency INTEGER NOT NULL DEFAULT 4,
                requests_per_minute INTEGER NOT NULL DEFAULT 0,
                tokens_per_minute INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        conn.execute("INSERT INTO schema_migrations(version,applied_at) VALUES(2,?)", (now(),))
    with sqlite3.connect(path) as conn:
        original_tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

    class FailingLegacyDatabase(Database):
        @staticmethod
        def _migrate_v3(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE partial_migration_marker(id INTEGER PRIMARY KEY)")
            raise RuntimeError("injected legacy migration failure")

    with pytest.raises(RuntimeError, match="injected legacy migration failure"):
        FailingLegacyDatabase(path).initialize()

    with sqlite3.connect(path) as conn:
        restored_tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 2
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    assert restored_tables == original_tables


def test_durable_execution_helpers_are_versioned_and_idempotent(tmp_path: Path) -> None:
    database = Database(tmp_path / "helpers.db")
    database.initialize()
    timestamp = now()
    database.execute(
        "INSERT INTO workflows(id,template,title,params,status,workspace_dir,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        ("wf", "comp_cumcm", "Test", "{}", "pending", "C:/test", timestamp, timestamp),
    )

    workflow_run = database.create_workflow_run("wf", input_hash="input-1")
    step_run = database.create_step_run(
        workflow_run["id"], "comp-modeling", input_hash="step-input"
    )
    artifact_1 = database.record_artifact_version(
        "wf",
        "MODELING_REPORT.md",
        "hash-1",
        workflow_run_id=workflow_run["id"],
        step_run_id=step_run["id"],
    )
    artifact_2 = database.record_artifact_version(
        "wf",
        "MODELING_REPORT.md",
        "hash-2",
        workflow_run_id=workflow_run["id"],
        step_run_id=step_run["id"],
    )
    revision = database.create_step_revision(
        "wf",
        "comp-modeling",
        "revise",
        run_id=step_run["id"],
        feedback="一级站最多 15 个",
    )
    feedback = database.add_checkpoint_feedback(revision["id"], revision["feedback"])
    database.apply_step_revision(
        revision["id"],
        status="applied",
        resolution={"status": "satisfied"},
    )
    execution_1, created_1 = database.begin_tool_execution(
        "wf",
        "run_python",
        "same-call",
        workflow_run_id=workflow_run["id"],
        step_run_id=step_run["id"],
        arguments={"path": "code/main.py"},
    )
    execution_2, created_2 = database.begin_tool_execution(
        "wf", "run_python", "same-call", arguments={"path": "ignored.py"}
    )
    database.complete_tool_execution(
        execution_1["id"], status="completed", result={"exit_code": 0}, result_hash="r1"
    )
    event_id = database.append_event(
        "wf",
        "step.completed",
        workflow_run_id=workflow_run["id"],
        step_run_id=step_run["id"],
        payload={"output_hash": "hash-2"},
    )

    assert workflow_run["attempt"] == 1
    assert step_run["attempt"] == 1
    assert (artifact_1["version"], artifact_2["version"]) == (1, 2)
    assert revision["revision_no"] == 1
    assert feedback["item_order"] == 1
    applied = database.one("SELECT * FROM step_revisions WHERE id=?", (revision["id"],))
    assert applied is not None
    assert "output_hash_before" not in applied
    assert "output_hash_after" not in applied
    assert json.loads(applied["resolution"]) == {"status": "satisfied"}
    assert created_1 is True
    assert created_2 is False
    assert execution_2["id"] == execution_1["id"]
    completed = database.one("SELECT * FROM tool_executions WHERE id=?", (execution_1["id"],))
    assert completed is not None
    assert completed["status"] == "completed"
    assert event_id > 0
