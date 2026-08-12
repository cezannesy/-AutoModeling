from __future__ import annotations

import asyncio
import json
import mimetypes
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse

from ..database import db
from ..schemas import ArtifactUpdateBody
from ..services.extract import extract_embedded_images, extract_uploaded
from ..services.paths import list_workspace_files, safe_path
from ..services.workspace_catalog import workspace_catalog


router = APIRouter(prefix="/api/workflows/{workflow_id}/artifacts", tags=["artifacts"])


def _workspace(workflow_id: str) -> Path:
    row = db.one("SELECT workspace_dir FROM workflows WHERE id=?", (workflow_id,))
    if not row:
        raise HTTPException(404, "工作流不存在")
    return Path(row["workspace_dir"])


def _draft_view(workflow_id: str, step_run_id: str | None = None) -> tuple[dict, Path] | None:
    root = _workspace(workflow_id).resolve()
    if step_run_id is None:
        rows = db.all(
            "SELECT id,step_name,status,overlay_dir FROM step_runs "
            "WHERE workflow_id=? AND status IN ('running','interrupted') "
            "AND overlay_dir IS NOT NULL ORDER BY created_at DESC",
            (workflow_id,),
        )
    else:
        rows = db.all(
            "SELECT id,step_name,status,overlay_dir FROM step_runs "
            "WHERE workflow_id=? AND id=? AND status IN ('running','interrupted')",
            (workflow_id, step_run_id),
        )
    overlay_root = (root / ".mas" / "overlays").resolve()
    for row in rows:
        view = (Path(str(row["overlay_dir"])) / "view").resolve()
        try:
            view.relative_to(overlay_root)
        except ValueError:
            continue
        if view.is_dir():
            return row, view
    return None


def _file_response(path: Path):
    if path.suffix.lower() in {".md", ".txt", ".tex", ".bib", ".py", ".json", ".csv", ".html", ".svg", ".log"}:
        return PlainTextResponse(path.read_text(encoding="utf-8", errors="replace"))
    return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0])


@router.get("")
def artifacts(workflow_id: str) -> dict:
    root = _workspace(workflow_id)
    return {"artifacts": workspace_catalog.list(workflow_id, root)}


@router.get("/drafts")
def draft_artifacts(workflow_id: str) -> dict:
    draft = _draft_view(workflow_id)
    if draft is None:
        return {"step_run_id": None, "step_name": None, "status": None, "artifacts": []}
    step_run, view = draft
    root = _workspace(workflow_id)
    formal = {item["path"]: item for item in list_workspace_files(root)}
    changed = []
    for item in list_workspace_files(view):
        current = formal.get(item["path"])
        if current is not None and (
            current["size"] == item["size"]
            and current["modified_at"] == item["modified_at"]
        ):
            continue
        changed.append(item)
    return {
        "step_run_id": step_run["id"],
        "step_name": step_run["step_name"],
        "status": step_run["status"],
        "artifacts": changed,
    }


@router.get("/drafts/{step_run_id}/{artifact_path:path}")
def read_draft_artifact(workflow_id: str, step_run_id: str, artifact_path: str):
    draft = _draft_view(workflow_id, step_run_id)
    if draft is None:
        raise HTTPException(404, "步骤草稿不存在")
    _, view = draft
    path = safe_path(view, artifact_path)
    if not path.is_file():
        raise HTTPException(404, "草稿产物不存在")
    return _file_response(path)


@router.post("/upload")
async def upload_artifacts(
    workflow_id: str,
    files: list[UploadFile] = File(...),
    target_dir: str = Form("user_data"),
) -> dict:
    root = _workspace(workflow_id)
    destination = safe_path(root, target_dir, allow_root=True)
    destination.mkdir(parents=True, exist_ok=True)
    uploaded = []
    for upload in files:
        name = Path(upload.filename or "upload.bin").name
        target = safe_path(destination, name)
        total = 0
        with target.open("wb") as output:
            while chunk := await upload.read(1024 * 1024):
                total += len(chunk)
                if total > 500_000_000:
                    target.unlink(missing_ok=True)
                    raise HTTPException(413, f"{name} 超过 500 MB")
                output.write(chunk)
        extracted = await extract_uploaded(target)
        # Extract embedded images from DOCX into <stem>_media/ so render_document_page
        # and later workflow steps can access figures that text-only extraction drops.
        image_paths = await extract_embedded_images(target)
        uploaded.append({"path": target.relative_to(root).as_posix(), "size": total, "extracted": extracted.relative_to(root).as_posix() if extracted else None, "images": [img.relative_to(root).as_posix() for img in image_paths]})
    changed_paths = [str(item["path"]) for item in uploaded]
    changed_paths.extend(str(item["extracted"]) for item in uploaded if item.get("extracted"))
    for item in uploaded:
        changed_paths.extend(str(p) for p in item.get("images", []))
    workspace_catalog.refresh(workflow_id, root, paths=changed_paths, reason="upload")
    return {"ok": True, "files": uploaded}


@router.post("/custom-requirements")
async def custom_requirements(workflow_id: str, file: UploadFile = File(...)) -> dict:
    root = _workspace(workflow_id)
    raw = await file.read()
    if len(raw) > 20_000_000:
        raise HTTPException(413, "自定义要求文件过大")
    target = root / "CUSTOM_REQUIREMENTS.md"
    suffix = Path(file.filename or "").suffix.lower()
    temporary = root / "user_data" / (Path(file.filename or "requirements.txt").name)
    temporary.write_bytes(raw)
    if suffix in {".pdf", ".docx"}:
        extracted = await extract_uploaded(temporary)
        target.write_text(extracted.read_text(encoding="utf-8", errors="replace") if extracted else "", encoding="utf-8")
    else:
        target.write_text(raw.decode("utf-8", errors="replace"), encoding="utf-8")
    workspace_catalog.refresh(
        workflow_id,
        root,
        paths=("CUSTOM_REQUIREMENTS.md", temporary.relative_to(root).as_posix()),
        reason="custom_requirements",
    )
    return {"ok": True, "path": "CUSTOM_REQUIREMENTS.md"}


@router.get("/extract-status")
def extract_status(workflow_id: str) -> dict:
    root = _workspace(workflow_id)
    extracted = [path.relative_to(root).as_posix() for path in root.rglob("*_extracted.txt")]
    return {"status": "completed", "files": extracted}


@router.get("/{artifact_path:path}")
def read_artifact(workflow_id: str, artifact_path: str):
    path = safe_path(_workspace(workflow_id), artifact_path)
    if not path.is_file():
        raise HTTPException(404, "产物不存在")
    return _file_response(path)


@router.put("/{artifact_path:path}")
def update_artifact(workflow_id: str, artifact_path: str, body: ArtifactUpdateBody) -> dict:
    root = _workspace(workflow_id)
    path = safe_path(root, artifact_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body.content, encoding="utf-8")
    workspace_catalog.refresh(workflow_id, root, paths=(artifact_path,), reason="legacy_artifact_update")
    return {"ok": True, "size": path.stat().st_size}
