from __future__ import annotations

import json
import zipfile
from pathlib import Path

from docx import Document

from amodeling.services.docx_pipeline import (
    PROFILE_PATH,
    blocking_issues,
    build_reference_docx,
    inspect_exported_docx,
    inspect_markdown,
    write_docx_report,
)
from amodeling.services.deterministic import export_docx


def _markdown(root: Path, *, image: bool = True) -> None:
    paper = root / "paper"
    figures = root / "figures"
    paper.mkdir(parents=True)
    figures.mkdir(parents=True)
    if image:
        (figures / "chart.png").write_bytes(b"not-used-by-profile")
    (paper / "main.md").write_text(
        "# 题目\n\n## 摘要\n\n" + "研究内容。" * 1700
        + "\n\n## 模型建立\n\n| 指标 | 数值 |\n|---|---|\n| 成本 | 12 |\n\n"
        + "![结果图](../figures/chart.png)\n\n## 参考文献\n\n[1] 示例。\n",
        encoding="utf-8",
    )


def test_markdown_profile_and_reference_doc_use_audited_system_fonts(tmp_path: Path) -> None:
    _markdown(tmp_path)
    profile = inspect_markdown(tmp_path, language="zh", template_id="comp_cumcm")
    assert not blocking_issues(profile)
    assert profile.tables == 1 and profile.figures == 1
    assert json.loads((tmp_path / PROFILE_PATH).read_text(encoding="utf-8"))["template_id"] == "comp_cumcm"

    reference = build_reference_docx(tmp_path, language="zh", template_id="comp_cumcm")
    document = Document(reference)
    assert document.styles["Normal"].font.name == "Times New Roman"
    assert document.styles["Heading 1"].font.name == "Arial"
    with zipfile.ZipFile(reference) as archive:
        assert not any(name.startswith("word/fonts/") for name in archive.namelist())


def test_markdown_preflight_blocks_missing_images_and_heading_jumps(tmp_path: Path) -> None:
    _markdown(tmp_path, image=False)
    source = tmp_path / "paper" / "main.md"
    source.write_text(source.read_text(encoding="utf-8") + "\n#### 跳级标题\n", encoding="utf-8")
    profile = inspect_markdown(tmp_path, language="zh", template_id="comp_cumcm")
    codes = {item["code"] for item in blocking_issues(profile)}
    assert {"missing_image", "heading_level_jump"} <= codes


def test_exported_docx_profile_detects_structural_loss(tmp_path: Path) -> None:
    _markdown(tmp_path)
    expected = inspect_markdown(tmp_path, language="zh", template_id="comp_cumcm")
    target = tmp_path / "paper" / "main.docx"
    document = Document()
    document.add_paragraph("只有正文，没有标题、表格或图片。")
    document.save(target)
    exported = inspect_exported_docx(target, expected)
    codes = {item["code"] for item in blocking_issues(exported)}
    assert {"heading_loss", "table_loss", "figure_loss", "missing_style"} <= codes
    write_docx_report(tmp_path, expected, exported)
    assert "状态：失败" in (tmp_path / "DOCX_FORMAT_CHECK_REPORT.md").read_text(encoding="utf-8")


def test_export_docx_roundtrip_with_bundled_pandoc(tmp_path: Path) -> None:
    _markdown(tmp_path, image=False)
    source = tmp_path / "paper" / "main.md"
    source.write_text(
        source.read_text(encoding="utf-8").replace(
            "![结果图](../figures/chart.png)\n\n", ""
        ),
        encoding="utf-8",
    )

    import asyncio

    asyncio.run(export_docx(tmp_path, language="zh", template_id="comp_cumcm"))

    assert (tmp_path / "paper" / "main.docx").stat().st_size > 1000
    report = (tmp_path / "DOCX_FORMAT_CHECK_REPORT.md").read_text(encoding="utf-8")
    assert "状态：通过" in report
    assert "导出后结构复核：已执行" in report
