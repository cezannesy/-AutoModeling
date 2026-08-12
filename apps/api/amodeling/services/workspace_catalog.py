from __future__ import annotations

import hashlib
import mimetypes
from pathlib import Path
from typing import Iterable, TYPE_CHECKING

from ..database import db, now

if TYPE_CHECKING:
    from .policy import StepPolicy


def _visible(relative: str) -> bool:
    normalized = relative.replace("\\", "/").strip("/")
    # This signed template identity is an execution input, not user-visible
    # workspace state. It must be materialized for paper generation while the
    # rest of .mas and other hidden files remain outside ordinary Agent context.
    if normalized == "paper/.template-manifest.json":
        return True
    # NOTE: `.skill-library/**` deliberately stays INVISIBLE here. It has to reach
    # the Agent's overlay view, but it is read-only reference material, not
    # workspace state — registering it in the catalog listed 72 playbook files as
    # workspace artifacts/documents in the user's formal file area. StepOverlay
    # therefore materializes it separately (see _materialize_reference_library).
    return not any(part.startswith(".") for part in Path(normalized).parts)


def _semantic_type(path: Path) -> str:
    suffix = path.suffix.lower()
    # Modeling-stage scripts are retained for audit only.  They are deliberately
    # excluded from the programming-stage implementation context and execution.
    if suffix in {".py", ".r", ".m", ".jl"} and "modeling" in {
        part.lower() for part in path.parts
    }:
        return "legacy_unowned"
    if suffix in {".json", ".csv", ".parquet", ".pq", ".xlsx", ".xls"}:
        return "structured_data"
    if suffix in {".png", ".jpg", ".jpeg", ".svg", ".pdf"} and "figure" in path.parts:
        return "figure"
    if suffix in {".md", ".tex", ".docx", ".pdf"}:
        return "document"
    if suffix in {".py", ".r", ".m", ".jl"}:
        return "source_code"
    return "artifact"


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class WorkspaceCatalog:
    def ensure(self, workflow_id: str, root: Path) -> None:
        self._purge_invisible(workflow_id)
        existing = db.one(
            "SELECT 1 AS found FROM workspace_versions WHERE workflow_id=? LIMIT 1",
            (workflow_id,),
        )
        if existing:
            return
        self.refresh(workflow_id, root, reason="initial_scan")

    @staticmethod
    def _purge_invisible(workflow_id: str) -> None:
        """Retire rows for paths that are no longer workspace state.

        ``refresh`` skips invisible paths rather than retiring them, so rows written
        while a path was briefly considered visible would linger as live artifacts
        forever. One release did exactly that with ``.skill-library/**`` and listed 72
        reference playbooks in the user's formal file area; this heals those
        workspaces on their next run instead of requiring a manual database edit.
        """
        rows = db.all(
            "SELECT file_path FROM workspace_files WHERE workflow_id=? AND is_deleted=0",
            (workflow_id,),
        )
        stale = [str(row["file_path"]) for row in rows if not _visible(str(row["file_path"]))]
        for relative in stale:
            db.execute(
                "UPDATE workspace_files SET is_deleted=1,indexed_at=? "
                "WHERE workflow_id=? AND file_path=?",
                (now(), workflow_id, relative),
            )

    def refresh(
        self,
        workflow_id: str,
        root: Path,
        *,
        paths: Iterable[str] | None = None,
        reason: str = "update",
    ) -> int:
        root = root.resolve()
        selected = None if paths is None else sorted({str(item).replace("\\", "/").strip("/") for item in paths})
        if selected is None:
            selected = [
                path.relative_to(root).as_posix()
                for path in root.rglob("*")
                if path.is_file() and _visible(path.relative_to(root).as_posix())
            ]
            known = db.all(
                "SELECT file_path FROM workspace_files WHERE workflow_id=? AND is_deleted=0",
                (workflow_id,),
            )
            selected = sorted(set(selected) | {str(row["file_path"]) for row in known})

        changes: list[tuple[str, Path | None, int, int, str]] = []
        for relative in selected:
            if not relative or not _visible(relative):
                continue
            path = (root / relative).resolve()
            try:
                path.relative_to(root)
            except ValueError:
                continue
            current = db.one(
                "SELECT content_hash,size_bytes,modified_ns,is_deleted FROM workspace_files "
                "WHERE workflow_id=? AND file_path=?",
                (workflow_id, relative),
            )
            if not path.is_file():
                if current and not current.get("is_deleted"):
                    changes.append((relative, None, 0, 0, ""))
                continue
            stat = path.stat()
            if (
                current
                and not current.get("is_deleted")
                and int(current["size_bytes"]) == stat.st_size
                and int(current["modified_ns"]) == stat.st_mtime_ns
            ):
                continue
            content_hash = _digest(path)
            if current and not current.get("is_deleted") and current.get("content_hash") == content_hash:
                db.execute(
                    "UPDATE workspace_files SET size_bytes=?,modified_ns=?,indexed_at=? "
                    "WHERE workflow_id=? AND file_path=?",
                    (stat.st_size, stat.st_mtime_ns, now(), workflow_id, relative),
                )
                continue
            changes.append((relative, path, stat.st_size, stat.st_mtime_ns, content_hash))

        if not changes and db.one(
            "SELECT 1 AS found FROM workspace_versions WHERE workflow_id=? LIMIT 1", (workflow_id,)
        ):
            row = db.one(
                "SELECT MAX(version) AS version FROM workspace_versions WHERE workflow_id=?",
                (workflow_id,),
            )
            return int((row or {}).get("version") or 0)

        with db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM workspace_versions WHERE workflow_id=?",
                (workflow_id,),
            ).fetchone()
            version = int(row[0])
            timestamp = now()
            conn.execute(
                "INSERT INTO workspace_versions(workflow_id,version,reason,created_at) VALUES(?,?,?,?)",
                (workflow_id, version, reason, timestamp),
            )
            for relative, path, size, modified_ns, content_hash in changes:
                if path is None:
                    conn.execute(
                        "UPDATE workspace_files SET workspace_version=?,is_deleted=1,indexed_at=? "
                        "WHERE workflow_id=? AND file_path=?",
                        (version, timestamp, workflow_id, relative),
                    )
                    continue
                artifact = conn.execute(
                    "SELECT artifact_version_id FROM artifact_current "
                    "WHERE workflow_id=? AND file_path=?",
                    (workflow_id, relative),
                ).fetchone()
                conn.execute(
                    """INSERT INTO workspace_files(
                           workflow_id,file_path,workspace_version,artifact_version_id,content_hash,
                           size_bytes,modified_ns,mime_type,semantic_type,is_deleted,indexed_at)
                       VALUES(?,?,?,?,?,?,?,?,?,0,?)
                       ON CONFLICT(workflow_id,file_path) DO UPDATE SET
                           workspace_version=excluded.workspace_version,
                           artifact_version_id=excluded.artifact_version_id,
                           content_hash=excluded.content_hash,size_bytes=excluded.size_bytes,
                           modified_ns=excluded.modified_ns,mime_type=excluded.mime_type,
                           semantic_type=excluded.semantic_type,is_deleted=0,indexed_at=excluded.indexed_at""",
                    (
                        workflow_id,
                        relative,
                        version,
                        artifact[0] if artifact else None,
                        content_hash,
                        size,
                        modified_ns,
                        mimetypes.guess_type(path.name)[0],
                        _semantic_type(path),
                        timestamp,
                    ),
                )
            conn.execute(
                "UPDATE workflows SET last_activity_at=?,updated_at=? WHERE id=?",
                (timestamp, timestamp, workflow_id),
            )
        return version

    def list(self, workflow_id: str, root: Path) -> list[dict[str, object]]:
        self.ensure(workflow_id, root)
        rows = db.all(
            "SELECT file_path,size_bytes,modified_ns FROM workspace_files "
            "WHERE workflow_id=? AND is_deleted=0 ORDER BY file_path",
            (workflow_id,),
        )
        return [
            {
                "name": Path(str(row["file_path"])).name,
                "path": row["file_path"],
                "dir": Path(str(row["file_path"])).parent.as_posix().replace(".", ""),
                "size": row["size_bytes"],
                "modified_at": int(row["modified_ns"]) / 1_000_000_000,
            }
            for row in rows
        ]

    def current_version(self, workflow_id: str, root: Path) -> int:
        self.ensure(workflow_id, root)
        row = db.one(
            "SELECT COALESCE(MAX(version),0) AS version FROM workspace_versions "
            "WHERE workflow_id=?",
            (workflow_id,),
        )
        return int((row or {}).get("version") or 0)

    def visible_files(
        self, workflow_id: str, root: Path, policy: "StepPolicy"
    ) -> list[dict[str, object]]:
        """Return catalog rows visible to one step without walking the filesystem."""
        self.ensure(workflow_id, root)
        rows = db.all(
            "SELECT file_path,workspace_version,artifact_version_id,content_hash,size_bytes,"
            "modified_ns,semantic_type FROM workspace_files "
            "WHERE workflow_id=? AND is_deleted=0 ORDER BY file_path",
            (workflow_id,),
        )
        return [row for row in rows if policy.can_read(str(row["file_path"]))]

    def input_version_key(
        self, workflow_id: str, root: Path, policy: "StepPolicy"
    ) -> str:
        """Build a cheap cache key from durable IDs, never by re-reading file bytes."""
        rows = self.visible_files(workflow_id, root, policy)
        parts = [
            f"{row['file_path']}:{row.get('artifact_version_id') or 'workspace'}:"
            f"{row['workspace_version']}"
            for row in rows
        ]
        return "wv:" + str(self.current_version(workflow_id, root)) + "|" + "|".join(parts)


workspace_catalog = WorkspaceCatalog()
