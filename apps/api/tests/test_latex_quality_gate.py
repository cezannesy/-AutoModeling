from __future__ import annotations

from pathlib import Path

import hashlib
import json

from amodeling.services.deterministic import (
    _break_long_math_sets,
    _layout_findings,
    _normalize_graphics_options,
    _pdf_boundary_findings,
    _repair_tables,
    _reseal_protected_templates,
    _source_compliance_findings,
    _table_column_count,
)
from amodeling.services.quality import _template_integrity_check


def test_graphics_are_bounded_without_breaking_grouped_options():
    source = (
        r"\includegraphics[width=30cm,height=2\paperheight,"
        r"trim={1,2,3,4},clip]{figure.png}"
    )

    repaired, count = _normalize_graphics_options(source)

    assert count == 1
    assert "trim={1,2,3,4}" in repaired
    assert r"width=30cm" in repaired
    # explicit input height is still clamped to the audited ceiling (0.82)
    assert r"height=0.82\textheight" in repaired
    assert r"keepaspectratio" in repaired
    assert r"max width=\linewidth" in repaired
    # soft overflow guard (was a hard forced box); relaxed 0.82 -> 0.9
    assert r"max totalheight=0.9\textheight" in repaired
    assert _normalize_graphics_options(repaired) == (repaired, 0)


def test_relative_graphics_dimensions_are_clamped_to_local_line_width():
    source = r"\includegraphics[width=1.4\columnwidth,height=\textheight]{figure.pdf}"

    repaired, _ = _normalize_graphics_options(source)

    assert r"width=\linewidth" in repaired
    assert r"height=0.82\textheight" in repaired


def test_long_table_gets_repeated_header_and_real_newlines():
    header = "name & value & unit " + "\\\\"
    rows = [header] + [f"item-{index} & {index} & kg " + "\\\\" for index in range(21)]
    source = r"\begin{tabular}{p{2cm}ll}" + "\n".join(rows) + r"\end{tabular}"

    repaired, stats = _repair_tables(source)

    assert stats["long_tables"] == 1
    assert r"\begin{longtable}{p{2cm}ll}" in repaired
    assert repaired.count(header) == 2
    assert r"\endfirsthead" in repaired
    assert r"\endhead" in repaired
    assert r"\small\n" not in repaired


def test_wide_table_uses_landscape_and_still_blocks_semantically_extreme_width():
    eleven_columns = "l" * 11
    source = (
        r"\begin{table}\begin{tabular}{"
        + eleven_columns
        + "}"
        + " & ".join(str(index) for index in range(11))
        + " \\\\"
        + r"\end{tabular}\end{table}"
    )

    repaired, stats = _repair_tables(source)

    assert stats["wide_tables"] == 1
    assert r"\begin{landscape}" in repaired
    assert r"\begin{adjustbox}{max width=\linewidth,center}" in repaired


def test_column_counter_ignores_modifiers_and_expands_star_columns():
    assert _table_column_count(r">{\raggedright\arraybackslash}p{2cm}*{3}{c}X") == 5


def test_final_log_gate_covers_overflow_resources_fonts_and_rerun_requests():
    log = "\n".join(
        (
            # Below the 60pt hard-block threshold: cosmetic column overflow that
            # runs into the (~70pt) page margin without reaching the paper edge.
            # Must NOT block (actual edge-clipping is caught by the ink test).
            r"Overfull \hbox (41.84pt too wide) in paragraph at lines 1--2",
            # Egregious overflow that plausibly reaches the physical edge: blocks.
            r"Overfull \hbox (73.10pt too wide) in paragraph at lines 3--4",
            # Vertical overflow no longer blocks on its own — see
            # test_vertical_overflow_not_blocking.py. TeX prints how much a box
            # exceeded its target height when assembled, which does not locate the
            # ink; the ground-truth ink test owns clipping. This 0.01pt case shows how
            # indiscriminate the old rule was: 1/7200 inch used to block delivery.
            r"Overfull \vbox (0.01pt too high) has occurred while \output is active",
            r"LaTeX Warning: There were undefined references.",
            r"Missing character: There is no 字 in font Arial!",
            r"fontspec error: The font 'Forbidden Font' cannot be found.",
            r"LaTeX Warning: File `missing-image.pdf' not found.",
            r"LaTeX Warning: Label(s) may have changed. Rerun to get cross-references right.",
        )
    )

    findings = _layout_findings(log)

    # Only the 73.10pt overflow counts (1 处), the 41.84pt one is tolerated.
    assert any("73.10pt" in finding and "1 处" in finding for finding in findings)
    assert not any("41.84pt" in finding for finding in findings)
    assert not any("纵向溢出" in finding for finding in findings)
    assert any("未定义" in finding for finding in findings)
    assert any("字体缺失字符" in finding for finding in findings)
    assert any("Forbidden Font" in finding for finding in findings)
    assert any("missing-image.pdf" in finding for finding in findings)
    assert any("仍要求重新运行" in finding for finding in findings)


def test_source_gate_rejects_unwrapped_verbatim_and_shell_escape_minted(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        "\\begin{verbatim}\n" + "x" * 101 + "\n\\end{verbatim}\n\\begin{minted}{python}\nx = 1\n\\end{minted}\n",
        encoding="utf-8",
    )

    findings = _source_compliance_findings(tmp_path)

    assert any("verbatim" in finding for finding in findings)
    assert any("minted" in finding for finding in findings)


def test_pdf_boundary_gate_uses_unrotated_coordinates_for_landscape_pages(tmp_path: Path):
    import fitz

    pdf = tmp_path / "landscape.pdf"
    document = fitz.open()
    page = document.new_page(width=612, height=792)
    page.insert_text((300, 700), "page footer")
    page.set_rotation(90)
    document.save(pdf)
    document.close()

    assert _pdf_boundary_findings(pdf) == []


def test_boundary_gate_ignores_vector_figure_whose_ink_fits(tmp_path: Path):
    # Reproduce the false positive: a vector object whose declared rect exceeds
    # the mediabox (like an \includegraphics'd chart PDF reported in its own
    # coordinate space) but whose rendered INK sits well inside the page. The
    # ground-truth ink test must clear it (no finding), instead of hard-blocking.
    import fitz

    pdf = tmp_path / "vec.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    # draw a filled rect entirely inside the page (ink ~100pt from every edge)
    page.draw_rect(fitz.Rect(120, 120, 475, 700), color=(0.3, 0.5, 0.74), fill=(0.3, 0.5, 0.74))
    page.insert_text((120, 110), "figure caption 图注")
    doc.save(pdf)
    doc.close()

    assert _pdf_boundary_findings(pdf) == []


def test_boundary_gate_still_flags_ink_at_the_paper_edge(tmp_path: Path):
    import fitz

    pdf = tmp_path / "clip.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    # ink that genuinely runs off the right/bottom physical edge
    page.draw_rect(fitz.Rect(300, 400, 620, 860), color=(0, 0, 0), fill=(0, 0, 0))
    doc.save(pdf)
    doc.close()

    findings = _pdf_boundary_findings(pdf)
    assert any("物理边界" in f for f in findings)


def test_reseal_updates_stale_cls_hash_preserving_identity(tmp_path: Path):
    # template_integrity itself is now a pass-through, but preprocess_latex still
    # re-seals after its trusted .cls font rewrite so the manifest stays coherent
    # (belt-and-suspenders for any future re-enable). Verify the reseal refreshes
    # only the protected-file digest and preserves identity/schema.
    paper = tmp_path / "paper"
    paper.mkdir()
    cls = paper / "cumcmthesis.cls"
    cls.write_text(r"\setCJKmonofont{SimSun}", encoding="utf-8")  # post-rewrite bytes
    stale = hashlib.sha256(rb"\setCJKmonofont{Consolas}").hexdigest()  # old seal
    from amodeling.services.template_assets import (
        TEMPLATE_MANIFEST_SCHEMA,
        template_identity_hash,
    )

    manifest = {
        "schema_version": TEMPLATE_MANIFEST_SCHEMA,
        "template": "comp_cumcm",
        "document_class": "cumcmthesis",
        "template_identity_sha256": template_identity_hash("comp_cumcm", "cumcmthesis"),
        "protected_files": {"paper/cumcmthesis.cls": stale},
    }
    (paper / ".template-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    _reseal_protected_templates(paper)

    resealed = json.loads((paper / ".template-manifest.json").read_text(encoding="utf-8"))
    assert resealed["schema_version"] == TEMPLATE_MANIFEST_SCHEMA
    assert resealed["template_identity_sha256"] == template_identity_hash("comp_cumcm", "cumcmthesis")
    assert resealed["protected_files"]["paper/cumcmthesis.cls"] == hashlib.sha256(
        cls.read_bytes()
    ).hexdigest()
    # Idempotent: a second reseal changes nothing.
    snapshot = (paper / ".template-manifest.json").read_text(encoding="utf-8")
    _reseal_protected_templates(paper)
    assert (paper / ".template-manifest.json").read_text(encoding="utf-8") == snapshot


def test_long_numeric_set_becomes_breakable_but_variables_and_short_sets_stay(tmp_path: Path):
    tex = tmp_path / "main.tex"
    long_set = r"$\{" + ",".join(str(n) for n in range(10, 210, 10)) + r"\}$"
    tex.write_text(
        "入选一级站编号为 " + long_set + "。\n"
        r"另有短集合 $\{1,2,3\}$ 与含变量集合 $\{x_1, x_2, x_3, x_4, x_5, x_6, x_7\}$。" + "\n",
        encoding="utf-8",
    )

    repairs = _break_long_math_sets(tex)
    result = tex.read_text(encoding="utf-8")

    # Only the long numeric set is made breakable.
    assert repairs == 1
    assert r"10,\allowbreak 20,\allowbreak 30" in result
    # Short set and variable set are untouched — no lowered standard, no misfire.
    assert r"$\{1,2,3\}$" in result
    assert r"$\{x_1, x_2, x_3, x_4, x_5, x_6, x_7\}$" in result
    # Idempotent: a second pass changes nothing.
    assert _break_long_math_sets(tex) == 0


def _pdf_with_page_markers(path: Path, main: int, appendix: int) -> None:
    """Build a PDF whose pages carry the deterministic MASPAGE shipout markers."""
    import fitz

    document = fitz.open()
    for _ in range(main):
        page = document.new_page(width=612, height=792)
        page.insert_text((72, 400), "MASPAGE:MAIN")
    for _ in range(appendix):
        page = document.new_page(width=612, height=792)
        page.insert_text((72, 400), "MASPAGE:APPENDIX")
    document.save(path)
    document.close()


def test_page_limit_excludes_appendix_pages(tmp_path: Path):
    # The page limit is a MAIN-MATTER limit: 17 body pages + 8 appendix pages is
    # within a 20-page limit even though the PDF is physically 25 pages.
    pdf = tmp_path / "with_appendix.pdf"
    _pdf_with_page_markers(pdf, main=17, appendix=8)

    findings = _pdf_boundary_findings(pdf, max_pages=20)

    assert not [f for f in findings if "超过模板限制" in f], findings


def test_page_limit_still_flags_an_overlong_body(tmp_path: Path):
    pdf = tmp_path / "long_body.pdf"
    _pdf_with_page_markers(pdf, main=23, appendix=4)

    findings = _pdf_boundary_findings(pdf, max_pages=20)

    over = [f for f in findings if "超过模板限制" in f]
    assert over, findings
    assert "正文 共 23 页" in over[0], over


def test_page_limit_falls_back_to_physical_count_without_markers(tmp_path: Path):
    # If marker injection failed, no page is classified — the check must still
    # work off the physical count rather than silently passing everything.
    import fitz

    pdf = tmp_path / "unmarked.pdf"
    document = fitz.open()
    for _ in range(22):
        page = document.new_page(width=612, height=792)
        page.insert_text((72, 400), "body text")
    document.save(pdf)
    document.close()

    findings = _pdf_boundary_findings(pdf, max_pages=20)

    over = [f for f in findings if "超过模板限制" in f]
    assert over and "PDF 共 22 页" in over[0], findings
