from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from .config import settings


LATEST_SCHEMA_VERSION = 12


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflows (
    id TEXT PRIMARY KEY,
    template TEXT NOT NULL,
    title TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    current_step TEXT,
    workspace_dir TEXT NOT NULL,
    enable_checkpoints INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    skill_name TEXT NOT NULL,
    display_name TEXT NOT NULL,
    step_order INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    has_checkpoint INTEGER NOT NULL DEFAULT 0,
    checkpoint_type TEXT,
    output_files TEXT NOT NULL DEFAULT '[]',
    primary_output TEXT,
    started_at TEXT,
    completed_at TEXT,
    error_message TEXT,
    UNIQUE(workflow_id, skill_name)
);

CREATE TABLE IF NOT EXISTS workflow_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    step_name TEXT,
    level TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    step_name TEXT NOT NULL,
    checkpoint_type TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}',
    response TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS connection_profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    api_key_encrypted TEXT NOT NULL DEFAULT '',
    default_model TEXT NOT NULL,
    custom_headers TEXT NOT NULL DEFAULT '{}',
    timeout INTEGER NOT NULL DEFAULT 300,
    protocol_mode TEXT NOT NULL DEFAULT 'auto',
    kind TEXT NOT NULL DEFAULT 'user',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS step_model_bindings (
    skill_name TEXT PRIMARY KEY,
    connection_id TEXT NOT NULL REFERENCES connection_profiles(id) ON DELETE CASCADE,
    model_id TEXT,
    temperature REAL NOT NULL DEFAULT 0.2,
    max_output_tokens INTEGER NOT NULL DEFAULT 16384,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_model_bindings (
    skill_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'default',
    connection_id TEXT NOT NULL REFERENCES connection_profiles(id) ON DELETE CASCADE,
    model_id TEXT,
    temperature REAL NOT NULL DEFAULT 0.2,
    max_output_tokens INTEGER NOT NULL DEFAULT 16384,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(skill_name, role)
);

CREATE TABLE IF NOT EXISTS editor_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'editor',
    message_type TEXT NOT NULL DEFAULT 'message',
    content TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_snapshots (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    scope TEXT NOT NULL,
    summary TEXT NOT NULL,
    source_refs TEXT NOT NULL DEFAULT '[]',
    facts TEXT NOT NULL DEFAULT '[]',
    token_estimate INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quality_issues (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    round INTEGER NOT NULL DEFAULT 0,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    file_path TEXT,
    line_number INTEGER,
    evidence TEXT NOT NULL,
    suggestion TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS citation_records (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    citation_key TEXT NOT NULL,
    title TEXT,
    authors TEXT NOT NULL DEFAULT '[]',
    year INTEGER,
    doi TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    sources TEXT NOT NULL DEFAULT '[]',
    evidence TEXT NOT NULL DEFAULT '{}',
    user_confirmed INTEGER NOT NULL DEFAULT 0,
    checked_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(workflow_id, citation_key)
);

CREATE TABLE IF NOT EXISTS editor_proposals (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    file_path TEXT NOT NULL,
    mode TEXT NOT NULL,
    instruction TEXT NOT NULL,
    original_hash TEXT NOT NULL,
    original_content TEXT NOT NULL,
    proposed_content TEXT,
    explanation TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    applied_at TEXT
);

CREATE TABLE IF NOT EXISTS file_versions (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    file_path TEXT NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS latex_package_requests (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    missing_file TEXT NOT NULL,
    package_id TEXT,
    package_version TEXT,
    package_type TEXT,
    expected_archive_md5 TEXT,
    expected_archive_size INTEGER,
    status TEXT NOT NULL DEFAULT 'detected',
    repository_url TEXT,
    archive_sha256 TEXT,
    installed_files TEXT NOT NULL DEFAULT '[]',
    audit_path TEXT,
    error_message TEXT,
    detected_at TEXT NOT NULL,
    confirmed_at TEXT,
    completed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_editor_messages_workflow ON editor_messages(workflow_id, id);
CREATE INDEX IF NOT EXISTS idx_memory_workflow_scope ON memory_snapshots(workflow_id, scope, created_at);
CREATE INDEX IF NOT EXISTS idx_quality_workflow_status ON quality_issues(workflow_id, status, severity);
CREATE INDEX IF NOT EXISTS idx_citations_workflow_status ON citation_records(workflow_id, status);
CREATE INDEX IF NOT EXISTS idx_latex_package_requests_workflow ON latex_package_requests(workflow_id, status, detected_at DESC);
"""


MIGRATION_V3_SQL = (
    """
    CREATE TABLE IF NOT EXISTS workflow_runs (
        id TEXT PRIMARY KEY,
        workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
        attempt INTEGER NOT NULL,
        trigger TEXT NOT NULL DEFAULT 'start',
        status TEXT NOT NULL DEFAULT 'queued',
        input_hash TEXT,
        output_hash TEXT,
        resume_cursor TEXT NOT NULL DEFAULT '{}',
        error_message TEXT,
        created_at TEXT NOT NULL,
        started_at TEXT,
        updated_at TEXT NOT NULL,
        completed_at TEXT,
        UNIQUE(workflow_id, attempt)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS step_runs (
        id TEXT PRIMARY KEY,
        workflow_run_id TEXT NOT NULL REFERENCES workflow_runs(id) ON DELETE CASCADE,
        workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
        workflow_step_id INTEGER REFERENCES workflow_steps(id) ON DELETE SET NULL,
        step_name TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        input_hash TEXT,
        output_hash TEXT,
        resume_cursor TEXT NOT NULL DEFAULT '{}',
        overlay_dir TEXT,
        error_message TEXT,
        created_at TEXT NOT NULL,
        started_at TEXT,
        updated_at TEXT NOT NULL,
        completed_at TEXT,
        UNIQUE(workflow_run_id, step_name, attempt)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS artifact_versions (
        id TEXT PRIMARY KEY,
        workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
        workflow_run_id TEXT REFERENCES workflow_runs(id) ON DELETE SET NULL,
        step_run_id TEXT REFERENCES step_runs(id) ON DELETE SET NULL,
        file_path TEXT NOT NULL,
        version INTEGER NOT NULL,
        content_hash TEXT NOT NULL,
        size_bytes INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'staged',
        storage_path TEXT,
        metadata TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        committed_at TEXT,
        invalidated_at TEXT,
        UNIQUE(workflow_id, file_path, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS step_revisions (
        id TEXT PRIMARY KEY,
        workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
        step_name TEXT NOT NULL,
        checkpoint_id INTEGER REFERENCES checkpoints(id) ON DELETE SET NULL,
        revision_no INTEGER NOT NULL,
        action TEXT NOT NULL,
        feedback TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        run_id TEXT REFERENCES step_runs(id) ON DELETE SET NULL,
        resolution TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        applied_at TEXT,
        UNIQUE(workflow_id, step_name, revision_no)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS checkpoint_feedback (
        id TEXT PRIMARY KEY,
        revision_id TEXT NOT NULL REFERENCES step_revisions(id) ON DELETE CASCADE,
        item_order INTEGER NOT NULL,
        feedback_text TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        reason TEXT,
        evidence TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL,
        resolved_at TEXT,
        UNIQUE(revision_id, item_order)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tool_executions (
        id TEXT PRIMARY KEY,
        workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
        workflow_run_id TEXT REFERENCES workflow_runs(id) ON DELETE SET NULL,
        step_run_id TEXT REFERENCES step_runs(id) ON DELETE SET NULL,
        tool_name TEXT NOT NULL,
        transport TEXT,
        call_id TEXT,
        idempotency_key TEXT NOT NULL UNIQUE,
        arguments TEXT NOT NULL DEFAULT '{}',
        arguments_hash TEXT,
        result_text TEXT,
        result_hash TEXT,
        status TEXT NOT NULL DEFAULT 'running',
        error_message TEXT,
        created_at TEXT NOT NULL,
        started_at TEXT NOT NULL,
        completed_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
        workflow_run_id TEXT REFERENCES workflow_runs(id) ON DELETE SET NULL,
        step_run_id TEXT REFERENCES step_runs(id) ON DELETE SET NULL,
        event_type TEXT NOT NULL,
        level TEXT NOT NULL DEFAULT 'info',
        payload TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_workflow_runs_status ON workflow_runs(workflow_id, status, attempt)",
    "CREATE INDEX IF NOT EXISTS idx_step_runs_status ON step_runs(workflow_id, step_name, status, attempt)",
    "CREATE INDEX IF NOT EXISTS idx_artifact_versions_path ON artifact_versions(workflow_id, file_path, version DESC)",
    "CREATE INDEX IF NOT EXISTS idx_artifact_versions_state ON artifact_versions(workflow_id, state)",
    "CREATE INDEX IF NOT EXISTS idx_step_revisions_step ON step_revisions(workflow_id, step_name, revision_no DESC)",
    "CREATE INDEX IF NOT EXISTS idx_checkpoint_feedback_status ON checkpoint_feedback(revision_id, status, item_order)",
    "CREATE INDEX IF NOT EXISTS idx_tool_executions_status ON tool_executions(workflow_id, status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_tool_executions_call ON tool_executions(workflow_id, call_id)",
    "CREATE INDEX IF NOT EXISTS idx_event_log_workflow ON event_log(workflow_id, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_event_log_run ON event_log(workflow_run_id, id)",
)


MIGRATIONS = (
    (1, "initial_schema", "_migrate_v1"),
    (2, "agent_and_resource_configuration", "_migrate_v2"),
    (3, "durable_workflow_execution", "_migrate_v3"),
    (4, "gateway_protocol_modes", "_migrate_v4"),
    (5, "latex_package_extensions", "_migrate_v5"),
    (6, "continuations_workspace_catalog_and_outbox", "_migrate_v6"),
    (7, "local_connection_and_artifact_catalog", "_migrate_v7"),
    (8, "dual_sdk_runtime_and_provider_context", "_migrate_v8"),
    (9, "sdk_only_runtime_and_unified_recovery", "_migrate_v9"),
    (10, "remove_legacy_runner_storage", "_migrate_v10"),
    (11, "local_execution_snapshots", "_migrate_v11"),
    (12, "remove_commercial_execution_storage", "_migrate_v12"),
)


def now() -> str:
    return datetime.now(UTC).isoformat()


def _json(value: Any, fallback: Any) -> str:
    return json.dumps(fallback if value is None else value, ensure_ascii=False, separators=(",", ":"))


class Database:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or settings.db_path
        self._write_lock = threading.RLock()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        existed = self.path.exists()
        current = self._schema_version() if existed else 0
        if current > LATEST_SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema v{current} is newer than supported v{LATEST_SCHEMA_VERSION}"
            )
        backup_path = (
            self._backup_before_migration(current)
            if current < LATEST_SCHEMA_VERSION and existed
            else None
        )
        try:
            with self._write_lock, self.connect() as conn:
                conn.executescript(SCHEMA)
                self._migrate(conn, current)
                try:
                    conn.execute(
                        "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING "
                        "fts5(workflow_id UNINDEXED, scope UNINDEXED, content, source_ref UNINDEXED)"
                    )
                except sqlite3.OperationalError:
                    # Some system SQLite builds omit FTS5. Core memory storage still works.
                    pass
        except Exception as migration_error:
            if backup_path is not None:
                try:
                    self._restore_migration_backup(backup_path)
                except Exception as restore_error:
                    raise RuntimeError(
                        f"Database migration failed and backup restore also failed: {restore_error}"
                    ) from migration_error
            raise

    def _schema_version(self) -> int:
        try:
            with sqlite3.connect(self.path) as conn:
                found = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
                ).fetchone()
                if not found:
                    return 0
                row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
                return int(row[0] if row else 0)
        except sqlite3.DatabaseError:
            return 0

    def _backup_before_migration(self, version: int) -> Path:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        target = self.path.with_name(
            f"{self.path.stem}.pre-v{version}-to-v{LATEST_SCHEMA_VERSION}-{stamp}.bak"
        )
        with sqlite3.connect(self.path) as source, sqlite3.connect(target) as backup:
            source.backup(backup)
            result = backup.execute("PRAGMA quick_check").fetchone()
            if not result or result[0] != "ok":
                raise sqlite3.DatabaseError(f"Migration backup verification failed: {target}")
        return target

    def _restore_migration_backup(self, backup_path: Path) -> None:
        """Restore the exact pre-migration database after any migration failure."""
        with self._write_lock, sqlite3.connect(backup_path) as source, sqlite3.connect(
            self.path
        ) as target:
            source.backup(target)
            result = target.execute("PRAGMA quick_check").fetchone()
            if not result or result[0] != "ok":
                raise sqlite3.DatabaseError(
                    f"Restored migration backup verification failed: {backup_path}"
                )

    @staticmethod
    def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}

    def _migrate(self, conn: sqlite3.Connection, current: int) -> None:
        for version, _name, handler_name in MIGRATIONS:
            if version <= current:
                continue
            savepoint = f"schema_migration_{version}"
            conn.execute(f"SAVEPOINT {savepoint}")
            try:
                getattr(self, handler_name)(conn)
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                    (version, now()),
                )
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            except Exception:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                raise

    @staticmethod
    def _migrate_v1(conn: sqlite3.Connection) -> None:
        # SCHEMA is applied before versioned migrations so old unversioned databases
        # can enter the migration chain without destructive table recreation.
        del conn

    def _migrate_v2(self, conn: sqlite3.Connection) -> None:
        columns = self._column_names(conn, "connection_profiles")
        additions = {
            "context_window": "INTEGER NOT NULL DEFAULT 65536",
            "max_concurrency": "INTEGER NOT NULL DEFAULT 4",
            "requests_per_minute": "INTEGER NOT NULL DEFAULT 0",
            "tokens_per_minute": "INTEGER NOT NULL DEFAULT 0",
        }
        for name, definition in additions.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE connection_profiles ADD COLUMN {name} {definition}")
        conn.execute(
            "INSERT OR IGNORE INTO settings(key,value,updated_at) VALUES('resource_profile','auto',?)",
            (now(),),
        )
        conn.execute(
            "INSERT OR IGNORE INTO agent_model_bindings(skill_name,role,connection_id,model_id,temperature,max_output_tokens,updated_at) "
            "SELECT skill_name,'default',connection_id,model_id,temperature,max_output_tokens,updated_at FROM step_model_bindings"
        )

    @staticmethod
    def _migrate_v3(conn: sqlite3.Connection) -> None:
        if "applied_at" not in Database._column_names(conn, "checkpoints"):
            conn.execute("ALTER TABLE checkpoints ADD COLUMN applied_at TEXT")
        for statement in MIGRATION_V3_SQL:
            conn.execute(statement)

    @staticmethod
    def _migrate_v4(conn: sqlite3.Connection) -> None:
        if "protocol_mode" not in Database._column_names(conn, "connection_profiles"):
            conn.execute(
                "ALTER TABLE connection_profiles ADD COLUMN protocol_mode TEXT NOT NULL DEFAULT 'auto'"
            )

    @staticmethod
    def _migrate_v5(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS latex_package_requests (
                id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                missing_file TEXT NOT NULL,
                package_id TEXT,
                package_version TEXT,
                package_type TEXT,
                expected_archive_md5 TEXT,
                expected_archive_size INTEGER,
                status TEXT NOT NULL DEFAULT 'detected',
                repository_url TEXT,
                archive_sha256 TEXT,
                installed_files TEXT NOT NULL DEFAULT '[]',
                audit_path TEXT,
                error_message TEXT,
                detected_at TEXT NOT NULL,
                confirmed_at TEXT,
                completed_at TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_latex_package_requests_workflow "
            "ON latex_package_requests(workflow_id, status, detected_at DESC)"
        )

    def _migrate_v6(self, conn: sqlite3.Connection) -> None:
        column_additions = {
            "workflows": {
                "pause_pending": "INTEGER NOT NULL DEFAULT 0",
                "pause_reason": "TEXT",
                "last_activity_at": "TEXT",
            },
            "step_runs": {
                "lease_generation": "INTEGER NOT NULL DEFAULT 0",
                "resume_count": "INTEGER NOT NULL DEFAULT 0",
                "last_safe_point": "TEXT",
                "continuation_id": "TEXT",
            },
            "connection_profiles": {
                "context_window_source": "TEXT NOT NULL DEFAULT 'default'",
            },
        }
        for table, additions in column_additions.items():
            columns = self._column_names(conn, table)
            for name, definition in additions.items():
                if name not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

        statements = (
            """
            CREATE TABLE IF NOT EXISTS step_attempts (
                id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                step_run_id TEXT NOT NULL REFERENCES step_runs(id) ON DELETE CASCADE,
                attempt_no INTEGER NOT NULL,
                lease_generation INTEGER NOT NULL DEFAULT 0,
                trigger TEXT NOT NULL DEFAULT 'start',
                status TEXT NOT NULL DEFAULT 'running',
                error_class TEXT,
                error_message TEXT,
                started_at TEXT NOT NULL,
                completed_at TEXT,
                UNIQUE(step_run_id,attempt_no)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS gate_runs (
                id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                step_run_id TEXT REFERENCES step_runs(id) ON DELETE CASCADE,
                gate_name TEXT NOT NULL,
                registry_version INTEGER NOT NULL,
                input_hash TEXT NOT NULL,
                status TEXT NOT NULL,
                severity TEXT NOT NULL,
                evidence TEXT NOT NULL DEFAULT '{}',
                duration_ms REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                UNIQUE(step_run_id,gate_name,registry_version,input_hash)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS performance_spans (
                id TEXT PRIMARY KEY,
                workflow_id TEXT REFERENCES workflows(id) ON DELETE CASCADE,
                workflow_run_id TEXT REFERENCES workflow_runs(id) ON DELETE CASCADE,
                step_run_id TEXT REFERENCES step_runs(id) ON DELETE CASCADE,
                category TEXT NOT NULL,
                duration_ms REAL NOT NULL DEFAULT 0,
                counters TEXT NOT NULL DEFAULT '{}',
                started_at TEXT NOT NULL,
                completed_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS workspace_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                version INTEGER NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(workflow_id,version)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS workspace_files (
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                file_path TEXT NOT NULL,
                workspace_version INTEGER NOT NULL,
                artifact_version_id TEXT REFERENCES artifact_versions(id) ON DELETE SET NULL,
                content_hash TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                modified_ns INTEGER NOT NULL,
                mime_type TEXT,
                semantic_type TEXT,
                is_deleted INTEGER NOT NULL DEFAULT 0,
                indexed_at TEXT NOT NULL,
                PRIMARY KEY(workflow_id,file_path)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS artifact_current (
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                file_path TEXT NOT NULL,
                artifact_version_id TEXT NOT NULL REFERENCES artifact_versions(id) ON DELETE CASCADE,
                content_hash TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(workflow_id,file_path)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS artifact_dependencies (
                upstream_artifact_id TEXT NOT NULL REFERENCES artifact_versions(id) ON DELETE CASCADE,
                downstream_artifact_id TEXT NOT NULL REFERENCES artifact_versions(id) ON DELETE CASCADE,
                relation TEXT NOT NULL DEFAULT 'derived_from',
                created_at TEXT NOT NULL,
                PRIMARY KEY(upstream_artifact_id,downstream_artifact_id,relation)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS advisor_cache_entries (
                cache_key TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                step_name TEXT NOT NULL,
                role TEXT NOT NULL,
                input_hash TEXT NOT NULL,
                output_hash TEXT NOT NULL,
                output_data TEXT NOT NULL,
                created_at TEXT NOT NULL,
                last_used_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS event_blobs (
                content_hash TEXT PRIMARY KEY,
                storage_path TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS event_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                entity TEXT NOT NULL,
                operation TEXT NOT NULL,
                entity_cursor TEXT,
                entity_version INTEGER,
                payload TEXT NOT NULL DEFAULT '{}',
                priority INTEGER NOT NULL DEFAULT 100,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                published_at TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_gate_runs_cache ON gate_runs(gate_name,registry_version,input_hash,status)",
            "CREATE INDEX IF NOT EXISTS idx_workspace_files_version ON workspace_files(workflow_id,workspace_version,is_deleted)",
            "CREATE INDEX IF NOT EXISTS idx_artifact_current_workflow ON artifact_current(workflow_id,file_path)",
            "CREATE INDEX IF NOT EXISTS idx_outbox_pending ON event_outbox(status,id)",
            "CREATE INDEX IF NOT EXISTS idx_performance_workflow ON performance_spans(workflow_id,category,started_at)",
        )
        for statement in statements:
            conn.execute(statement)

        conn.execute(
            "UPDATE connection_profiles SET context_window=1000000,context_window_source='default' "
            "WHERE context_window=65536 AND context_window_source='default'"
        )

    def _migrate_v7(self, conn: sqlite3.Connection) -> None:
        if "kind" not in self._column_names(conn, "connection_profiles"):
            conn.execute("ALTER TABLE connection_profiles ADD COLUMN kind TEXT NOT NULL DEFAULT 'user'")
        conn.execute(
            """INSERT OR REPLACE INTO artifact_current(
                   workflow_id,file_path,artifact_version_id,content_hash,size_bytes,updated_at)
               SELECT av.workflow_id,av.file_path,av.id,av.content_hash,av.size_bytes,
                      COALESCE(av.committed_at,av.created_at)
               FROM artifact_versions av
               WHERE av.state='committed' AND NOT EXISTS (
                   SELECT 1 FROM artifact_versions newer
                   WHERE newer.workflow_id=av.workflow_id AND newer.file_path=av.file_path
                     AND newer.state='committed' AND newer.version>av.version
               )"""
        )

    def _migrate_v8(self, conn: sqlite3.Connection) -> None:
        additions = {
            "connection_profiles": {
                "provider_group": "TEXT NOT NULL DEFAULT 'openai'",
                "tool_reserve_tokens": "INTEGER NOT NULL DEFAULT 16384",
                "verified_context_window": "INTEGER",
                "learned_context_window": "INTEGER",
                "runtime_capabilities": "TEXT NOT NULL DEFAULT '{}'",
            },
            "workflows": {
                "provider_group": "TEXT NOT NULL DEFAULT 'openai'",
                "agent_runtime": "TEXT NOT NULL DEFAULT 'legacy'",
                "runtime_snapshot": "TEXT NOT NULL DEFAULT '{}'",
                "skill_catalog_id": "TEXT",
            },
        }
        for table, columns in additions.items():
            existing = self._column_names(conn, table)
            for name, definition in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

        # Infer only unmistakable legacy Claude profiles. Everything else remains OpenAI.
        conn.execute(
            "UPDATE connection_profiles SET provider_group='claude' "
            "WHERE lower(default_model) LIKE 'claude%'"
        )
        conn.execute(
            "UPDATE connection_profiles SET context_window_source='group_default' "
            "WHERE context_window_source IN ('default','') OR context_window_source IS NULL"
        )
        conn.execute(
            "UPDATE connection_profiles SET context_window=270000 "
            "WHERE provider_group='openai' AND context_window_source='group_default' "
            "AND context_window IN (65536,1000000)"
        )
        conn.execute(
            "UPDATE connection_profiles SET context_window=1000000 "
            "WHERE provider_group='claude' AND context_window_source='group_default' "
            "AND context_window=65536"
        )
        timestamp = now()
        conn.executemany(
            "INSERT OR IGNORE INTO settings(key,value,updated_at) VALUES(?,?,?)",
            (
                ("sdk_runtime_v1", "false", timestamp),
                ("codex_sdk_preview", "false", timestamp),
                ("claude_sdk_preview", "false", timestamp),
            ),
        )
        statements = (
            """
            CREATE TABLE IF NOT EXISTS runtime_capability_snapshots (
                id TEXT PRIMARY KEY,
                provider_group TEXT NOT NULL,
                runtime_type TEXT NOT NULL,
                runtime_version TEXT NOT NULL,
                capabilities TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS agent_sessions (
                id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                workflow_run_id TEXT REFERENCES workflow_runs(id) ON DELETE CASCADE,
                step_run_id TEXT REFERENCES step_runs(id) ON DELETE CASCADE,
                provider_group TEXT NOT NULL,
                runtime_type TEXT NOT NULL,
                runtime_version TEXT NOT NULL,
                sdk_session_id TEXT,
                role TEXT NOT NULL,
                is_root INTEGER NOT NULL DEFAULT 0,
                parent_session_id TEXT REFERENCES agent_sessions(id) ON DELETE CASCADE,
                model_id TEXT NOT NULL,
                skill_name TEXT NOT NULL,
                skill_version TEXT NOT NULL,
                policy_hash TEXT NOT NULL,
                context_window INTEGER NOT NULL,
                context_window_source TEXT NOT NULL,
                capability_snapshot TEXT NOT NULL DEFAULT '{}',
                state TEXT NOT NULL DEFAULT 'created',
                event_cursor INTEGER NOT NULL DEFAULT 0,
                resume_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS agent_session_turns (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
                turn_no INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'running',
                input_hash TEXT NOT NULL,
                output_hash TEXT,
                usage TEXT NOT NULL DEFAULT '{}',
                started_at TEXT NOT NULL,
                completed_at TEXT,
                UNIQUE(session_id,turn_no)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS runtime_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                session_id TEXT REFERENCES agent_sessions(id) ON DELETE CASCADE,
                turn_id TEXT REFERENCES agent_session_turns(id) ON DELETE CASCADE,
                event_type TEXT NOT NULL,
                event_origin TEXT NOT NULL,
                payload TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS subagent_definitions (
                id TEXT PRIMARY KEY,
                skill_name TEXT NOT NULL,
                skill_version TEXT NOT NULL,
                role TEXT NOT NULL,
                display_name TEXT NOT NULL,
                phase TEXT NOT NULL,
                required INTEGER NOT NULL DEFAULT 1,
                read_only INTEGER NOT NULL DEFAULT 1,
                allowed_tools TEXT NOT NULL DEFAULT '[]',
                output_schema TEXT NOT NULL,
                definition_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(skill_name,skill_version,role)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS subagent_runs (
                id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                step_run_id TEXT REFERENCES step_runs(id) ON DELETE CASCADE,
                root_session_id TEXT REFERENCES agent_sessions(id) ON DELETE CASCADE,
                session_id TEXT REFERENCES agent_sessions(id) ON DELETE SET NULL,
                definition_id TEXT REFERENCES subagent_definitions(id) ON DELETE RESTRICT,
                provider_group TEXT NOT NULL,
                runtime_kind TEXT NOT NULL,
                role TEXT NOT NULL,
                phase TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                input_hash TEXT NOT NULL,
                output_data TEXT,
                output_hash TEXT,
                issue_count INTEGER NOT NULL DEFAULT 0,
                reused_from_run_id TEXT REFERENCES subagent_runs(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL,
                started_at TEXT,
                completed_at TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS subagent_result_cache (
                cache_key TEXT PRIMARY KEY,
                definition_id TEXT NOT NULL REFERENCES subagent_definitions(id) ON DELETE CASCADE,
                input_hash TEXT NOT NULL,
                output_data TEXT NOT NULL,
                output_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                last_used_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_agent_sessions_step ON agent_sessions(step_run_id,state,role)",
            "CREATE INDEX IF NOT EXISTS idx_runtime_events_session ON runtime_events(session_id,id)",
            "CREATE INDEX IF NOT EXISTS idx_subagent_runs_step ON subagent_runs(step_run_id,status,role)",
        )
        for statement in statements:
            conn.execute(statement)

    def _migrate_v9(self, conn: sqlite3.Connection) -> None:
        """Make the SDK runtime authoritative and collapse continuation state into StepRun.

        Legacy workflow rows are removed only after an audit manifest has been durably
        written. Workspace directories are deliberately never touched by this migration.
        """
        legacy_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT id,title,template,status,workspace_dir FROM workflows "
                "WHERE COALESCE(agent_runtime,'legacy')='legacy' ORDER BY created_at,id"
            ).fetchall()
        ]
        if legacy_rows:
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            audit_dir = (
                settings.data_dir / "audit"
                if self.path.resolve() == settings.db_path.resolve()
                else self.path.parent / "audit"
            )
            audit_dir.mkdir(parents=True, exist_ok=True)
            target = audit_dir / f"legacy-workflows-removed-v9-{stamp}.json"
            temporary = target.with_suffix(".json.tmp")
            payload = {
                "schema_version": 1,
                "migration": 9,
                "deleted_at": now(),
                "workspace_directories_preserved": True,
                "workflows": [
                    {
                        "workflow_id": row["id"],
                        "title": row["title"],
                        "template": row["template"],
                        "original_status": row["status"],
                        "workspace_dir": row["workspace_dir"],
                        "deleted_at": now(),
                    }
                    for row in legacy_rows
                ],
            }
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(temporary, target)
            conn.executemany(
                "DELETE FROM workflows WHERE id=?",
                ((row["id"],) for row in legacy_rows),
            )

        workflow_additions = {
            "pinned_core_version": "TEXT",
            "pinned_skill_catalog_id": "TEXT",
            "pinned_agent_contract": "TEXT",
            "pinned_workflow_schema": "INTEGER NOT NULL DEFAULT 9",
        }
        workflow_columns = self._column_names(conn, "workflows")
        for name, definition in workflow_additions.items():
            if name not in workflow_columns:
                conn.execute(f"ALTER TABLE workflows ADD COLUMN {name} {definition}")

        step_additions = {
            "pause_pending": "INTEGER NOT NULL DEFAULT 0",
            "last_safe_event_id": "INTEGER NOT NULL DEFAULT 0",
            "pending_action": "TEXT",
            "overlay_id": "TEXT",
            "authoritative_receipt_id": "TEXT",
            "last_productive_activity_at": "TEXT",
            "stalled_reason": "TEXT",
        }
        step_columns = self._column_names(conn, "step_runs")
        for name, definition in step_additions.items():
            if name not in step_columns:
                conn.execute(f"ALTER TABLE step_runs ADD COLUMN {name} {definition}")

        runtime_event_columns = self._column_names(conn, "runtime_events")
        if "step_run_id" not in runtime_event_columns:
            conn.execute("ALTER TABLE runtime_events ADD COLUMN step_run_id TEXT")
        conn.execute(
            "UPDATE runtime_events SET step_run_id=(SELECT step_run_id FROM agent_sessions s "
            "WHERE s.id=runtime_events.session_id) WHERE step_run_id IS NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_runtime_events_step ON runtime_events(step_run_id,id)"
        )

        # Import the last valid continuation snapshot before retiring the duplicate table.
        if "step_continuations" in {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }:
            conn.execute(
                """UPDATE step_runs SET
                       pause_pending=COALESCE((SELECT pause_pending FROM step_continuations c
                           WHERE c.step_run_id=step_runs.id),pause_pending),
                       resume_cursor=COALESCE((SELECT resume_cursor FROM step_continuations c
                           WHERE c.step_run_id=step_runs.id),resume_cursor),
                       pending_action=COALESCE((SELECT pending_action FROM step_continuations c
                           WHERE c.step_run_id=step_runs.id),pending_action),
                       authoritative_receipt_id=COALESCE((SELECT authoritative_receipt_id
                           FROM step_continuations c WHERE c.step_run_id=step_runs.id),
                           authoritative_receipt_id),
                       resume_count=MAX(resume_count,COALESCE((SELECT resume_count
                           FROM step_continuations c WHERE c.step_run_id=step_runs.id),0))
                   WHERE EXISTS (SELECT 1 FROM step_continuations c
                                 WHERE c.step_run_id=step_runs.id)"""
            )

        # Existing SDK workflows are pinned to the execution snapshot they were created with.
        conn.execute(
            """UPDATE workflows SET
                   pinned_skill_catalog_id=COALESCE(pinned_skill_catalog_id,skill_catalog_id),
                   pinned_agent_contract=COALESCE(pinned_agent_contract,'dual-sdk-v1'),
                   pinned_workflow_schema=9
               WHERE agent_runtime IN ('codex_sdk','claude_sdk')"""
        )
        timestamp = now()
        conn.executemany(
            "INSERT OR REPLACE INTO settings(key,value,updated_at) VALUES(?,?,?)",
            (
                ("sdk_runtime_v1", "true", timestamp),
                ("workflow_schema", "9", timestamp),
            ),
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_step_runs_recovery "
            "ON step_runs(workflow_id,status,pause_pending,last_safe_event_id)"
        )

    def _migrate_v10(self, conn: sqlite3.Connection) -> None:
        """Remove the retired hand-written Runner storage without preserving a shadow path."""
        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "agent_messages" in tables:
            conn.execute(
                """INSERT INTO editor_messages(
                       workflow_id,role,message_type,content,metadata,created_at)
                   SELECT workflow_id,'editor',message_type,content,metadata,created_at
                   FROM agent_messages WHERE role='editor' ORDER BY id"""
            )

        # Remove obsolete task foreign keys before dropping the task table itself.
        for table, column in (
            ("quality_issues", "source_task_id"),
            ("tool_executions", "agent_task_id"),
            ("event_log", "task_id"),
            ("performance_spans", "task_id"),
            ("step_revisions", "output_hash_before"),
            ("step_revisions", "output_hash_after"),
        ):
            if table in tables and column in self._column_names(conn, table):
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")

        # The SDK runtime persists its transcript in runtime_events. The older duplicate
        # transcript/continuation and DAG tables have no production reader after v9.
        for table in (
            "agent_transcript_events",
            "step_continuations",
            "task_edges",
            "agent_messages",
            "agent_tasks",
        ):
            if table in tables:
                conn.execute(f"DROP TABLE {table}")

        conn.execute(
            "UPDATE workflows SET pinned_workflow_schema=10 "
            "WHERE agent_runtime IN ('codex_sdk','claude_sdk')"
        )
        timestamp = now()
        conn.executemany(
            "INSERT OR REPLACE INTO settings(key,value,updated_at) VALUES(?,?,?)",
            (
                ("workflow_schema", "10", timestamp),
                ("legacy_runner_storage", "removed", timestamp),
            ),
        )

    def _migrate_v11(self, conn: sqlite3.Connection) -> None:
        """Persist immutable local connection snapshots for recoverable runs."""
        workflow_run_columns = self._column_names(conn, "workflow_runs")
        if "execution_config_revision_id" not in workflow_run_columns:
            conn.execute(
                "ALTER TABLE workflow_runs ADD COLUMN execution_config_revision_id TEXT"
            )
        turn_columns = self._column_names(conn, "agent_session_turns")
        for name, definition in {
            "request_id": "TEXT",
            "execution_config_revision_id": "TEXT",
            "connection_id": "TEXT",
            "model_id": "TEXT",
        }.items():
            if name not in turn_columns:
                conn.execute(f"ALTER TABLE agent_session_turns ADD COLUMN {name} {definition}")

        statements = (
            """CREATE TABLE IF NOT EXISTS execution_config_revisions (
                id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                workflow_run_id TEXT REFERENCES workflow_runs(id) ON DELETE SET NULL,
                revision INTEGER NOT NULL,
                connection_id TEXT,
                provider_group TEXT NOT NULL CHECK(provider_group IN ('openai','claude')),
                step_agent_bindings TEXT NOT NULL DEFAULT '{}',
                context_window_snapshot TEXT NOT NULL DEFAULT '{}',
                connection_snapshot TEXT NOT NULL DEFAULT '{}',
                configuration_signature TEXT NOT NULL,
                effective_from_event_id INTEGER,
                created_at TEXT NOT NULL,
                UNIQUE(workflow_id,revision)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_execution_config_workflow ON execution_config_revisions(workflow_id,revision DESC)",
        )
        for statement in statements:
            conn.execute(statement)


    def _migrate_v12(self, conn: sqlite3.Connection) -> None:
        """Discard obsolete commercial routing state from earlier local builds."""
        conn.execute("UPDATE workflow_runs SET execution_config_revision_id=NULL")
        conn.execute("DROP TABLE IF EXISTS api_model_bindings")
        conn.execute("ALTER TABLE execution_config_revisions RENAME TO execution_config_revisions_legacy")
        conn.execute(
            """CREATE TABLE execution_config_revisions (
                id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                workflow_run_id TEXT REFERENCES workflow_runs(id) ON DELETE SET NULL,
                revision INTEGER NOT NULL,
                connection_id TEXT,
                provider_group TEXT NOT NULL CHECK(provider_group IN ('openai','claude')),
                step_agent_bindings TEXT NOT NULL DEFAULT '{}',
                context_window_snapshot TEXT NOT NULL DEFAULT '{}',
                connection_snapshot TEXT NOT NULL DEFAULT '{}',
                configuration_signature TEXT NOT NULL,
                effective_from_event_id INTEGER,
                created_at TEXT NOT NULL,
                UNIQUE(workflow_id,revision)
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_execution_config_workflow "
            "ON execution_config_revisions(workflow_id,revision DESC)"
        )
        conn.execute(
            """INSERT INTO execution_config_revisions(
                   id,workflow_id,workflow_run_id,revision,connection_id,provider_group,
                   step_agent_bindings,context_window_snapshot,connection_snapshot,
                   configuration_signature,effective_from_event_id,created_at)
               SELECT id,workflow_id,workflow_run_id,revision,connection_id,provider_group,
                      step_agent_bindings,context_window_snapshot,connection_snapshot,
                      configuration_signature,effective_from_event_id,created_at
               FROM execution_config_revisions_legacy"""
        )
        conn.execute("DROP TABLE execution_config_revisions_legacy")

    def schema_version(self) -> int:
        return self._schema_version()

    def migration_history(self) -> list[dict[str, Any]]:
        names = {version: name for version, name, _handler in MIGRATIONS}
        rows = self.all("SELECT version,applied_at FROM schema_migrations ORDER BY version")
        for row in rows:
            row["name"] = names.get(int(row["version"]), "unknown")
        return rows

    def create_workflow_run(
        self,
        workflow_id: str,
        *,
        run_id: str | None = None,
        trigger: str = "start",
        status: str = "queued",
        input_hash: str | None = None,
        resume_cursor: Any = None,
    ) -> dict[str, Any]:
        run_id = run_id or f"wrun_{uuid4().hex}"
        timestamp = now()
        with self._write_lock, self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(attempt),0)+1 FROM workflow_runs WHERE workflow_id=?",
                (workflow_id,),
            ).fetchone()
            attempt = int(row[0])
            conn.execute(
                "INSERT INTO workflow_runs(id,workflow_id,attempt,trigger,status,input_hash,resume_cursor,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    workflow_id,
                    attempt,
                    trigger,
                    status,
                    input_hash,
                    _json(resume_cursor, {}),
                    timestamp,
                    timestamp,
                ),
            )
        return self.one("SELECT * FROM workflow_runs WHERE id=?", (run_id,)) or {}

    def create_step_run(
        self,
        workflow_run_id: str,
        step_name: str,
        *,
        step_run_id: str | None = None,
        workflow_step_id: int | None = None,
        status: str = "queued",
        input_hash: str | None = None,
        resume_cursor: Any = None,
        overlay_dir: str | None = None,
    ) -> dict[str, Any]:
        step_run_id = step_run_id or f"srun_{uuid4().hex}"
        timestamp = now()
        with self._write_lock, self.connect() as conn:
            workflow_run = conn.execute(
                "SELECT workflow_id FROM workflow_runs WHERE id=?", (workflow_run_id,)
            ).fetchone()
            if not workflow_run:
                raise ValueError(f"Unknown workflow run: {workflow_run_id}")
            row = conn.execute(
                "SELECT COALESCE(MAX(attempt),0)+1 FROM step_runs WHERE workflow_run_id=? AND step_name=?",
                (workflow_run_id, step_name),
            ).fetchone()
            attempt = int(row[0])
            conn.execute(
                "INSERT INTO step_runs(id,workflow_run_id,workflow_id,workflow_step_id,step_name,attempt,status,input_hash,resume_cursor,overlay_dir,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    step_run_id,
                    workflow_run_id,
                    workflow_run["workflow_id"],
                    workflow_step_id,
                    step_name,
                    attempt,
                    status,
                    input_hash,
                    _json(resume_cursor, {}),
                    overlay_dir,
                    timestamp,
                    timestamp,
                ),
            )
        return self.one("SELECT * FROM step_runs WHERE id=?", (step_run_id,)) or {}

    def record_artifact_version(
        self,
        workflow_id: str,
        file_path: str,
        content_hash: str,
        *,
        artifact_id: str | None = None,
        workflow_run_id: str | None = None,
        step_run_id: str | None = None,
        size_bytes: int = 0,
        state: str = "staged",
        storage_path: str | None = None,
        metadata: Any = None,
    ) -> dict[str, Any]:
        artifact_id = artifact_id or f"artifact_{uuid4().hex}"
        timestamp = now()
        with self._write_lock, self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM artifact_versions WHERE workflow_id=? AND file_path=?",
                (workflow_id, file_path),
            ).fetchone()
            version = int(row[0])
            conn.execute(
                "INSERT INTO artifact_versions(id,workflow_id,workflow_run_id,step_run_id,file_path,version,content_hash,size_bytes,state,storage_path,metadata,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    artifact_id,
                    workflow_id,
                    workflow_run_id,
                    step_run_id,
                    file_path,
                    version,
                    content_hash,
                    size_bytes,
                    state,
                    storage_path,
                    _json(metadata, {}),
                    timestamp,
                ),
            )
            if state == "committed":
                conn.execute(
                    """INSERT INTO artifact_current(
                           workflow_id,file_path,artifact_version_id,content_hash,size_bytes,updated_at)
                       VALUES(?,?,?,?,?,?)
                       ON CONFLICT(workflow_id,file_path) DO UPDATE SET
                           artifact_version_id=excluded.artifact_version_id,
                           content_hash=excluded.content_hash,
                           size_bytes=excluded.size_bytes,
                           updated_at=excluded.updated_at""",
                    (workflow_id, file_path, artifact_id, content_hash, size_bytes, timestamp),
                )
        return self.one("SELECT * FROM artifact_versions WHERE id=?", (artifact_id,)) or {}

    def create_step_revision(
        self,
        workflow_id: str,
        step_name: str,
        action: str,
        *,
        revision_id: str | None = None,
        checkpoint_id: int | None = None,
        run_id: str | None = None,
        feedback: str = "",
        status: str = "pending",
    ) -> dict[str, Any]:
        revision_id = revision_id or f"revision_{uuid4().hex}"
        with self._write_lock, self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(revision_no),0)+1 FROM step_revisions WHERE workflow_id=? AND step_name=?",
                (workflow_id, step_name),
            ).fetchone()
            revision_no = int(row[0])
            conn.execute(
                "INSERT INTO step_revisions(id,workflow_id,step_name,checkpoint_id,revision_no,action,feedback,status,run_id,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    revision_id,
                    workflow_id,
                    step_name,
                    checkpoint_id,
                    revision_no,
                    action,
                    feedback,
                    status,
                    run_id,
                    now(),
                ),
            )
        return self.one("SELECT * FROM step_revisions WHERE id=?", (revision_id,)) or {}

    def add_checkpoint_feedback(
        self,
        revision_id: str,
        feedback_text: str,
        *,
        feedback_id: str | None = None,
    ) -> dict[str, Any]:
        feedback_id = feedback_id or f"feedback_{uuid4().hex}"
        with self._write_lock, self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(item_order),0)+1 FROM checkpoint_feedback WHERE revision_id=?",
                (revision_id,),
            ).fetchone()
            item_order = int(row[0])
            conn.execute(
                "INSERT INTO checkpoint_feedback(id,revision_id,item_order,feedback_text,created_at) VALUES(?,?,?,?,?)",
                (feedback_id, revision_id, item_order, feedback_text, now()),
            )
        return self.one("SELECT * FROM checkpoint_feedback WHERE id=?", (feedback_id,)) or {}

    def apply_step_revision(
        self,
        revision_id: str,
        *,
        status: str,
        resolution: Any = None,
    ) -> None:
        self.execute(
            "UPDATE step_revisions SET status=?,resolution=?,applied_at=? WHERE id=?",
            (
                status,
                _json(resolution, {}),
                now(),
                revision_id,
            ),
        )

    def begin_tool_execution(
        self,
        workflow_id: str,
        tool_name: str,
        idempotency_key: str,
        *,
        execution_id: str | None = None,
        workflow_run_id: str | None = None,
        step_run_id: str | None = None,
        transport: str | None = None,
        call_id: str | None = None,
        arguments: Any = None,
        arguments_hash: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        execution_id = execution_id or f"tool_{uuid4().hex}"
        timestamp = now()
        with self._write_lock, self.connect() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO tool_executions(id,workflow_id,workflow_run_id,step_run_id,tool_name,transport,call_id,idempotency_key,arguments,arguments_hash,created_at,started_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    execution_id,
                    workflow_id,
                    workflow_run_id,
                    step_run_id,
                    tool_name,
                    transport,
                    call_id,
                    idempotency_key,
                    _json(arguments, {}),
                    arguments_hash,
                    timestamp,
                    timestamp,
                ),
            )
            created = cursor.rowcount == 1
            row = conn.execute(
                "SELECT * FROM tool_executions WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        return (dict(row) if row else {}, created)

    def complete_tool_execution(
        self,
        execution_id: str,
        *,
        status: str,
        result: Any = None,
        result_hash: str | None = None,
        error_message: str | None = None,
    ) -> None:
        result_text = result if isinstance(result, str) else None
        if result is not None and result_text is None:
            result_text = _json(result, {})
        self.execute(
            "UPDATE tool_executions SET status=?,result_text=?,result_hash=?,error_message=?,completed_at=? WHERE id=?",
            (
                status,
                result_text,
                result_hash,
                error_message,
                now(),
                execution_id,
            ),
        )

    def append_event(
        self,
        workflow_id: str,
        event_type: str,
        *,
        level: str = "info",
        payload: Any = None,
        workflow_run_id: str | None = None,
        step_run_id: str | None = None,
    ) -> int:
        return self.execute(
            "INSERT INTO event_log(workflow_id,workflow_run_id,step_run_id,event_type,level,payload,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                workflow_id,
                workflow_run_id,
                step_run_id,
                event_type,
                level,
                _json(payload, {}),
                now(),
            ),
        )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def execute(self, sql: str, values: tuple[Any, ...] = ()) -> int:
        with self._write_lock, self.connect() as conn:
            cursor = conn.execute(sql, values)
            return cursor.lastrowid

    def execute_many(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        with self._write_lock, self.connect() as conn:
            conn.executemany(sql, rows)

    def one(self, sql: str, values: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(sql, values).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, values: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(sql, values).fetchall()
        return [dict(row) for row in rows]

    def add_log(self, workflow_id: str, step_name: str | None, level: str, message: str) -> int:
        return self.execute(
            "INSERT INTO workflow_logs(workflow_id,step_name,level,message,created_at) VALUES(?,?,?,?,?)",
            (workflow_id, step_name, level, message, now()),
        )

    def workflow(self, workflow_id: str) -> dict[str, Any] | None:
        workflow = self.one("SELECT * FROM workflows WHERE id=?", (workflow_id,))
        if not workflow:
            return None
        workflow["params"] = json.loads(workflow["params"] or "{}")
        workflow["enable_checkpoints"] = bool(workflow["enable_checkpoints"])
        workflow["runtime_snapshot"] = json.loads(workflow.get("runtime_snapshot") or "{}")
        steps = self.all(
            "SELECT * FROM workflow_steps WHERE workflow_id=? ORDER BY step_order", (workflow_id,)
        )
        for step in steps:
            step["output_files"] = json.loads(step["output_files"] or "[]")
            step["has_checkpoint"] = bool(step["has_checkpoint"])
        workflow["steps"] = steps
        return workflow


db = Database()
