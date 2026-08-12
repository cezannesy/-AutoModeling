from __future__ import annotations

import ast
import difflib
import json
import re
import tomllib
import uuid
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any

from ..database import db, now
from ..schemas import EditorAIRequest
from .citations import verify_citations
from .code_execution import CleanPythonResult, run_clean_python
from .deterministic import compile_latex
from .editor_provenance import EditorConflict, commit_editor_change, content_hash
from .llm import OpenAICompatClient, claude_complete, resolve_llm_config
from .paths import safe_path
from .policy import policy_for_step


def _parse_json_object(content: str) -> dict[str, Any]:
    candidates = [content.strip()]
    match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", content, re.S | re.I)
    if match:
        candidates.insert(0, match.group(1))
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return {"explanation": content}


def _diagnostics(root: Path, path: str, mode: str) -> str:
    candidates: list[Path] = []
    if mode == "compile_fix":
        candidates.extend([root / "paper" / "COMPILE_REPORT.md", root / "paper" / "main.log"])
    if mode == "citation_fix":
        candidates.extend([root / "CITATION_VERIFICATION_REPORT.md", root / "paper" / "references.bib"])
    parts: list[str] = []
    for candidate in candidates:
        if candidate.is_file():
            text = candidate.read_text(encoding="utf-8", errors="replace")
            parts.append(f"## {candidate.relative_to(root).as_posix()}\n{text[-16000:]}")
    return "\n\n".join(parts)


async def create_editor_proposal(
    workflow_id: str, root: Path, request: EditorAIRequest
) -> dict[str, Any]:
    target = safe_path(root, request.path)
    if not target.is_file():
        raise FileNotFoundError(request.path)
    original = target.read_text(encoding="utf-8", errors="replace")
    selection = ""
    if request.selection_start is not None or request.selection_end is not None:
        start = request.selection_start or 0
        end = request.selection_end if request.selection_end is not None else len(original)
        if start > end or end > len(original):
            raise ValueError("Invalid selection range")
        selection = original[start:end]
    # The editor must use the SAME provider the workflow was created with: a Claude
    # workflow → Claude editor, an OpenAI workflow → OpenAI editor. Resolve against
    # the workflow's latest execution revision, which carries its provider_group and
    # connection snapshot. Without this, resolve_llm_config falls back to the global
    # path and may select an unrelated connection, so a Claude workflow's editor
    # would speak the wrong protocol.
    revision = db.one(
        "SELECT id FROM execution_config_revisions WHERE workflow_id=? ORDER BY revision DESC LIMIT 1",
        (workflow_id,),
    )
    config = resolve_llm_config(
        "editor-ai", "editor",
        execution_revision_id=str(revision["id"]) if revision else None,
    )
    usable_chars = max(16_000, (config.context_window - config.max_output_tokens - 8192) * 3)
    editing = request.mode not in {"ask", "explain"}
    if editing and request.mode != "selection" and len(original) > usable_chars:
        raise ValueError(
            "The file is too large for a safe full-file edit. Select the target section instead."
        )
    source = (
        original
        if len(original) <= usable_chars
        else original[: usable_chars // 2]
        + "\n[CONTENT OMITTED: use a selection edit to modify this file safely]\n"
        + original[-usable_chars // 2 :]
    )
    response_contract = (
        'Return one JSON object: {"content":"the complete revised file",'
        '"explanation":"short explanation"}. Preserve all unrelated content.'
        if editing and request.mode != "selection"
        else 'Return one JSON object: {"content":"revised selection only","explanation":"short explanation"}.'
        if editing
        else 'Answer the question directly and cite relevant line numbers from the supplied file.'
    )
    messages = [
        {
            "role": "system",
            "content": (
                "You are the AModeling editor assistant. Never invent data, results, citations, or file contents. "
                "For edits, keep the file syntactically valid and do not remove competition template structure. "
                + response_contract
            ),
        },
        {
            "role": "user",
            "content": (
                f"Mode: {request.mode}\nFile: {request.path}\nInstruction: {request.instruction}\n"
                f"Selection: {selection}\n\nDiagnostics:\n{_diagnostics(root, request.path, request.mode)}\n\n"
                f"File content:\n{source}"
            ),
        },
    ]
    output_cap = min(config.max_output_tokens, 32768)
    # The editor is a single-shot LLM call, not the agent-host SDK. OpenAICompatClient
    # only speaks the OpenAI protocol and POSTs to a bare Anthropic host → 405, so a
    # Claude-bound editor config must go through the Anthropic Messages endpoint.
    if str(getattr(config, "provider_group", "") or "").lower() == "claude":
        result = await claude_complete(config, messages, max_output_tokens=output_cap)
    else:
        result = await OpenAICompatClient(config).complete(messages, max_output_tokens=output_cap)
    answer = str(result["choices"][0].get("message", {}).get("content") or "")
    parsed = _parse_json_object(answer)
    proposed: str | None = None
    explanation = str(parsed.get("explanation") or answer)
    if editing:
        replacement = parsed.get("content")
        if not isinstance(replacement, str):
            raise RuntimeError("Editor model did not return revised content")
        if request.mode == "selection":
            start = request.selection_start or 0
            end = request.selection_end if request.selection_end is not None else len(original)
            proposed = original[:start] + replacement + original[end:]
        else:
            proposed = replacement
        if target.suffix.lower() == ".py":
            ast.parse(proposed)
    proposal_id = uuid.uuid4().hex
    status = "pending" if proposed is not None else "answered"
    db.execute(
        """INSERT INTO editor_proposals(id,workflow_id,file_path,mode,instruction,original_hash,
           original_content,proposed_content,explanation,status,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            proposal_id,
            workflow_id,
            request.path,
            request.mode,
            request.instruction,
            content_hash(original),
            original,
            proposed,
            explanation,
            status,
            now(),
        ),
    )
    db.execute(
        """INSERT INTO editor_messages(workflow_id,role,message_type,content,metadata,created_at)
           VALUES(?,'editor','user',?,'{}',?)""",
        (workflow_id, request.instruction, now()),
    )
    db.execute(
        """INSERT INTO editor_messages(workflow_id,role,message_type,content,metadata,created_at)
           VALUES(?,'editor','assistant',?,?,?)""",
        (workflow_id, explanation, json.dumps({"proposal_id": proposal_id}), now()),
    )
    return proposal_payload(db.one("SELECT * FROM editor_proposals WHERE id=?", (proposal_id,)) or {})


def proposal_payload(row: dict[str, Any]) -> dict[str, Any]:
    original = str(row.get("original_content") or "")
    proposed = row.get("proposed_content")
    diff = ""
    if isinstance(proposed, str):
        diff = "".join(
            difflib.unified_diff(
                original.splitlines(keepends=True),
                proposed.splitlines(keepends=True),
                fromfile=str(row.get("file_path") or "original"),
                tofile=str(row.get("file_path") or "proposed"),
            )
        )
    return {
        "id": row.get("id"),
        "workflow_id": row.get("workflow_id"),
        "file_path": row.get("file_path"),
        "mode": row.get("mode"),
        "instruction": row.get("instruction"),
        "explanation": row.get("explanation"),
        "status": row.get("status"),
        "original_hash": row.get("original_hash"),
        "proposed_hash": content_hash(proposed) if isinstance(proposed, str) else None,
        "proposed_content": proposed,
        "diff": diff,
        "created_at": row.get("created_at"),
        "applied_at": row.get("applied_at"),
    }


def apply_editor_proposal(workflow_id: str, root: Path, proposal_id: str) -> dict[str, Any]:
    row = db.one(
        "SELECT * FROM editor_proposals WHERE id=? AND workflow_id=?", (proposal_id, workflow_id)
    )
    if not row:
        raise KeyError(proposal_id)
    if row["status"] != "pending" or row.get("proposed_content") is None:
        raise ValueError("Proposal is not pending")
    proposed = str(row["proposed_content"])
    target = safe_path(root, row["file_path"])
    if target.suffix.lower() == ".py":
        ast.parse(proposed)
    return commit_editor_change(
        workflow_id,
        root,
        str(row["file_path"]),
        proposed,
        expected_hash=str(row["original_hash"]),
        reason=f"Before editor proposal {proposal_id}",
        proposal_id=proposal_id,
    )


def _latex_syntax_errors(content: str) -> list[str]:
    """Return basic structural errors without pretending to replace TeX compilation."""

    errors: list[str] = []
    environments: list[str] = []
    brace_depth = 0
    for line_number, raw_line in enumerate(content.splitlines(), 1):
        # TeX comments do not participate in the structure of the source line.
        line = re.split(r"(?<!\\)%", raw_line, maxsplit=1)[0]
        escaped = False
        for character in line:
            if character == "\\":
                escaped = not escaped
                continue
            if character == "{" and not escaped:
                brace_depth += 1
            elif character == "}" and not escaped:
                brace_depth -= 1
                if brace_depth < 0:
                    errors.append(f"line {line_number}: unexpected closing brace")
                    brace_depth = 0
            escaped = False
        for action, environment in re.findall(r"\\(begin|end)\s*\{([^{}]+)\}", line):
            if action == "begin":
                environments.append(environment)
            elif not environments or environments[-1] != environment:
                expected = environments[-1] if environments else "none"
                errors.append(
                    f"line {line_number}: closes {environment!r} while {expected!r} is open"
                )
            else:
                environments.pop()
    if brace_depth:
        errors.append(f"unclosed brace count: {brace_depth}")
    if environments:
        errors.append("unclosed environments: " + ", ".join(environments[-8:]))
    return errors


def _basic_syntax_validation(target: Path) -> dict[str, Any]:
    suffix = target.suffix.lower()
    content = target.read_text(encoding="utf-8", errors="strict")
    validator = "utf8"
    if suffix == ".py":
        ast.parse(content, filename=target.name)
        validator = "python_ast"
    elif suffix == ".json":
        json.loads(content)
        validator = "json"
    elif suffix == ".toml":
        tomllib.loads(content)
        validator = "toml"
    elif suffix in {".xml", ".svg"}:
        ElementTree.fromstring(content)
        validator = "xml"
    elif suffix in {".tex", ".bib"}:
        errors = _latex_syntax_errors(content)
        if errors:
            raise SyntaxError("; ".join(errors))
        validator = "latex_structure" if suffix == ".tex" else "bibtex_structure"
    elif suffix in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError:
            validator = "utf8"
        else:
            yaml.safe_load(content)
            validator = "yaml"
    return {
        "name": "basic_syntax",
        "status": "passed",
        "message": f"{validator} validation passed",
        "details": {"validator": validator, "path": target.name},
    }


def _clean_run_details(result: CleanPythonResult) -> dict[str, Any]:
    return {
        "returncode": result.returncode,
        "changed_paths": list(result.changed_paths),
        "output_hashes": dict(result.output_hashes),
        "stdout_tail": result.stdout[-4000:],
        "stderr_tail": result.stderr[-4000:],
    }


def _workflow_compile_options(workflow_id: str) -> tuple[bool, int | None]:
    workflow = db.workflow(workflow_id)
    if not workflow:
        raise KeyError(workflow_id)
    params = workflow.get("params") or {}
    english = str(params.get("language") or "").lower() == "en" or str(
        workflow.get("template") or ""
    ) in {"comp_mcm", "comp_apmcm", "comp_certcup_en", "comp_shuwei_en"}
    raw_pages = params.get("max_pages")
    max_pages = int(raw_pages) if raw_pages else None
    return english, max_pages


def _persist_editor_validation(
    workflow_id: str,
    proposal_id: str,
    path: str,
    validation: dict[str, Any],
) -> None:
    payload = {
        "proposal_id": proposal_id,
        "path": path,
        "validation": validation,
    }
    db.execute(
        """INSERT INTO event_log(workflow_id,event_type,level,payload,created_at)
           VALUES(?,'editor_validation',?,?,?)""",
        (
            workflow_id,
            "error" if validation.get("blocking") else "info",
            json.dumps(payload, ensure_ascii=False),
            now(),
        ),
    )
    db.execute(
        """INSERT INTO editor_messages(
           workflow_id,role,message_type,content,metadata,created_at)
           VALUES(?,'editor','validation',?,?,?)""",
        (
            workflow_id,
            str(validation.get("summary") or "Editor validation finished"),
            json.dumps(payload, ensure_ascii=False),
            now(),
        ),
    )


async def validate_editor_change(
    workflow_id: str,
    root: Path,
    *,
    path: str,
    mode: str,
) -> dict[str, Any]:
    target = safe_path(root, path)
    checks: list[dict[str, Any]] = []
    validation: dict[str, Any] = {
        "mode": mode,
        "status": "passed",
        "blocking": False,
        "checks": checks,
        "summary": "The applied editor change passed deterministic validation.",
    }

    try:
        checks.append(_basic_syntax_validation(target))
    except (OSError, UnicodeError, SyntaxError, ValueError, json.JSONDecodeError) as exc:
        checks.append(
            {
                "name": "basic_syntax",
                "status": "failed",
                "message": str(exc),
            }
        )
        validation.update(
            status="failed",
            blocking=True,
            summary="The file was applied, but its basic syntax validation failed.",
        )
        return validation

    try:
        if mode == "code_fix":
            entrypoint = root / "code" / "main.py"
            if not entrypoint.is_file():
                raise RuntimeError("code_fix requires code/main.py as the controlled entry point")
            clean = await run_clean_python(
                root,
                "code/main.py",
                policy_for_step("comp-code"),
                timeout=300,
                copy_outputs=False,
            )
            checks.append(
                {
                    "name": "controlled_python_run",
                    "status": "passed",
                    "message": "The implementation passed the isolated clean-workspace run.",
                    "details": _clean_run_details(clean),
                }
            )
        elif mode == "compile_fix":
            english, max_pages = _workflow_compile_options(workflow_id)
            await compile_latex(root, english=english, max_pages=max_pages)
            pdf = root / "paper" / "main.pdf"
            if not pdf.is_file() or pdf.stat().st_size < 1000:
                raise RuntimeError("LaTeX validation did not produce a valid paper/main.pdf")
            checks.append(
                {
                    "name": "latex_compile_and_pdf_review",
                    "status": "passed",
                    "message": "Preflight, compilation, and PDF layout review passed.",
                    "details": {
                        "pdf": "paper/main.pdf",
                        "pdf_bytes": pdf.stat().st_size,
                        "compile_report": "paper/COMPILE_REPORT.md",
                        "preflight_report": "paper/LATEX_PREFLIGHT_REPORT.md",
                    },
                }
            )
        elif mode == "citation_fix":
            result = await verify_citations(workflow_id, root)
            active_keys = {
                str(record.get("citation_key"))
                for record in result.get("records", [])
                if record.get("citation_key")
            }
            for record in db.all(
                "SELECT id,citation_key FROM citation_records WHERE workflow_id=? AND status!='deleted'",
                (workflow_id,),
            ):
                if str(record["citation_key"]) not in active_keys:
                    db.execute(
                        "UPDATE citation_records SET status='deleted',checked_at=? WHERE id=?",
                        (now(), record["id"]),
                    )
            unresolved = result.get("unresolved") or []
            citation_check = {
                "name": "citation_ledger_verification",
                "status": "blocked" if unresolved else "passed",
                "message": (
                    f"{len(unresolved)} citation(s) remain unverified."
                    if unresolved
                    else "The citation ledger was rebuilt and all active citations are verified."
                ),
                "details": {
                    "records": len(result.get("records") or []),
                    "unresolved": [
                        {
                            "citation_key": record.get("citation_key"),
                            "title": record.get("title"),
                            "status": record.get("status"),
                        }
                        for record in unresolved
                    ],
                    "providers_unavailable": bool(result.get("unavailable")),
                    "report": "CITATION_VERIFICATION_REPORT.md",
                },
            }
            checks.append(citation_check)
            if unresolved:
                validation.update(
                    status="blocked",
                    blocking=True,
                    summary="The citation change was applied, but unverified references block delivery.",
                )
    except Exception as exc:
        check_name = {
            "code_fix": "controlled_python_run",
            "compile_fix": "latex_compile_and_pdf_review",
            "citation_fix": "citation_ledger_verification",
        }.get(mode, "mode_validation")
        checks.append(
            {
                "name": check_name,
                "status": "failed",
                "message": str(exc),
            }
        )
        validation.update(
            status="failed",
            blocking=True,
            summary="The editor change was applied, but its post-apply validation failed.",
        )
    return validation


async def apply_editor_proposal_validated(
    workflow_id: str,
    root: Path,
    proposal_id: str,
) -> dict[str, Any]:
    row = db.one(
        "SELECT * FROM editor_proposals WHERE id=? AND workflow_id=?", (proposal_id, workflow_id)
    )
    if not row:
        raise KeyError(proposal_id)
    result = apply_editor_proposal(workflow_id, root, proposal_id)
    validation = await validate_editor_change(
        workflow_id,
        root,
        path=str(row["file_path"]),
        mode=str(row["mode"]),
    )
    try:
        _persist_editor_validation(
            workflow_id,
            proposal_id,
            str(row["file_path"]),
            validation,
        )
    except Exception as exc:
        # The proposal has already been committed. Never return an ambiguous 409
        # that could tempt the caller to apply the same mutation a second time.
        validation["checks"].append(
            {
                "name": "validation_audit_persistence",
                "status": "failed",
                "message": str(exc),
            }
        )
        validation.update(
            status="failed",
            blocking=True,
            summary=(
                "The editor change was applied and validated, but its validation audit "
                "record could not be persisted."
            ),
        )
    result.update(
        {
            "ok": not bool(validation["blocking"]),
            "applied": True,
            "validation": validation,
        }
    )
    return result


def undo_editor_change(workflow_id: str, root: Path, path: str) -> dict[str, Any]:
    row = db.one(
        """SELECT * FROM file_versions WHERE workflow_id=? AND file_path=?
           ORDER BY created_at DESC LIMIT 1""",
        (workflow_id, path),
    )
    if not row:
        raise KeyError(path)
    target = safe_path(root, path)
    current = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
    result = commit_editor_change(
        workflow_id,
        root,
        path,
        str(row["content"]),
        expected_hash=content_hash(current),
        reason=f"Before undoing editor version {row['id']}",
    )
    db.execute("DELETE FROM file_versions WHERE id=?", (row["id"],))
    result["restored_version_id"] = row["id"]
    return result


__all__ = [
    "EditorConflict",
    "apply_editor_proposal",
    "apply_editor_proposal_validated",
    "content_hash",
    "create_editor_proposal",
    "proposal_payload",
    "undo_editor_change",
    "validate_editor_change",
]
