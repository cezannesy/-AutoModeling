from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from amodeling.config import settings
from amodeling.database import db, now
from amodeling.main import app
from amodeling.services import latex_packages
from amodeling.services import deterministic
from amodeling.services.latex_packages import MissingLatexPackagesError


def _workflow(tmp_path: Path, workflow_id: str = "latex-package-test") -> Path:
    workspace = tmp_path / "workspace"
    (workspace / "paper").mkdir(parents=True)
    db.execute(
        """INSERT INTO workflows(id,template,title,params,status,workspace_dir,
           enable_checkpoints,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            workflow_id,
            "comp_cumcm",
            "LaTeX package test",
            "{}",
            "paused",
            str(workspace),
            0,
            now(),
            now(),
        ),
    )
    return workspace


def _archive(path: str = "texmf/tex/latex/example/example.sty", content: bytes = b"package") -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:xz") as archive:
        member = tarfile.TarInfo(path)
        member.size = len(content)
        archive.addfile(member, io.BytesIO(content))
    return output.getvalue()


def _insert_request(
    workflow_id: str,
    data: bytes,
    *,
    request_id: str = "texpkg_0123456789abcdef0123456789abcdef",
    package_id: str = "example",
    missing_file: str = "example.sty",
    checksum: str | None = None,
) -> str:
    checksum = checksum or hashlib.md5(data, usedforsecurity=False).hexdigest()
    db.execute(
        """INSERT INTO latex_package_requests(
           id,workflow_id,missing_file,package_id,package_version,package_type,
           expected_archive_md5,expected_archive_size,status,detected_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (
            request_id,
            workflow_id,
            missing_file,
            package_id,
            "1.0",
            "TarLzma",
            checksum,
            len(data),
            "detected",
            now(),
        ),
    )
    return request_id


def test_missing_file_parser_is_structured_and_rejects_paths() -> None:
    log = """
    ! LaTeX Error: File `cprotect.sty' not found.
    I can't find file 'tocloft.cls'.
    The required file ../escape.sty is missing.
    File `shell.cmd' not found.
    """

    assert latex_packages.extract_missing_latex_files(log) == [
        "cprotect.sty",
        "tocloft.cls",
    ]


def test_local_manifest_maps_exact_sty_to_package() -> None:
    candidates = latex_packages.discover_package_candidates("cprotect.sty")

    assert candidates
    assert candidates[0]["package_id"] == "cprotect"
    assert candidates[0]["package_type"] == "TarLzma"
    assert candidates[0]["expected_archive_md5"]


def test_detection_persists_confirmation_request_without_network(tmp_path: Path, monkeypatch) -> None:
    workspace = _workflow(tmp_path)
    monkeypatch.setattr(
        latex_packages,
        "_resolve_repository",
        lambda: pytest.fail("detection must never access the network"),
    )

    requests = latex_packages.record_missing_packages(
        workspace, "! LaTeX Error: File `cprotect.sty' not found."
    )

    assert len(requests) == 1
    assert requests[0]["status"] == "detected"
    assert requests[0]["package_id"] == "cprotect"
    assert requests[0]["installable"] is True
    assert not settings.miktex_extensions_dir.joinpath("texmf").exists()


def test_safe_archive_reader_rejects_traversal_and_links() -> None:
    with pytest.raises(RuntimeError, match="outside"):
        latex_packages._safe_archive_files(_archive("../escape.sty"))

    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:xz") as archive:
        member = tarfile.TarInfo("texmf/tex/latex/example/link.sty")
        member.type = tarfile.SYMTYPE
        member.linkname = "C:/Windows/System32/config/SAM"
        archive.addfile(member)
    with pytest.raises(RuntimeError, match="disallowed"):
        latex_packages._safe_archive_files(output.getvalue())


@pytest.mark.asyncio
async def test_confirmed_install_is_isolated_hashed_audited_and_recompiled_searchable(
    tmp_path: Path, monkeypatch
) -> None:
    _workflow(tmp_path)
    data = _archive()
    request_id = _insert_request("latex-package-test", data)

    async def repository() -> str:
        return "https://packages.example.invalid/miktex"

    monkeypatch.setattr(latex_packages, "_resolve_repository", repository)
    monkeypatch.setattr(
        latex_packages,
        "_download_archive",
        lambda _url: (data, "https://packages.example.invalid/miktex/example.tar.lzma"),
    )

    installed = await latex_packages.install_package_requests(
        "latex-package-test", [request_id]
    )

    target = settings.miktex_extensions_dir / "texmf" / "tex" / "latex" / "example" / "example.sty"
    assert target.read_bytes() == b"package"
    assert installed[0]["status"] == "installed"
    assert installed[0]["archive_sha256"] == hashlib.sha256(data).hexdigest()
    assert installed[0]["installed_files"][0]["sha256"] == hashlib.sha256(b"package").hexdigest()
    audit = json.loads(Path(installed[0]["audit_path"]).read_text(encoding="utf-8"))
    assert audit["source_url"].startswith("https://")
    assert audit["installed_files"][0]["path"] == "texmf/tex/latex/example/example.sty"
    assert str(settings.miktex_extensions_dir / "texmf" / "tex") in latex_packages.extension_search_environment()["TEXINPUTS"]


@pytest.mark.asyncio
async def test_checksum_mismatch_fails_without_writing_extension(tmp_path: Path, monkeypatch) -> None:
    _workflow(tmp_path)
    data = _archive()
    request_id = _insert_request("latex-package-test", data, checksum="0" * 32)

    async def repository() -> str:
        return "https://packages.example.invalid/miktex"

    monkeypatch.setattr(latex_packages, "_resolve_repository", repository)
    monkeypatch.setattr(latex_packages, "_download_archive", lambda _url: (data, "https://packages.example.invalid/example.tar.lzma"))

    with pytest.raises(RuntimeError, match="checksum mismatch"):
        await latex_packages.install_package_requests("latex-package-test", [request_id])

    row = db.one("SELECT status,audit_path FROM latex_package_requests WHERE id=?", (request_id,))
    assert row and row["status"] == "failed"
    assert Path(row["audit_path"]).is_file()
    assert not settings.miktex_extensions_dir.joinpath("texmf").exists()


@pytest.mark.asyncio
async def test_arbitrary_package_or_request_id_cannot_reach_repository(tmp_path: Path, monkeypatch) -> None:
    _workflow(tmp_path)
    reached = False

    async def repository() -> str:
        nonlocal reached
        reached = True
        return "https://packages.example.invalid/miktex"

    monkeypatch.setattr(latex_packages, "_resolve_repository", repository)

    with pytest.raises(ValueError, match="identifier"):
        await latex_packages.install_package_requests(
            "latex-package-test", ["example; Remove-Item C:/"]
        )
    assert reached is False


def test_api_requires_literal_confirmation_and_lists_detected_requests(tmp_path: Path) -> None:
    workspace = _workflow(tmp_path)
    latex_packages.record_missing_packages(
        workspace, "! LaTeX Error: File `cprotect.sty' not found."
    )

    with TestClient(app) as client:
        listing = client.get("/api/editor/latex-package-test/latex/missing-packages")
        denied = client.post(
            "/api/editor/latex-package-test/latex/install-packages",
            json={"request_ids": [listing.json()["pending"][0]["id"]], "confirmed": False},
        )

    assert listing.status_code == 200
    assert listing.json()["pending"][0]["package_id"] == "cprotect"
    assert denied.status_code == 422


@pytest.mark.asyncio
async def test_compile_failure_records_missing_package_but_never_installs(
    tmp_path: Path, monkeypatch
) -> None:
    workspace = _workflow(tmp_path)
    (workspace / "paper" / "main.tex").write_text(
        "\\documentclass{article}\\begin{document}x\\end{document}", encoding="utf-8"
    )
    monkeypatch.setattr(
        deterministic,
        "preprocess_latex",
        lambda *_args, **_kwargs: {"fonts": {}, "graphics": 0, "wide_tables": 0, "long_tables": 0, "wide_long_tables": 0, "tikz": 0, "staged_font_files": []},
    )
    monkeypatch.setattr(deterministic, "font_report_markdown", lambda _plan: "font audit")
    monkeypatch.setattr(deterministic, "_repair_tabular_math_delimiters", lambda _path: 0)
    monkeypatch.setattr(deterministic, "_ensure_line_safe_listings", lambda _path: False)
    monkeypatch.setattr(deterministic, "_stage_listing_sources", lambda _path: 0)
    monkeypatch.setattr(deterministic, "_missing_graphics", lambda _path: [])
    monkeypatch.setattr(deterministic, "_source_compliance_findings", lambda _path: [])
    monkeypatch.setattr(deterministic, "_binary", lambda *_args: Path("miktex/xelatex.exe"))

    async def failed_run(*_args, **_kwargs):
        assert "--disable-installer" in _args[0]
        return 1, "! LaTeX Error: File `cprotect.sty' not found."

    monkeypatch.setattr(deterministic, "_run", failed_run)
    monkeypatch.setattr(
        latex_packages,
        "_download_archive",
        lambda _url: pytest.fail("compilation failure must not download packages"),
    )

    with pytest.raises(MissingLatexPackagesError):
        await deterministic.compile_latex(workspace)

    row = db.one("SELECT status,package_id FROM latex_package_requests WHERE workflow_id=?", ("latex-package-test",))
    assert row == {"status": "detected", "package_id": "cprotect"}
    report = (workspace / "paper" / "COMPILE_REPORT.md").read_text(encoding="utf-8")
    assert "未自动下载任何内容" in report


def test_confirmed_install_endpoint_recompiles_after_service_success(tmp_path: Path, monkeypatch) -> None:
    _workflow(tmp_path)
    data = _archive()
    request_id = _insert_request("latex-package-test", data)
    compiled = False

    async def installed(_workflow_id: str, _request_ids: list[str]):
        return [{"id": request_id, "status": "installed"}]

    async def compile_after_install(*_args, **_kwargs):
        nonlocal compiled
        compiled = True

    monkeypatch.setattr("amodeling.routers.editor.install_package_requests", installed)
    monkeypatch.setattr("amodeling.routers.editor.compile_latex", compile_after_install)

    with TestClient(app) as client:
        response = client.post(
            "/api/editor/latex-package-test/latex/install-packages",
            json={"request_ids": [request_id], "confirmed": True},
        )

    assert response.status_code == 200
    assert response.json()["pdf"] == "paper/main.pdf"
    assert compiled is True


def test_startup_recovery_requires_new_confirmation_after_interruption(tmp_path: Path) -> None:
    _workflow(tmp_path)
    data = _archive()
    request_id = _insert_request("latex-package-test", data)
    db.execute("UPDATE latex_package_requests SET status='installing' WHERE id=?", (request_id,))

    assert latex_packages.recover_interrupted_package_installs() == 1
    row = db.one("SELECT status,error_message FROM latex_package_requests WHERE id=?", (request_id,))
    assert row and row["status"] == "failed"
    assert "explicit confirmation" in row["error_message"]
