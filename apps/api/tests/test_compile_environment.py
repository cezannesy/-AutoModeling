from __future__ import annotations

import os
from pathlib import Path

from amodeling.services.deterministic import (
    LISTINGS_GUARD,
    _clean_path,
    _ensure_line_safe_listings,
    _layout_findings,
    _missing_graphics,
    _pdf_boundary_findings,
    _repair_tabular_math_delimiters,
    _stage_listing_sources,
)


def test_clean_path_excludes_files_and_keeps_directories(tmp_path: Path, monkeypatch):
    executable_dir = tmp_path / "bin"
    executable_dir.mkdir()
    executable = executable_dir / "xelatex.exe"
    executable.write_bytes(b"")
    valid = tmp_path / "valid"
    valid.mkdir()
    npm_file = tmp_path / "claude"
    npm_file.write_text("shim", encoding="utf-8")
    monkeypatch.setenv("PATH", os.pathsep.join([str(npm_file) + os.sep, str(valid)]))

    cleaned = _clean_path([str(executable)]).split(os.pathsep)

    assert str(executable_dir.resolve()) in cleaned
    assert str(valid.resolve()) in cleaned
    assert str(npm_file.resolve()) not in cleaned


def test_repair_tabular_math_delimiter_before_column_separator(tmp_path: Path):
    source = tmp_path / "main.tex"
    source.write_text(
        "\\begin{tabular}{cl}\n$x_{ij},y_{ij}^f&I型边、根为$f$的II型边\\\\\n\\end{tabular}\n",
        encoding="utf-8",
    )

    assert _repair_tabular_math_delimiters(source) == 1
    assert "$x_{ij},y_{ij}^f$&I型边、根为$f$" in source.read_text(encoding="utf-8")
    assert _repair_tabular_math_delimiters(source) == 0


def test_line_safe_listings_guard_is_inserted_once(tmp_path: Path):
    source = tmp_path / "main.tex"
    source.write_text("\\documentclass{article}\n\\begin{document}\n\\lstinputlisting{x.py}\n", encoding="utf-8")

    assert _ensure_line_safe_listings(source)
    assert source.read_text(encoding="utf-8").count(LISTINGS_GUARD) == 1
    assert not _ensure_line_safe_listings(source)


def test_layout_findings_reject_severe_overflow_references_and_glyphs():
    # Hard-block threshold is 60pt (an overflow below that runs into the ~70pt
    # page margin without reaching the paper edge; real clipping is caught by the
    # ground-truth ink test). A 66pt overflow is egregious → blocks; 44.5pt is
    # tolerated at the log level.
    log = """Overfull \\hbox (44.5pt too wide)\nOverfull \\hbox (66.0pt too wide)\nLaTeX Warning: Reference `x' undefined\nMissing character: There is no glyph"""

    findings = _layout_findings(log)

    assert any("66.00pt" in finding for finding in findings)
    assert not any("44.50pt" in finding for finding in findings)
    assert any("未定义" in finding for finding in findings)
    assert any("字体缺失" in finding for finding in findings)


def test_pdf_boundary_findings_detect_text_at_physical_edge(tmp_path: Path):
    import fitz

    pdf = tmp_path / "edge.pdf"
    document = fitz.open()
    page = document.new_page(width=200, height=200)
    page.insert_text((196, 100), "clipped text")
    document.save(pdf)
    document.close()

    assert _pdf_boundary_findings(pdf)


def test_pdf_boundary_ignores_internal_page_classification_marker(tmp_path: Path):
    import fitz

    pdf = tmp_path / "marker.pdf"
    document = fitz.open()
    page = document.new_page(width=200, height=200)
    page.insert_text((2, 2), "MASPAGE:MAIN", fontsize=1)
    document.save(pdf)
    document.close()

    assert _pdf_boundary_findings(pdf) == []


def test_listing_sources_are_safely_staged_without_mutating_code(tmp_path: Path):
    paper = tmp_path / "paper"
    code = tmp_path / "code"
    paper.mkdir(); code.mkdir()
    source = code / "main.py"
    source.write_text("assert x ≤ 3  # a → b\n", encoding="utf-8")
    tex = paper / "main.tex"
    tex.write_text("\\lstinputlisting{../code/main.py}\n", encoding="utf-8")

    assert _stage_listing_sources(paper) == 1
    assert "≤" in source.read_text(encoding="utf-8")
    staged = next((paper / ".mas-listings").iterdir())
    assert "x <= 3" in staged.read_text(encoding="utf-8")
    assert ".mas-listings/" in tex.read_text(encoding="utf-8")


def test_missing_graphics_respects_graphicspath_and_split_sections(tmp_path: Path):
    paper = tmp_path / "paper"
    figures = tmp_path / "figures" / "generated"
    sections = paper / "sections"
    figures.mkdir(parents=True); sections.mkdir(parents=True)
    (figures / "exists.png").write_bytes(b"png")
    (paper / "main.tex").write_text("\\graphicspath{{../figures/generated/}}\n", encoding="utf-8")
    (sections / "body.tex").write_text("\\includegraphics{exists}\n\\includegraphics{missing}\n", encoding="utf-8")

    assert _missing_graphics(tmp_path) == ["paper/sections/body.tex: missing"]


def test_listings_in_split_section_enable_guard_in_main(tmp_path: Path):
    paper = tmp_path / "paper"
    sections = paper / "sections"
    sections.mkdir(parents=True)
    main = paper / "main.tex"
    main.write_text("\\documentclass{article}\n\\begin{document}\n", encoding="utf-8")
    (sections / "appendix.tex").write_text("\\lstinputlisting{../../code/main.py}\n", encoding="utf-8")

    assert _ensure_line_safe_listings(main)
    assert "% MAS-LISTINGS-GUARD" in main.read_text(encoding="utf-8")
