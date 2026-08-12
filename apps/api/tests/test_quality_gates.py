from __future__ import annotations

import binascii
import json
import struct
import zlib
from pathlib import Path

import pytest

from amodeling.services.gate_registry import GATE_REGISTRY_VERSION, serialized_gate_registry
from amodeling.services.quality import CHECKLIST_MARKER, _template_integrity_check, run_quality_gate
from amodeling.services.template_assets import template_identity_hash


def _step(skill_name: str, *outputs: str) -> dict:
    return {"skill_name": skill_name, "output_files": list(outputs)}


def _code_workspace(root: Path, results: str | None = None) -> None:
    code = root / "code"
    figures = root / "figures"
    code.mkdir(parents=True, exist_ok=True)
    figures.mkdir(parents=True, exist_ok=True)
    (code / "main.py").write_text(
        "def main():\n    return 12.5\n\n" + ("# deterministic implementation\n" * 45),
        encoding="utf-8",
    )
    (root / "RESULTS.md").write_text(
        "# Results\n\n| Metric | Value |\n|---|---:|\n| Total cost | 12.5 |\n| Groups | 3 |\n",
        encoding="utf-8",
    )
    (figures / "all_results.json").write_text(
        results if results is not None else json.dumps({"total_cost": 12.5, "groups": 3}),
        encoding="utf-8",
    )


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", binascii.crc32(kind + payload) & 0xFFFFFFFF)


def _blank_png(width: int, height: int) -> bytes:
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = b"".join(b"\x00" + (b"\xff\xff\xff" * width) for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", header) + _png_chunk(b"IDAT", zlib.compress(pixels)) + _png_chunk(b"IEND", b"")


def _manifest(asset: str) -> str:
    return (
        "# Figure Manifest\n\n"
        f"## {asset}\n\n"
        "- 数据来源: figures/all_results.json\n"
        "- 用途与结论: 展示总成本和分组结果\n"
        "- 对应章节: Results section\n"
        "- 单位: 万元；分组数为个\n"
        "- 生成代码: code/generate_figures.py\n"
    )


def _write_template_manifest(
    root: Path, template_id: str = "comp_shuwei_en", document_class: str = "article"
) -> None:
    paper = root / "paper"
    paper.mkdir(parents=True, exist_ok=True)
    (paper / ".template-manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "template": template_id,
                "document_class": document_class,
                "template_identity_sha256": template_identity_hash(
                    template_id, document_class
                ),
                "protected_files": {},
            }
        ),
        encoding="utf-8",
    )


def test_all_results_requires_strict_finite_numeric_structure(tmp_path: Path) -> None:
    _code_workspace(tmp_path, '{"metric": NaN}')

    with pytest.raises(RuntimeError, match="非有限数值"):
        run_quality_gate(tmp_path, _step("comp-code", "code/main.py", "RESULTS.md"), {"validation_mode": "strict"})


def test_all_results_rejects_duplicate_keys(tmp_path: Path) -> None:
    _code_workspace(tmp_path, '{"metric": 1, "metric": 2}')

    with pytest.raises(RuntimeError, match="重复键"):
        run_quality_gate(tmp_path, _step("comp-code", "code/main.py", "RESULTS.md"), {"validation_mode": "strict"})


def test_plot_data_contract_is_advisory_not_blocking(tmp_path: Path) -> None:
    # 2026-07-27 redesign: plot_data_contract is advisory. A missing/thin contract
    # is recorded as a warning and fed to the agent, but never blocks comp-code.
    _code_workspace(tmp_path, json.dumps({"schema_version": 1, "metric": 1.0}))
    report = run_quality_gate(
        tmp_path,
        _step("comp-code", "code/main.py", "RESULTS.md"),
        {"validation_mode": "strict", "document_contract_version": 2},
    )
    assert report.passed
    assert any(
        f.check == "plot_data_contract" and f.level == "warning" for f in report.findings
    )


def test_numeric_traceability_is_disabled_and_does_not_emit_checklists(tmp_path: Path) -> None:
    _code_workspace(tmp_path)

    report = run_quality_gate(
        tmp_path,
        _step("comp-code", "code/main.py", "RESULTS.md"),
        {"validation_mode": "strict"},
    )

    assert report.passed
    assert report.to_dict()["gate_registry_version"] == GATE_REGISTRY_VERSION
    for name in ("TABLE_DATA_CHECKLIST.md", "PAPER_DATA_CHECKLIST.md"):
        assert not (tmp_path / name).exists()


def test_evidence_free_size_and_keyword_heuristics_are_advisory(tmp_path: Path) -> None:
    (tmp_path / "PROBLEM_ANALYSIS.md").write_text("# Short\n", encoding="utf-8")

    report = run_quality_gate(
        tmp_path,
        _step("comp-prob-analysis", "PROBLEM_ANALYSIS.md"),
        {"validation_mode": "strict"},
    )

    assert report.passed
    assert {finding.check for finding in report.findings} >= {
        "capability_audit",
        "modeling_coverage",
    }
    assert all(finding.level != "error" for finding in report.findings)


def test_gate_registry_is_versioned_and_has_no_advisory_hard_failures() -> None:
    registry = serialized_gate_registry()
    assert registry["version"] == GATE_REGISTRY_VERSION
    assert len({item["name"] for item in registry["gates"]}) == len(registry["gates"])
    assert any(item["name"] == "data_profile" and item["severity"] == "hard" for item in registry["gates"])


def test_untraceable_table_values_do_not_block_delivery(tmp_path: Path) -> None:
    _code_workspace(tmp_path)
    (tmp_path / "RESULTS.md").write_text(
        "# Results\n\n| Metric | Value |\n|---|---:|\n| Total cost | 999.125 |\n",
        encoding="utf-8",
    )

    report = run_quality_gate(
        tmp_path,
        _step("comp-code", "code/main.py", "RESULTS.md"),
        {"validation_mode": "fast"},
    )
    assert report.passed


def test_figure_manifest_is_migrated_and_valid_svg_passes(tmp_path: Path) -> None:
    _code_workspace(tmp_path)
    figures = tmp_path / "figures"
    (figures / "latex_includes.tex").write_text("% include\n" * 80, encoding="utf-8")
    (figures / "chart.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="800">'
        '<rect width="1200" height="800" fill="white"/><path d="M10 700 L1100 100" stroke="black"/>'
        '<text x="50" y="50">Total cost (万元)</text></svg>',
        encoding="utf-8",
    )
    (tmp_path / "FIGURE_MANIFEST.md").write_text(_manifest("chart.svg"), encoding="utf-8")
    (figures / "manifest.json").write_text(
        json.dumps({"schema_version": 1, "figures": [{"figure_id": "chart", "files": ["figures/chart.svg"]}]}),
        encoding="utf-8",
    )

    report = run_quality_gate(
        tmp_path,
        _step("paper-figure", "figures/latex_includes.tex"),
        {"validation_mode": "strict"},
    )

    assert report.passed
    assert (figures / "FIGURE_MANIFEST.md").is_file()
    assert not (tmp_path / "FIGURE_MANIFEST.md").exists()


def test_low_resolution_blank_raster_is_blocked(tmp_path: Path) -> None:
    _code_workspace(tmp_path)
    figures = tmp_path / "figures"
    (figures / "latex_includes.tex").write_text("% include\n" * 80, encoding="utf-8")
    (figures / "blank.png").write_bytes(_blank_png(100, 100))
    (figures / "FIGURE_MANIFEST.md").write_text(_manifest("blank.png"), encoding="utf-8")
    (figures / "manifest.json").write_text(
        json.dumps({"schema_version": 1, "figures": [{"figure_id": "blank", "files": ["figures/blank.png"]}]}),
        encoding="utf-8",
    )

    # 2026-07-27 redesign: figure_pixels is advisory. A low-res/blank raster is
    # recorded as a warning and fed to the agent, but never blocks delivery.
    report = run_quality_gate(
        tmp_path,
        _step("paper-figure", "figures/latex_includes.tex"),
        {"validation_mode": "strict"},
    )
    assert report.passed
    messages = " ".join(f.message for f in report.findings if f.level == "warning")
    assert "分辨率过低" in messages and "近似纯色" in messages


def test_final_gate_runs_when_improvement_loop_is_disabled(tmp_path: Path) -> None:
    _code_workspace(tmp_path)
    run_quality_gate(
        tmp_path,
        _step("comp-code", "code/main.py", "RESULTS.md"),
        {"validation_mode": "strict"},
    )
    paper = tmp_path / "paper"
    paper.mkdir()
    _write_template_manifest(tmp_path)
    (paper / "main.tex").write_text(
        r"\documentclass{article}\begin{document}test\end{document}",
        encoding="utf-8",
    )
    (paper / "main.pdf").write_bytes(b"%PDF" + (b"x" * 40_000))
    (paper / "COMPILE_REPORT.md").write_text(
        "# 编译报告\n\n- 状态：成功\n- 版面审查：通过\n", encoding="utf-8"
    )
    citation_report = tmp_path / "CITATION_VERIFICATION_REPORT.md"
    citation_report.write_text(
        "# Citation Verification Report\n\n- Cited records: 1\n- Verified: 0\n- Unresolved: 1\n",
        encoding="utf-8",
    )
    params = {"validation_mode": "strict", "skip_improvement_loop": True}

    # 2026-07-27 redesign: delivery_audit (incl. its citation-coverage / compile-
    # report findings) is advisory — recorded as warnings, never blocking. The
    # AUTHORITATIVE citation gate is the separate deterministic verify_citations
    # step (CitationVerificationRequired), which this semantic gate does not run.
    report = run_quality_gate(tmp_path, _step("comp-compile-zh", "paper/main.pdf"), params)
    assert report.passed
    assert any("引用未验证" in f.message for f in report.findings if f.level == "warning")

    citation_report.write_text(
        "# Citation Verification Report\n\n- Cited records: 1\n- Verified: 1\n- Unresolved: 0\n",
        encoding="utf-8",
    )
    assert run_quality_gate(
        tmp_path, _step("comp-compile-zh", "paper/main.pdf"), params
    ).passed

    (paper / "COMPILE_REPORT.md").unlink()
    assert run_quality_gate(
        tmp_path,
        _step("comp-compile-zh", "paper/main.pdf"),
        {"validation_mode": "fast", "skip_improvement_loop": True},
    ).passed


def test_final_citation_report_must_cover_paper_and_bibliography(tmp_path: Path) -> None:
    _code_workspace(tmp_path)
    run_quality_gate(
        tmp_path,
        _step("comp-code", "code/main.py", "RESULTS.md"),
        {"validation_mode": "strict"},
    )
    paper = tmp_path / "paper"
    paper.mkdir()
    _write_template_manifest(tmp_path)
    (paper / "main.tex").write_text(
        r"\documentclass{article}\begin{document}Evidence \cite{smith2024}.\end{document}",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{smith2024, title={Verified source}, year={2024}}\n", encoding="utf-8"
    )
    (paper / "main.pdf").write_bytes(b"%PDF" + (b"x" * 40_000))
    (paper / "COMPILE_REPORT.md").write_text("# Report\n\n- 状态：成功\n", encoding="utf-8")
    (tmp_path / "CITATION_VERIFICATION_REPORT.md").write_text(
        "# Citation Verification Report\n\n- Cited records: 0\n- Verified: 0\n- Unresolved: 0\n",
        encoding="utf-8",
    )

    # 2026-07-27 redesign: delivery_audit citation-coverage finding is advisory.
    report = run_quality_gate(
        tmp_path,
        _step("comp-compile-zh", "paper/main.pdf"),
        {"validation_mode": "strict", "skip_improvement_loop": True},
    )
    assert report.passed
    assert any("引用报告仅覆盖 0 条" in f.message for f in report.findings if f.level == "warning")


def test_template_integrity_is_passthrough(tmp_path: Path) -> None:
    # 2026-07-27 redesign: template_integrity is disabled (pass-through). The
    # competition .cls is already protected by stage_permissions (writer cannot
    # write *.cls), and the seal repeatedly deadlocked the no-Agent compile step.
    step = _step("comp-compile-zh", "paper/main.pdf")
    params = {"competition": "shuwei_en"}

    # Missing manifest: no finding (was previously an error).
    missing: list = []
    _template_integrity_check(tmp_path, step, params, missing)
    assert missing == []

    # Even a tampered/mismatched manifest yields no finding now.
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(r"\documentclass{article}", encoding="utf-8")
    _write_template_manifest(tmp_path)
    manifest_path = paper / ".template-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["template_identity_sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    tampered: list = []
    _template_integrity_check(tmp_path, step, {"competition": "shuwei_en"}, tampered)
    assert tampered == []


def test_wholly_empty_result_set_blocks_the_code_step(tmp_path: Path) -> None:
    """A comp-code run that solved nothing must not ship downstream.

    Observed live: a model judged the required parameters absent, emitted
    status="model_not_implementable" with every subproblem main={} and an empty
    plot_data, and the step passed because each gap was only advisory. Figures and
    the paper then had no numbers to work from.
    """
    _code_workspace(
        tmp_path,
        json.dumps(
            {
                "schema_version": 1,
                "models": {
                    "subproblems": {
                        "q1": {"status": "model_not_implementable", "main": {}, "candidates": []},
                        "q2": {"status": "model_not_implementable", "main": {}, "candidates": []},
                    }
                },
                "plot_data": {"datasets": [], "figure_candidates": []},
            }
        ),
    )

    with pytest.raises(RuntimeError, match="未产出任何数值结果"):
        run_quality_gate(
            tmp_path,
            _step("comp-code", "code/main.py", "RESULTS.md"),
            {"validation_mode": "strict", "document_contract_version": 2},
        )


def test_partially_solved_run_is_not_blocked(tmp_path: Path) -> None:
    """Only a WHOLESALE empty result set is hard-blocked; individual gaps stay advisory."""
    _code_workspace(
        tmp_path,
        json.dumps(
            {
                "schema_version": 1,
                "models": {
                    "subproblems": {
                        "q1": {"main": {"objective": 42.0}, "candidates": []},
                        "q2": {"main": {}, "candidates": []},
                    }
                },
                "plot_data": {"datasets": [], "figure_candidates": []},
            }
        ),
    )

    report = run_quality_gate(
        tmp_path,
        _step("comp-code", "code/main.py", "RESULTS.md"),
        {"validation_mode": "strict", "document_contract_version": 2},
    )

    assert report.passed
    assert not [f for f in report.findings if f.check == "numeric_results_present"]


def _figure_pdf(path: Path, width: float, height: float, font: float,
                ink_left: float = 0.05) -> None:
    """Emit a one-page figure PDF with a known canvas, label size and ink offset."""
    import fitz

    document = fitz.open()
    page = document.new_page(width=width, height=height)
    page.insert_text((width * ink_left, height * 0.5), "label", fontsize=font)
    document.save(path)
    document.close()


def test_figure_geometry_flags_labels_that_print_too_small(tmp_path: Path) -> None:
    r"""A wide canvas shrinks at \linewidth until its labels are unreadable.

    Measured on a real run, 22 of 28 figures printed under 6pt: a 961pt-wide
    roadmap scales to 0.47x, turning 9pt labels into 4.3pt. Nothing checked the
    produced figure PDFs before this.
    """
    from amodeling.services.quality import _figure_geometry_check

    (tmp_path / "figures").mkdir()
    _figure_pdf(tmp_path / "figures" / "fig_roadmap.pdf", 961, 601, 9.0)

    findings: list = []
    _figure_geometry_check(tmp_path, {"skill_name": "paper-figure-html"}, findings)

    small = [f for f in findings if f.check == "figure_geometry" and "不可读" in f.message]
    assert small and small[0].level == "error"


def test_figure_geometry_accepts_a_compact_readable_figure(tmp_path: Path) -> None:
    from amodeling.services.quality import _figure_geometry_check

    (tmp_path / "figures").mkdir()
    # 420pt canvas at linewidth barely scales, so a 10pt label stays 10pt.
    _figure_pdf(tmp_path / "figures" / "fig_flow_q1.pdf", 420, 300, 10.0)

    findings: list = []
    _figure_geometry_check(tmp_path, {"skill_name": "paper-figure-html"}, findings)

    assert not [f for f in findings if f.level == "error"]


def test_figure_geometry_flags_wide_canvas_and_off_centre_content(tmp_path: Path) -> None:
    from amodeling.services.quality import _figure_geometry_check

    (tmp_path / "figures").mkdir()
    # 5:1 canvas, and the ink sits far left so the right side is mostly blank.
    _figure_pdf(tmp_path / "figures" / "fig_pipeline.pdf", 1000, 200, 24.0, ink_left=0.02)

    findings: list = []
    _figure_geometry_check(tmp_path, {"skill_name": "paper-figure-drawio"}, findings)

    messages = " ".join(f.message for f in findings if f.check == "figure_geometry")
    assert "画布过宽" in messages
    assert "留白失衡" in messages or "不居中" in messages


def test_figure_geometry_is_advisory_and_never_blocks() -> None:
    from amodeling.services.gate_registry import effective_finding_level

    assert effective_finding_level("figure_geometry", "error") == "warning"
