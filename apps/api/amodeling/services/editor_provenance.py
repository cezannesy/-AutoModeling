from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any

from ..database import db, now
from .paths import safe_path


class EditorConflict(RuntimeError):
    """The editor base version no longer matches the workspace."""


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.editor-{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(content, encoding="utf-8")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _matches_output(path: str, output: str) -> bool:
    rendered = output.replace("\\", "/")
    is_directory = rendered.endswith("/")
    output = rendered.strip("/")
    if not output:
        return False
    if path == output:
        return True
    if is_directory:
        return path.startswith(output + "/")
    # A primary output such as figures/ represents a generated directory.
    return output in {"figures", "code", "paper"} and path.startswith(output + "/")


def _producer_order(steps: list[dict[str, Any]], path: str) -> int | None:
    exact: list[int] = []
    for step in steps:
        outputs = json.loads(step.get("output_files") or "[]")
        if any(_matches_output(path, str(output)) for output in outputs):
            exact.append(int(step["step_order"]))
    if exact:
        # Shared manifests are extended by the later producer in the figure chain.
        return max(exact)

    skill_prefixes = (
        (("PROBLEM_ANALYSIS.md",), "comp-prob-analysis"),
        (("MODELING_REPORT.md", ".mas/handoffs/"), "comp-modeling"),
        (("code/", "RESULTS.md", "figures/all_results.json"), "comp-code"),
        (("figures/",), "paper-figure-html"),
        (("paper/", "CITATION_VERIFICATION_REPORT.md"), "comp-paper"),
    )
    for prefixes, skill in skill_prefixes:
        if not any(path == prefix or path.startswith(prefix) for prefix in prefixes):
            continue
        matching = [
            int(step["step_order"])
            for step in steps
            if str(step["skill_name"]) == skill
            or (skill == "comp-paper" and str(step["skill_name"]).startswith("comp-paper"))
            or (
                skill == "paper-figure-html"
                and str(step["skill_name"]).startswith("paper-figure")
            )
        ]
        if matching:
            return max(matching) if skill == "paper-figure-html" else min(matching)
    return None


def _downstream_artifact_paths(steps: list[dict[str, Any]], producer_order: int) -> set[str]:
    paths: set[str] = set()
    for step in steps:
        if int(step["step_order"]) <= producer_order:
            continue
        paths.update(
            str(item).replace("\\", "/")
            for item in json.loads(step["output_files"] or "[]")
        )
    return paths


def _artifact_is_downstream(path: str, outputs: set[str]) -> bool:
    return any(_matches_output(path, output) for output in outputs)


def commit_editor_change(
    workflow_id: str,
    root: Path,
    path: str,
    content: str,
    *,
    expected_hash: str | None,
    reason: str,
    proposal_id: str | None = None,
) -> dict[str, Any]:
    """Commit one editor mutation and invalidate its derived state transactionally."""

    normalized = Path(path.replace("\\", "/")).as_posix()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    target = safe_path(root, normalized)
    existed = target.is_file()
    current = target.read_text(encoding="utf-8", errors="replace") if existed else ""
    base_hash = content_hash(current)
    if expected_hash is not None and base_hash != expected_hash:
        raise EditorConflict("The file changed after this proposal was created")

    timestamp = now()
    version_id = uuid.uuid4().hex
    artifact_id = f"artifact_{uuid.uuid4().hex}"
    new_hash = content_hash(content)
    restored = False

    try:
        # One DB transaction protects all provenance markers.
        with db._write_lock, db.connect() as conn:
            locked_current = (
                target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
            )
            if content_hash(locked_current) != base_hash:
                raise EditorConflict(
                    "The file changed while this editor change was being committed"
                )
            current = locked_current
            steps = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM workflow_steps WHERE workflow_id=? ORDER BY step_order",
                    (workflow_id,),
                ).fetchall()
            ]
            if not steps:
                raise KeyError(workflow_id)
            producer_order = _producer_order(steps, normalized)
            downstream = [
                step
                for step in steps
                if producer_order is not None and int(step["step_order"]) > producer_order
            ]
            downstream_names = [str(step["skill_name"]) for step in downstream]
            downstream_outputs = (
                _downstream_artifact_paths(steps, producer_order)
                if producer_order is not None
                else set()
            )

            conn.execute(
                """INSERT INTO file_versions(
                   id,workflow_id,file_path,content,content_hash,reason,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (version_id, workflow_id, normalized, current, base_hash, reason, timestamp),
            )

            _atomic_write_text(target, content)

            invalidated_artifact_ids: list[str] = []
            active_artifacts = conn.execute(
                """SELECT a.id,a.file_path,s.step_name FROM artifact_versions AS a
                   LEFT JOIN step_runs AS s ON s.id=a.step_run_id
                   WHERE a.workflow_id=? AND a.state NOT IN ('invalidated','superseded')""",
                (workflow_id,),
            ).fetchall()
            for artifact in active_artifacts:
                artifact_path = str(artifact["file_path"]).replace("\\", "/")
                if (
                    artifact_path == normalized
                    or str(artifact["step_name"] or "") in downstream_names
                    or _artifact_is_downstream(artifact_path, downstream_outputs)
                ):
                    invalidated_artifact_ids.append(str(artifact["id"]))
            if invalidated_artifact_ids:
                conn.executemany(
                    """UPDATE artifact_versions
                       SET state='invalidated',invalidated_at=? WHERE id=?""",
                    [(timestamp, item) for item in invalidated_artifact_ids],
                )

            if downstream_names:
                placeholders = ",".join("?" for _ in downstream_names)
                conn.execute(
                    f"""UPDATE workflow_steps
                        SET status='pending',started_at=NULL,
                            completed_at=NULL,error_message=NULL
                        WHERE workflow_id=? AND skill_name IN ({placeholders})""",
                    (workflow_id, *downstream_names),
                )
                conn.execute(
                    f"""UPDATE checkpoints SET status='invalidated',
                        response=?,resolved_at=?,applied_at=?
                        WHERE workflow_id=? AND status='pending'
                          AND step_name IN ({placeholders})""",
                    (
                        json.dumps(
                            {"action": "invalidated", "data": {"editor_path": normalized}}
                        ),
                        timestamp,
                        timestamp,
                        workflow_id,
                        *downstream_names,
                    ),
                )
                first = downstream[0]
                conn.execute(
                    """UPDATE workflows
                       SET status=CASE
                                      WHEN status IN ('completed','failed') THEN 'pending'
                                      ELSE status
                                  END,
                           current_step=CASE
                                            WHEN status IN ('completed','failed') THEN ?
                                            ELSE current_step
                                        END,
                           updated_at=? WHERE id=?""",
                    (first["skill_name"], timestamp, workflow_id),
                )

            if normalized.startswith("paper/") and Path(normalized).suffix.lower() in {
                ".tex",
                ".md",
                ".bib",
            }:
                conn.execute(
                    """UPDATE citation_records
                       SET status='pending',evidence='{}',user_confirmed=0,checked_at=NULL
                       WHERE workflow_id=? AND status!='deleted'""",
                    (workflow_id,),
                )

            version_row = conn.execute(
                """SELECT COALESCE(MAX(version),0)+1 FROM artifact_versions
                   WHERE workflow_id=? AND file_path=?""",
                (workflow_id, normalized),
            ).fetchone()
            artifact_version = int(version_row[0])
            metadata = {
                "source": "editor",
                "proposal_id": proposal_id,
                "base_hash": base_hash,
                "invalidated_steps": downstream_names,
            }
            conn.execute(
                """INSERT INTO artifact_versions(
                   id,workflow_id,file_path,version,content_hash,size_bytes,state,storage_path,metadata,
                   created_at,committed_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    artifact_id,
                    workflow_id,
                    normalized,
                    artifact_version,
                    new_hash,
                    len(content.encode("utf-8")),
                    "committed",
                    normalized,
                    json.dumps(metadata, ensure_ascii=False),
                    timestamp,
                    timestamp,
                ),
            )
            if proposal_id:
                updated = conn.execute(
                    """UPDATE editor_proposals SET status='applied',applied_at=?
                       WHERE id=? AND workflow_id=? AND status='pending'""",
                    (timestamp, proposal_id, workflow_id),
                )
                if updated.rowcount != 1:
                    raise EditorConflict("Proposal is not pending")
            conn.execute(
                """INSERT INTO event_log(workflow_id,event_type,level,payload,created_at)
                   VALUES(?,'editor_change_applied','info',?,?)""",
                (
                    workflow_id,
                    json.dumps(
                        {
                            "path": normalized,
                            "base_hash": base_hash,
                            "content_hash": new_hash,
                            "proposal_id": proposal_id,
                            "invalidated_steps": downstream_names,
                            "invalidated_artifacts": len(invalidated_artifact_ids),
                        },
                        ensure_ascii=False,
                    ),
                    timestamp,
                ),
            )
    except Exception:
        # The filesystem cannot participate in SQLite's transaction.
        # Compensate before surfacing an error.
        if existed:
            _atomic_write_text(target, current)
            restored = True
        else:
            target.unlink(missing_ok=True)
        raise

    return {
        "ok": True,
        "path": normalized,
        "version_id": version_id,
        "artifact_version_id": artifact_id,
        "original_hash": base_hash,
        "content_hash": new_hash,
        "invalidated_steps": downstream_names,
        "invalidated_artifacts": len(invalidated_artifact_ids),
        "restored": restored,
    }
