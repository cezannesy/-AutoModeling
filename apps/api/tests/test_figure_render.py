"""Figure render engine: HTML/drawio -> vector PDF via MCP tools.

The real engines spawn Electron (printToPDF) / draw.io, which are not available
in the test environment, so the subprocess boundary (run_bounded_process) is
mocked. These tests lock the tool contract: the render tools build the right
command, write the output into the workspace, surface ok/error, and are
registered + policy-gated. End-to-end vector-PDF fidelity is covered by the
deterministic figure quality gate (_pdf_figure_health) on real runs.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from amodeling.services import figure_render, process_control
from amodeling.services.tools import WorkspaceTools
from amodeling.services.process_control import ProcessResult


@pytest.mark.asyncio
async def test_render_html_pdf_invokes_capture_and_writes_pdf(tmp_path, monkeypatch):
    (tmp_path / "figures" / "html").mkdir(parents=True)
    (tmp_path / "figures" / "html" / "flow.html").write_text("<html><body>flow</body></html>", encoding="utf-8")
    monkeypatch.setenv("MAS_ELECTRON_EXE", str(tmp_path / "electron.exe"))
    (tmp_path / "electron.exe").write_text("stub", encoding="utf-8")

    captured: dict = {}

    async def fake_run(command, *, cwd, timeout, env=None, owner=None, **_):
        captured["command"] = list(command)
        # Simulate Electron writing the vector PDF.
        out = command[command.index("--mas-capture") + 1]
        cfg = json.loads(Path(out).read_text(encoding="utf-8"))
        target = cfg["targets"][0]
        Path(target["out"]).write_bytes(b"%PDF-1.5\n%stub vector\n%%EOF\n")
        return ProcessResult(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(process_control, "run_bounded_process", fake_run)
    monkeypatch.setattr(figure_render, "run_bounded_process", fake_run)

    tools = WorkspaceTools(tmp_path, workflow_id="wf1")
    result = json.loads(await tools.call("render_html_pdf", {"html": "figures/html/flow.html", "out": "figures/flow.pdf"}))

    assert result["ok"] is True
    assert result["path"] == "figures/flow.pdf"
    assert result["engine"] == "electron_printToPDF"
    assert (tmp_path / "figures" / "flow.pdf").read_bytes().startswith(b"%PDF")
    assert "--mas-capture" in captured["command"]


@pytest.mark.asyncio
async def test_render_drawio_pdf_invokes_cli_export(tmp_path, monkeypatch):
    (tmp_path / "figures").mkdir()
    (tmp_path / "figures" / "arch.drawio").write_text("<mxGraphModel></mxGraphModel>", encoding="utf-8")
    monkeypatch.setenv("MAS_DRAWIO_EXE", str(tmp_path / "draw.io.exe"))
    (tmp_path / "draw.io.exe").write_text("stub", encoding="utf-8")

    captured: dict = {}

    async def fake_run(command, *, cwd, timeout, env=None, owner=None, **_):
        captured["command"] = list(command)
        out = command[command.index("--output") + 1]
        Path(out).write_bytes(b"%PDF-1.5\n%stub\n%%EOF\n")
        return ProcessResult(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(process_control, "run_bounded_process", fake_run)
    monkeypatch.setattr(figure_render, "run_bounded_process", fake_run)

    tools = WorkspaceTools(tmp_path, workflow_id="wf1")
    result = json.loads(await tools.call("render_drawio_pdf", {"drawio": "figures/arch.drawio", "out": "figures/arch.pdf"}))

    assert result["ok"] is True and result["engine"] == "drawio_cli"
    assert "--crop" in captured["command"] and "--export" in captured["command"]
    assert (tmp_path / "figures" / "arch.pdf").read_bytes().startswith(b"%PDF")


@pytest.mark.asyncio
async def test_render_html_pdf_reports_failure_without_output(tmp_path, monkeypatch):
    (tmp_path / "figures" / "html").mkdir(parents=True)
    (tmp_path / "figures" / "html" / "bad.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.setenv("MAS_ELECTRON_EXE", str(tmp_path / "electron.exe"))
    (tmp_path / "electron.exe").write_text("stub", encoding="utf-8")

    async def fake_run(command, *, cwd, timeout, env=None, owner=None, **_):
        return ProcessResult(returncode=1, stdout=b"", stderr=b"render blew up")

    monkeypatch.setattr(process_control, "run_bounded_process", fake_run)
    monkeypatch.setattr(figure_render, "run_bounded_process", fake_run)

    tools = WorkspaceTools(tmp_path, workflow_id="wf1")
    result = json.loads(await tools.call("render_html_pdf", {"html": "figures/html/bad.html", "out": "figures/bad.pdf"}))
    assert result["ok"] is False and "render blew up" in result["error"]
    assert not (tmp_path / "figures" / "bad.pdf").exists()
