from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import shutil
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from bs4 import BeautifulSoup

from ..config import settings
from ..database import db
from ..schemas import EditorAIRequest, EditorFileBody, EditorRunBody, LatexPackageInstallBody
from ..services.deterministic import compile_latex, export_docx
from ..services.editor_ai import (
    EditorConflict,
    apply_editor_proposal_validated,
    create_editor_proposal,
    proposal_payload,
    undo_editor_change,
)
from ..services.editor_provenance import commit_editor_change, content_hash
from ..services.latex_packages import (
    MissingLatexPackagesError,
    install_package_requests,
    list_package_requests,
)
from ..services.paths import list_workspace_files, safe_path
from ..services.tools import WorkspaceTools


router = APIRouter(prefix="/api/editor/{workflow_id}", tags=["editor"])


def _root(workflow_id: str) -> Path:
    row = db.one("SELECT workspace_dir FROM workflows WHERE id=?", (workflow_id,))
    if not row:
        raise HTTPException(404, "工作流不存在")
    return Path(row["workspace_dir"])


def _docx_context(workflow_id: str) -> tuple[str, str]:
    row = db.one("SELECT template,params FROM workflows WHERE id=?", (workflow_id,))
    if not row:
        raise HTTPException(404, "工作流不存在")
    try:
        params = json.loads(row.get("params") or "{}")
    except (TypeError, json.JSONDecodeError):
        params = {}
    return str(params.get("language") or "zh"), str(row.get("template") or "generic")


@router.get("/files")
def files(workflow_id: str) -> dict:
    return {"files": list_workspace_files(_root(workflow_id))}


@router.get("/file")
def get_file(workflow_id: str, path: str = Query(...)) -> dict:
    target = safe_path(_root(workflow_id), path)
    if not target.is_file():
        raise HTTPException(404, "文件不存在")
    content = target.read_text(encoding="utf-8", errors="replace")
    return {"path": path, "content": content, "content_hash": content_hash(content)}


@router.put("/file")
def put_file(workflow_id: str, body: EditorFileBody) -> dict:
    try:
        result = commit_editor_change(
            workflow_id,
            _root(workflow_id),
            body.path,
            body.content,
            expected_hash=body.original_hash,
            reason="Before manual editor save",
        )
    except EditorConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    result["size"] = len(body.content.encode("utf-8"))
    return result


@router.post("/create-file")
def create_file(workflow_id: str, body: EditorFileBody) -> dict:
    target = safe_path(_root(workflow_id), body.path)
    if target.exists():
        raise HTTPException(409, "文件已存在")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body.content, encoding="utf-8")
    return {"ok": True, "path": body.path}


@router.delete("/file")
def delete_file(workflow_id: str, path: str = Query(...)) -> dict:
    target = safe_path(_root(workflow_id), path)
    if not target.is_file():
        raise HTTPException(404, "文件不存在")
    target.unlink()
    return {"ok": True}


@router.post("/upload")
async def upload_file(workflow_id: str, file: UploadFile = File(...), target_dir: str = Query("")) -> dict:
    root = _root(workflow_id)
    directory = safe_path(root, target_dir, allow_root=True)
    directory.mkdir(parents=True, exist_ok=True)
    target = safe_path(directory, Path(file.filename or "upload.bin").name)
    target.write_bytes(await file.read())
    return {"ok": True, "path": target.relative_to(root).as_posix()}


@router.post("/run-script")
async def run_script(workflow_id: str, body: EditorRunBody) -> dict:
    raw = await WorkspaceTools(_root(workflow_id)).run_python(body.model_dump())
    return json.loads(raw)


@router.post("/compile")
async def compile_paper(workflow_id: str) -> dict:
    workflow = db.one("SELECT template FROM workflows WHERE id=?", (workflow_id,))
    try:
        await compile_latex(_root(workflow_id), english=bool(workflow and workflow["template"] in {"comp_mcm", "comp_apmcm", "comp_certcup_en", "comp_shuwei_en"}))
    except MissingLatexPackagesError as exc:
        raise HTTPException(
            409,
            {
                "code": "latex_packages_missing",
                "message": str(exc),
                "requests": exc.requests,
            },
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "pdf": "paper/main.pdf"}


@router.get("/latex/missing-packages")
def missing_latex_packages(workflow_id: str) -> dict:
    _root(workflow_id)
    requests = list_package_requests(workflow_id)
    return {
        "requests": requests,
        "pending": [
            item
            for item in requests
            if item["status"] in {"detected", "failed", "unresolved"}
        ],
    }


@router.post("/latex/install-packages")
async def install_latex_packages(workflow_id: str, body: LatexPackageInstallBody) -> dict:
    root = _root(workflow_id)
    workflow = db.one("SELECT template FROM workflows WHERE id=?", (workflow_id,))
    try:
        installed = await install_package_requests(workflow_id, body.request_ids)
    except KeyError as exc:
        raise HTTPException(404, "LaTeX package request does not exist") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc
    try:
        await compile_latex(
            root,
            english=bool(
                workflow
                and workflow["template"]
                in {"comp_mcm", "comp_apmcm", "comp_certcup_en", "comp_shuwei_en"}
            ),
        )
    except MissingLatexPackagesError as exc:
        raise HTTPException(
            409,
            {
                "code": "latex_packages_still_missing",
                "message": str(exc),
                "installed": installed,
                "requests": exc.requests,
            },
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            409,
            {
                "code": "latex_recompile_failed",
                "message": str(exc),
                "installed": installed,
            },
        ) from exc
    return {"ok": True, "installed": installed, "pdf": "paper/main.pdf"}


@router.get("/pdf")
def pdf(workflow_id: str):
    target = _root(workflow_id) / "paper" / "main.pdf"
    if not target.exists():
        raise HTTPException(404, "PDF 尚未生成")
    return FileResponse(target, media_type="application/pdf")


@router.get("/docx")
async def docx(workflow_id: str):
    target = _root(workflow_id) / "paper" / "main.docx"
    if not target.exists():
        language, template_id = _docx_context(workflow_id)
        await export_docx(
            _root(workflow_id), language=language, template_id=template_id
        )
    return FileResponse(target, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")


@router.get("/download")
def download(workflow_id: str, path: str = Query(...)):
    target = safe_path(_root(workflow_id), path)
    if not target.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(target, filename=target.name, media_type=mimetypes.guess_type(target.name)[0])


@router.get("/stats")
def stats(workflow_id: str) -> dict:
    root = _root(workflow_id)
    files = list_workspace_files(root)
    return {"files": len(files), "bytes": sum(int(item["size"]) for item in files), "figures": len([item for item in files if str(item["path"]).startswith("figures/")])}


@router.get("/mode")
def mode(workflow_id: str) -> dict:
    root = _root(workflow_id)
    return {"mode": "markdown" if (root / "paper" / "main.md").exists() else "latex"}


@router.get("/file-preview-html")
def preview_html(workflow_id: str, path: str = Query(...)):
    target = safe_path(_root(workflow_id), path)
    if target.suffix.lower() not in {".html", ".svg"}:
        raise HTTPException(400, "该文件不支持 HTML 预览")
    source = target.read_text(encoding="utf-8", errors="replace")
    soup = BeautifulSoup(source, "html.parser")
    for tag in soup.find_all(["script", "iframe", "object", "embed", "link", "base"]):
        tag.decompose()
    for tag in soup.find_all(True):
        for attribute, value in list(tag.attrs.items()):
            lowered = attribute.lower()
            rendered = " ".join(value) if isinstance(value, list) else str(value)
            if lowered.startswith("on") or "javascript:" in rendered.lower():
                del tag.attrs[attribute]
            elif lowered in {"href", "src", "xlink:href"} and rendered.startswith(("http:", "https:")):
                del tag.attrs[attribute]
    return HTMLResponse(
        str(soup),
        headers={
            "Content-Security-Policy": "sandbox; default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/chat-history")
def chat_history(workflow_id: str) -> dict:
    _root(workflow_id)
    return {
        "messages": db.all(
            """SELECT id,role,message_type,content,metadata,created_at FROM editor_messages
               WHERE workflow_id=? ORDER BY id""",
            (workflow_id,),
        )
    }


@router.delete("/chat-history")
def clear_chat(workflow_id: str) -> dict:
    _root(workflow_id)
    db.execute("DELETE FROM editor_messages WHERE workflow_id=?", (workflow_id,))
    return {"ok": True}


@router.post("/ai")
async def editor_ai(workflow_id: str, body: EditorAIRequest) -> dict:
    try:
        return await create_editor_proposal(workflow_id, _root(workflow_id), body)
    except FileNotFoundError as exc:
        raise HTTPException(404, f"File does not exist: {exc}") from exc
    except (ValueError, SyntaxError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.get("/proposals")
def editor_proposals(workflow_id: str) -> dict:
    _root(workflow_id)
    rows = db.all(
        "SELECT * FROM editor_proposals WHERE workflow_id=? ORDER BY created_at DESC", (workflow_id,)
    )
    return {"proposals": [proposal_payload(row) for row in rows]}


@router.post("/proposals/{proposal_id}/apply")
async def apply_proposal(workflow_id: str, proposal_id: str) -> dict:
    try:
        return await apply_editor_proposal_validated(
            workflow_id, _root(workflow_id), proposal_id
        )
    except KeyError as exc:
        raise HTTPException(404, "Proposal does not exist") from exc
    except (ValueError, EditorConflict, RuntimeError, SyntaxError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/proposals/{proposal_id}/reject")
def reject_proposal(workflow_id: str, proposal_id: str) -> dict:
    _root(workflow_id)
    row = db.one(
        "SELECT id FROM editor_proposals WHERE id=? AND workflow_id=?", (proposal_id, workflow_id)
    )
    if not row:
        raise HTTPException(404, "Proposal does not exist")
    db.execute("UPDATE editor_proposals SET status='rejected' WHERE id=?", (proposal_id,))
    return {"ok": True}


@router.post("/undo")
def undo_change(workflow_id: str, path: str = Query(...)) -> dict:
    try:
        return undo_editor_change(workflow_id, _root(workflow_id), path)
    except KeyError as exc:
        raise HTTPException(404, "No editor version is available") from exc


@router.post("/serve")
def serve(workflow_id: str) -> dict:
    return {"ok": False, "status": "not_started", "message": "竞赛主链不需要项目预览服务"}


@router.get("/serve/status")
def serve_status(workflow_id: str) -> dict:
    _root(workflow_id)
    return {"running": False}


@router.delete("/serve")
def stop_serve(workflow_id: str) -> dict:
    _root(workflow_id)
    return {"ok": True}


@router.get("/docx-status")
def docx_status(workflow_id: str) -> dict:
    target = _root(workflow_id) / "paper" / "main.docx"
    return {"ready": target.exists(), "path": "paper/main.docx" if target.exists() else None}
