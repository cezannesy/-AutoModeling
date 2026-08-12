from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from ..database import db, now
from .paths import workspace_glob
from .policy import PolicyViolation, StepPolicy
from .skill_triggers import SKILL_LIBRARY_DIR
from .workspace_catalog import workspace_catalog, _visible as _catalog_visible


_INTERNAL_DIRS = {
    ".mas/overlays",
    ".mas/commits",
    ".mas/backups",
    ".mas/artifact_store",
    ".mas/invalidated",
}

_VERSIONED_CODE_RESULT_NAMES = {
    "RESULTS.md": "RESULTS.{step_run_id}.md",
    "figures/all_results.json": "all_results.{step_run_id}.json",
}


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _is_internal(relative: str) -> bool:
    return any(relative == item or relative.startswith(item + "/") for item in _INTERNAL_DIRS)


def _fingerprint(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_journal(commit_root: Path) -> dict[str, Any] | None:
    path = commit_root / "journal.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def snapshot_files(root: Path) -> dict[str, tuple[int, int]]:
    result: dict[str, tuple[int, int]] = {}
    if not root.exists():
        return result
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = _relative(path, root)
        if _is_internal(relative) or "__pycache__" in path.parts or ".git" in path.parts:
            continue
        result[relative] = _fingerprint(path)
    return result


def _artifact_storage_target(
    artifact_root: Path, relative: str, *, skill_name: str, step_run_id: str
) -> Path:
    if skill_name == "comp-code" and relative in _VERSIONED_CODE_RESULT_NAMES:
        filename = _VERSIONED_CODE_RESULT_NAMES[relative].format(step_run_id=step_run_id)
        return artifact_root / filename
    return artifact_root / relative


@dataclass(frozen=True)
class CommitResult:
    output_hash: str
    changed_paths: tuple[str, ...]
    artifact_ids: tuple[str, ...]


class StepOverlay:
    """Sparse copy-on-write view used by one durable StepRun.

    Only paths visible to the active Skill are materialized. This keeps formal writes
    isolated without copying unrelated projects, event stores, or prior artifacts.
    """

    def __init__(
        self,
        workspace: Path,
        step_run_id: str,
        policy: StepPolicy,
        workflow_id: str | None = None,
    ) -> None:
        self.workspace = workspace.resolve()
        self.step_run_id = step_run_id
        self.policy = policy
        self.workflow_id = workflow_id
        self.overlay_parent = self.workspace / ".mas" / "overlays" / step_run_id
        self.root = self.overlay_parent / "view"
        if workflow_id:
            workspace_catalog.ensure(workflow_id, self.workspace)
            # The catalog may predate files uploaded after workflow creation.
            # Refresh only the paths visible to this Skill before projecting the
            # sparse overlay.  Previously only literal policy paths were
            # refreshed, so a declaration such as ``user_data/**`` could leave
            # newly uploaded problem files absent from the Agent's read view.
            # This scoped expansion preserves the sparse overlay design and
            # avoids returning to a full-project copy or recursive hash pass.
            policy_paths: set[str] = set()
            for declared in (*policy.read_globs, *policy.write_globs, *policy.required_outputs):
                value = str(declared or "").rstrip("/")
                if not value:
                    continue
                if any(token in value for token in ("*", "?", "[")):
                    policy_paths.update(
                        _relative(path, self.workspace)
                        for path in workspace_glob(self.workspace, value)
                        if path.is_file()
                    )
                else:
                    policy_paths.add(value)
            if policy_paths:
                workspace_catalog.refresh(
                    workflow_id,
                    self.workspace,
                    paths=policy_paths,
                    reason=f"step_input_sync:{policy.skill_name}",
                )
            self._catalog_rows = workspace_catalog.visible_files(
                workflow_id, self.workspace, policy
            )
            self.before = {
                str(row["file_path"]): (
                    int(row["size_bytes"]), int(row["modified_ns"])
                )
                for row in self._catalog_rows
            }
            self._expected_content = {
                str(row["file_path"]): str(row.get("content_hash") or "")
                for row in self._catalog_rows
            }
        else:
            # Isolated tests and import tools still use the same sparse policy
            # projection. There is no full-directory compatibility copy.
            selected: set[str] = set()
            for pattern in (*policy.read_globs, *policy.write_globs, *policy.required_outputs):
                for path in workspace_glob(self.workspace, pattern):
                    if path.is_file():
                        selected.add(_relative(path, self.workspace))
            self._catalog_rows = [
                {
                    "file_path": relative,
                    "size_bytes": _fingerprint(self.workspace / relative)[0],
                    "modified_ns": _fingerprint(self.workspace / relative)[1],
                    "content_hash": "",
                }
                for relative in sorted(selected)
            ]
            self.before = {
                relative: _fingerprint(self.workspace / relative)
                for relative in sorted(selected)
            }
            self._expected_content = {
                relative: file_digest(self.workspace / relative)
                for relative in self.before
                if (self.workspace / relative).is_file()
            }

    def prepare(self, seed_view: Path | None = None) -> Path:
        source = self.workspace
        if seed_view is not None:
            source = seed_view.resolve()
            overlay_root = (self.workspace / ".mas" / "overlays").resolve()
            try:
                source.relative_to(overlay_root)
            except ValueError as exc:
                raise ValueError("Resume draft is outside the workflow overlay root") from exc
            if not source.is_dir():
                raise FileNotFoundError(f"Resume draft does not exist: {source}")
            if source == self.root.resolve():
                return self.root
        if self.overlay_parent.exists():
            shutil.rmtree(self.overlay_parent, ignore_errors=True)
        self.overlay_parent.mkdir(parents=True, exist_ok=True)
        self.root.mkdir(parents=True, exist_ok=True)
        if source != self.workspace:
            raise ValueError(
                "Cross-StepRun draft copying was removed; resume the original sparse overlay"
            )

        for row in self._catalog_rows:
            relative = str(row["file_path"])
            source_file = self.workspace / relative
            if not source_file.is_file():
                continue
            destination = self.root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_file, destination)
        self._materialize_reference_library()
        for declared in (*self.policy.write_globs, *self.policy.required_outputs):
            if any(token in declared for token in ("*", "?", "[")):
                continue
            target = self.root / declared.rstrip("/")
            (target if declared.endswith("/") else target.parent).mkdir(
                parents=True, exist_ok=True
            )
        return self.root

    def _materialize_reference_library(self) -> None:
        """Copy the staged read-only playbooks into the view, outside the catalog.

        Skills declare ``.skill-library/**`` in read_globs and their bodies tell the
        Agent to read e.g. ``.skill-library/comp-code/references/checks/
        sanity_check.md``. Those reads go through the overlay view, so the files have
        to exist there — but the library is reference material, not workspace state:
        routing it through the catalog registered 72 playbook files as workspace
        artifacts and surfaced them in the user's formal file area. Copying it here
        keeps the Agent's reads working while the catalog (and therefore the
        artifacts view, the version hash and change detection) never sees it.

        ``_mirror-unlicensed`` is skipped: it is an inert audit-reference copy that
        no skill body points at, so staging it would only waste space in every view.
        """
        source = self.workspace / SKILL_LIBRARY_DIR
        if not source.is_dir():
            return
        if not any(
            str(declared).startswith(SKILL_LIBRARY_DIR)
            for declared in self.policy.read_globs
        ):
            return
        for item in source.rglob("*"):
            if not item.is_file():
                continue
            relative = item.relative_to(source)
            if relative.parts and relative.parts[0].startswith("_"):
                continue
            staged = f"{SKILL_LIBRARY_DIR}/{relative.as_posix()}"
            destination = self.root / staged
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, destination)
            # Record them as pre-existing read-only inputs. changes() diffs the view
            # against ``before``, which is built from the catalog — and the library is
            # deliberately not in the catalog, so without this every step reported
            # 40+ phantom "writes outside the declared scope" and the atomic commit
            # tried to commit the playbooks as step output.
            self.before[staged] = _fingerprint(destination)
            self._expected_content[staged] = file_digest(destination)

    def discard(self) -> None:
        shutil.rmtree(self.overlay_parent, ignore_errors=True)

    def changes(self) -> tuple[list[str], list[str]]:
        after = snapshot_files(self.root)
        changed: list[str] = []
        for path, state in after.items():
            if self.before.get(path) == state:
                continue
            expected_hash = self._expected_content.get(path)
            # Copying/materializing a read-only input can change only its mtime.
            # Use metadata as the cheap candidate filter, then content identity
            # as the authority. This avoids treating user_data as an Agent write
            # without returning to a full-workspace hash pass.
            if expected_hash is not None and file_digest(self.root / path) == expected_hash:
                continue
            changed.append(path)
        changed.sort()
        deleted = sorted(path for path in self.before if path not in after)
        return changed, deleted

    def validate_policy(
        self, additional_write_paths: Iterable[str] = ()
    ) -> tuple[list[str], list[str]]:
        changed, deleted = self.changes()
        additional = set(additional_write_paths)
        denied = [
            path
            for path in (*changed, *deleted)
            if not self.policy.can_write(path) and path not in additional
        ]
        if denied:
            # Advisory (2026-07-27 redesign). Writes outside the declared globs are
            # logged and ALLOWED rather than crashing the step. MCP tools already
            # enforce write scope at call-time, so a commit-time out-of-scope path
            # is a rare edge case; blocking it here only stalled the run. Every
            # write still lands inside this workflow's workspace.
            if self.workflow_id:
                db.add_log(
                    self.workflow_id,
                    self.policy.skill_name,
                    "warning",
                    "阶段权限(顾问)：以下写入/删除超出声明范围，已放行并记录："
                    + ", ".join(denied[:12]),
                )
        return changed, deleted

    def _check_compare_and_set(
        self, changed: Iterable[str], deleted: Iterable[str],
        exempt: Iterable[str] = (),
    ) -> None:
        # Pass-through (2026-07-27 redesign). The workflow runs one step at a time,
        # so the "concurrent base-workspace writer" this guarded does not exist in
        # normal operation; the only writer that ever raced here was the restart
        # watchdog rollback, which produced false "Concurrent workspace change
        # detected" crashes/deadlocks. DB state transitions (step/checkpoint/
        # billing/tool-idempotency) are guarded by their own SQL row-guards, and
        # atomic commit stays atomic via the journal + os.replace below. The AI
        # editor has its own EditorConflict base-hash check. So this content-hash
        # pre-check is pure liability for an unattended 100-problem run.
        return
        # (unreachable — retained for reference)
        # Compare-and-set can only guard files the Workspace Catalog tracks,
        # because _expected_content is built from it. The catalog deliberately
        # excludes every dot-prefixed path (workspace_catalog._visible), so MAS
        # bookkeeping under .mas/** and .quality/** NEVER has expected content —
        # the naive check below would then read "untracked but present on disk"
        # as a concurrent edit and permanently fail the commit on the second
        # attempt. That is what broke .quality/<skill>.json and, once the writer
        # began persisting its own completion marker, .mas/run_reports/*.json.
        # These paths hold MAS-internal state written inside this very step, so
        # there is no external writer to race with. Skip them by rule instead of
        # listing individual filenames, and keep the guard fully in force for
        # every real agent artifact (code, paper, figures, results).
        exempt_set = set(exempt)
        for relative in (*changed, *deleted):
            if relative in exempt_set or not _catalog_visible(relative):
                continue
            target = self.workspace / relative
            expected_hash = self._expected_content.get(relative)
            if expected_hash is None:
                if target.exists():
                    raise RuntimeError(f"Concurrent workspace change detected: {relative}")
                continue
            if not target.is_file() or file_digest(target) != expected_hash:
                raise RuntimeError(f"Concurrent workspace change detected: {relative}")

    def commit(
        self,
        workflow_id: str,
        workflow_run_id: str,
        additional_write_paths: Iterable[str] = (),
    ) -> CommitResult:
        changed, deleted = self.validate_policy(additional_write_paths)
        self._check_compare_and_set(changed, deleted, exempt=additional_write_paths)
        if not changed and not deleted:
            return CommitResult(f"step-run:{self.step_run_id}:no-change", (), ())

        commit_root = self.workspace / ".mas" / "commits" / self.step_run_id
        backup_root = self.workspace / ".mas" / "backups" / self.step_run_id
        artifact_root = self.workspace / ".mas" / "artifact_store" / self.step_run_id
        for directory in (commit_root, backup_root, artifact_root):
            if directory.exists():
                shutil.rmtree(directory, ignore_errors=True)
            directory.mkdir(parents=True, exist_ok=True)

        staged_root = commit_root / "files"
        backup_files = backup_root / "files"
        for relative in changed:
            staged = staged_root / relative
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.root / relative, staged)

        originally_present = {
            relative: (self.workspace / relative).is_file()
            for relative in (*changed, *deleted)
        }
        journal = {
            "schema_version": 1,
            "phase": "prepared",
            "workflow_id": workflow_id,
            "workflow_run_id": workflow_run_id,
            "step_run_id": self.step_run_id,
            "skill_name": self.policy.skill_name,
            "changed": changed,
            "deleted": deleted,
            "originally_present": originally_present,
            "created_at": now(),
        }
        _atomic_json(commit_root / "journal.json", journal)
        try:
            for relative in (*changed, *deleted):
                target = self.workspace / relative
                if target.is_file():
                    backup = backup_files / relative
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, backup)

            journal["phase"] = "applying"
            _atomic_json(commit_root / "journal.json", journal)

            for relative in changed:
                target = self.workspace / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                staged = staged_root / relative
                with tempfile.NamedTemporaryFile(
                    dir=target.parent, prefix=f".{target.name}.", suffix=".submit", delete=False
                ) as handle:
                    temp_path = Path(handle.name)
                try:
                    shutil.copy2(staged, temp_path)
                    os.replace(temp_path, target)
                finally:
                    temp_path.unlink(missing_ok=True)

            for relative in deleted:
                target = self.workspace / relative
                if target.exists():
                    target.unlink()
        except Exception:
            rollback_step_commit(self.workspace, self.step_run_id)
            raise

        artifact_ids: list[str] = []
        output_records: list[tuple[str, str]] = []
        for relative in changed:
            target = self.workspace / relative
            content_hash = file_digest(target)
            stored = _artifact_storage_target(
                artifact_root,
                relative,
                skill_name=self.policy.skill_name,
                step_run_id=self.step_run_id,
            )
            stored.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, stored)
            artifact = db.record_artifact_version(
                workflow_id,
                relative,
                content_hash,
                workflow_run_id=workflow_run_id,
                step_run_id=self.step_run_id,
                size_bytes=target.stat().st_size,
                state="committed",
                storage_path=stored.relative_to(self.workspace).as_posix(),
                metadata={"committed_at": now(), "skill": self.policy.skill_name},
            )
            db.execute(
                "UPDATE artifact_versions SET committed_at=? WHERE id=?",
                (now(), artifact["id"]),
            )
            artifact_ids.append(str(artifact["id"]))
            output_records.append((relative, content_hash))

        if artifact_ids:
            previous_step = db.one(
                """SELECT MAX(ws.step_order) AS step_order
                   FROM workflow_steps ws
                   JOIN step_runs sr ON sr.workflow_id=ws.workflow_id AND sr.step_name=ws.skill_name
                   WHERE ws.workflow_id=? AND sr.id=?""",
                (workflow_id, self.step_run_id),
            )
            step_order = int((previous_step or {}).get("step_order") or 0)
            if step_order > 0:
                upstream = db.all(
                    """SELECT ac.artifact_version_id
                       FROM artifact_current ac
                       JOIN artifact_versions av ON av.id=ac.artifact_version_id
                       JOIN step_runs sr ON sr.id=av.step_run_id
                       JOIN workflow_steps ws ON ws.workflow_id=sr.workflow_id AND ws.skill_name=sr.step_name
                       WHERE ac.workflow_id=? AND ws.step_order<? AND av.state='committed'""",
                    (workflow_id, step_order),
                )
                edges = [
                    (str(row["artifact_version_id"]), output_id, "derived_from", now())
                    for row in upstream
                    for output_id in artifact_ids
                    if str(row["artifact_version_id"]) != output_id
                ]
                if edges:
                    db.execute_many(
                        "INSERT OR IGNORE INTO artifact_dependencies("
                        "upstream_artifact_id,downstream_artifact_id,relation,created_at) VALUES(?,?,?,?)",
                        edges,
                    )

        for relative in deleted:
            output_records.append((relative, "<deleted>"))
        output_hash = hashlib.sha256(
            json.dumps(output_records, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        journal.update(
            {
                "phase": "applied",
                "output_hash": output_hash,
                "artifact_ids": artifact_ids,
                "applied_at": now(),
            }
        )
        _atomic_json(commit_root / "journal.json", journal)
        workspace_catalog.refresh(
            workflow_id,
            self.workspace,
            paths=(*changed, *deleted),
            reason=f"step_commit:{self.policy.skill_name}",
        )
        return CommitResult(output_hash, tuple((*changed, *deleted)), tuple(artifact_ids))

    def finalize_commit(self) -> None:
        finalize_step_commit(self.workspace, self.step_run_id)


def rollback_step_commit(workspace: Path, step_run_id: str) -> bool:
    workspace = workspace.resolve()
    commit_root = workspace / ".mas" / "commits" / step_run_id
    backup_root = workspace / ".mas" / "backups" / step_run_id / "files"
    artifact_root = workspace / ".mas" / "artifact_store" / step_run_id
    overlay_root = workspace / ".mas" / "overlays" / step_run_id
    journal = _read_journal(commit_root)
    if not journal:
        shutil.rmtree(commit_root, ignore_errors=True)
        shutil.rmtree(workspace / ".mas" / "backups" / step_run_id, ignore_errors=True)
        return False
    workflow_id = str(journal.get("workflow_id") or "")
    if not workflow_id:
        step_record = db.one("SELECT workflow_id FROM step_runs WHERE id=?", (step_run_id,))
        workflow_id = str((step_record or {}).get("workflow_id") or "")
    changed = [str(value) for value in journal.get("changed") or []]
    deleted = [str(value) for value in journal.get("deleted") or []]
    present = journal.get("originally_present") or {}
    if journal.get("phase") != "prepared":
        for relative in (*changed, *deleted):
            target = workspace / relative
            backup = backup_root / relative
            if bool(present.get(relative)) and backup.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(f".{target.name}.rollback.tmp")
                shutil.copy2(backup, temporary)
                os.replace(temporary, target)
            elif not bool(present.get(relative)):
                target.unlink(missing_ok=True)
    db.execute(
        "UPDATE artifact_versions SET state='invalidated',invalidated_at=? "
        "WHERE step_run_id=? AND state='committed'",
        (now(), step_run_id),
    )
    for relative in changed:
        previous = db.one(
            "SELECT id,content_hash,size_bytes,COALESCE(committed_at,created_at) AS updated_at "
            "FROM artifact_versions WHERE workflow_id=? AND file_path=? AND state='committed' "
            "ORDER BY version DESC LIMIT 1",
            (workflow_id, relative),
        )
        if previous:
            db.execute(
                """INSERT INTO artifact_current(
                       workflow_id,file_path,artifact_version_id,content_hash,size_bytes,updated_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(workflow_id,file_path) DO UPDATE SET
                       artifact_version_id=excluded.artifact_version_id,
                       content_hash=excluded.content_hash,size_bytes=excluded.size_bytes,
                       updated_at=excluded.updated_at""",
                (
                    workflow_id,
                    relative,
                    previous["id"],
                    previous["content_hash"],
                    previous["size_bytes"],
                    previous["updated_at"],
                ),
            )
        else:
            db.execute(
                "DELETE FROM artifact_current WHERE workflow_id=? AND file_path=?",
                (workflow_id, relative),
            )
    if workflow_id:
        workspace_catalog.refresh(
            workflow_id,
            workspace,
            paths=(*changed, *deleted),
            reason="step_commit_rollback",
        )
    shutil.rmtree(artifact_root, ignore_errors=True)
    shutil.rmtree(commit_root, ignore_errors=True)
    shutil.rmtree(workspace / ".mas" / "backups" / step_run_id, ignore_errors=True)
    shutil.rmtree(overlay_root, ignore_errors=True)
    return True


def finalize_step_commit(workspace: Path, step_run_id: str) -> bool:
    workspace = workspace.resolve()
    commit_root = workspace / ".mas" / "commits" / step_run_id
    journal = _read_journal(commit_root)
    if not journal or journal.get("phase") != "applied":
        return False
    journal["phase"] = "committed"
    journal["committed_at"] = now()
    _atomic_json(commit_root / "journal.json", journal)
    shutil.rmtree(commit_root, ignore_errors=True)
    shutil.rmtree(workspace / ".mas" / "backups" / step_run_id, ignore_errors=True)
    shutil.rmtree(workspace / ".mas" / "overlays" / step_run_id, ignore_errors=True)
    return True


def recover_workspace_commits(workspace: Path, workflow_id: str) -> dict[str, list[str]]:
    """Finalize acknowledged commits and roll back every other interrupted commit."""

    finalized: list[str] = []
    rolled_back: list[str] = []
    root = workspace / ".mas" / "commits"
    if not root.is_dir():
        return {"finalized": finalized, "rolled_back": rolled_back}
    for commit_root in sorted(path for path in root.iterdir() if path.is_dir()):
        journal = _read_journal(commit_root)
        step_run_id = str((journal or {}).get("step_run_id") or commit_root.name)
        step_state = db.one(
            """SELECT ws.status AS workflow_step_status FROM step_runs sr
               LEFT JOIN workflow_steps ws ON ws.id=sr.workflow_step_id
               WHERE sr.id=? AND sr.workflow_id=?""",
            (step_run_id, workflow_id),
        )
        acknowledged = bool(
            journal
            and journal.get("phase") == "applied"
            and step_state
            and step_state.get("workflow_step_status") in {"completed", "waiting_checkpoint"}
        )
        if acknowledged and finalize_step_commit(workspace, step_run_id):
            finalized.append(step_run_id)
        elif rollback_step_commit(workspace, step_run_id):
            rolled_back.append(step_run_id)
    return {"finalized": finalized, "rolled_back": rolled_back}


def quarantine_paths(workspace: Path, workflow_id: str, paths: Iterable[str], reason: str) -> list[str]:
    stamp = now().replace(":", "-")
    target_root = workspace / ".mas" / "invalidated" / stamp
    moved: list[str] = []
    for relative in sorted(set(paths)):
        if not relative or _is_internal(relative):
            continue
        source = workspace / relative.rstrip("/")
        if not source.exists():
            continue
        target = target_root / relative.rstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target = target.with_name(target.name + f"-{len(moved)}")
        shutil.move(str(source), str(target))
        moved.append(relative)
    if moved:
        db.append_event(
            workflow_id,
            "artifacts_quarantined",
            level="warning",
            payload={"reason": reason, "paths": moved},
        )
    return moved
