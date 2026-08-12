from __future__ import annotations

import json
import re
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt


PROFILE_PATH = Path("paper/DOCX_FORMAT_PROFILE.json")
REFERENCE_PATH = Path("paper/.mas/reference.docx")

_IMAGE_RE = re.compile(r"!\[([^]]*)]\(([^)\s]+)(?:\s+['\"][^'\"]*['\"])?\)")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.M)
_CITATION_RE = re.compile(r"(?:\[@[^]]+]|\\cite\w*\{[^}]+})")
_PIPE_DIVIDER_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")


@dataclass(frozen=True)
class MarkdownDocxProfile:
    source: str
    language: str
    template_id: str
    characters: int
    headings: int
    heading_levels: list[int]
    figures: int
    tables: int
    equations: int
    citations: int
    code_blocks: int
    image_paths: list[str]
    issues: list[dict[str, str]]


@dataclass(frozen=True)
class ExportedDocxProfile:
    path: str
    paragraphs: int
    headings: int
    tables: int
    inline_shapes: int
    sections: int
    headers: int
    footers: int
    embedded_fonts: int
    styles: dict[str, dict[str, str | None]]
    issues: list[dict[str, str]]


def _issue(severity: str, code: str, message: str) -> dict[str, str]:
    return {"severity": severity, "code": code, "message": message}


def _safe_image_path(workspace: Path, source: Path, raw: str) -> Path | None:
    value = raw.strip().strip("<>").split("#", 1)[0]
    if not value or re.match(r"^[a-z][a-z0-9+.-]*://", value, re.I):
        return None
    candidate = (source.parent / value).resolve()
    root = workspace.resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def inspect_markdown(
    workspace: Path,
    *,
    language: str,
    template_id: str,
) -> MarkdownDocxProfile:
    source = workspace / "paper" / "main.md"
    if not source.is_file():
        raise RuntimeError("缺少 paper/main.md")
    text = source.read_text(encoding="utf-8", errors="replace")
    headings = _HEADING_RE.findall(text)
    levels = [len(marker) for marker, _ in headings]
    issues: list[dict[str, str]] = []
    if len(text) < 8000:
        issues.append(_issue("warning", "short_body", "正文长度低于 8000 字符，需人工确认内容完整性"))
    lower = text.lower()
    if not any(marker in lower for marker in ("参考文献", "references")):
        issues.append(_issue("error", "missing_references", "缺少参考文献章节"))
    if not headings:
        issues.append(_issue("error", "missing_headings", "正文没有可映射到 Word 样式的 Markdown 标题"))
    for previous, current in zip(levels, levels[1:]):
        if current > previous + 1:
            issues.append(
                _issue("error", "heading_level_jump", f"标题层级从 H{previous} 跳到 H{current}")
            )

    images = _IMAGE_RE.findall(text)
    image_paths: list[str] = []
    for alt, raw in images:
        image_paths.append(raw)
        candidate = _safe_image_path(workspace, source, raw)
        if candidate is None:
            issues.append(_issue("error", "unsafe_image_path", f"图片路径不可访问或越出项目：{raw}"))
        elif not candidate.is_file():
            issues.append(_issue("error", "missing_image", f"缺少图片：{raw}"))
        if not alt.strip():
            issues.append(_issue("warning", "missing_image_alt", f"图片缺少替代文字：{raw}"))

    lines = text.splitlines()
    table_count = sum(1 for line in lines if _PIPE_DIVIDER_RE.match(line))
    equation_count = len(re.findall(r"\$\$.*?\$\$|\\\[.*?\\\]", text, re.S))
    profile = MarkdownDocxProfile(
        source="paper/main.md",
        language=language,
        template_id=template_id,
        characters=len(text),
        headings=len(headings),
        heading_levels=levels,
        figures=len(images),
        tables=table_count,
        equations=equation_count,
        citations=len(_CITATION_RE.findall(text)),
        code_blocks=len(re.findall(r"^```", text, re.M)) // 2,
        image_paths=image_paths,
        issues=issues,
    )
    target = workspace / PROFILE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(asdict(profile), ensure_ascii=False, indent=2), encoding="utf-8")
    return profile


def _set_style_font(style: Any, *, western: str, east_asia: str, size: float, bold: bool = False) -> None:
    style.font.name = western
    style.font.size = Pt(size)
    style.font.bold = bold
    style._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), east_asia)


def _add_page_number(paragraph: Any) -> None:
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = paragraph.add_run()
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instruction = OxmlElement("w:instrText")
    instruction.set(qn("xml:space"), "preserve")
    instruction.text = " PAGE "
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._r.extend((begin, instruction, end))


def build_reference_docx(
    workspace: Path,
    *,
    language: str,
    template_id: str,
) -> Path:
    target = workspace / REFERENCE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    document = Document()
    document.core_properties.title = "AModeling competition paper reference"
    document.core_properties.subject = template_id
    document.core_properties.comments = "System fonts are referenced but never embedded."
    section = document.sections[0]
    section.start_type = WD_SECTION.NEW_PAGE
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    section.top_margin = Cm(2.5)
    section.bottom_margin = Cm(2.5)
    section.left_margin = Cm(2.6)
    section.right_margin = Cm(2.6)
    _add_page_number(section.footer.paragraphs[0])

    chinese = language.lower() == "zh"
    normal = document.styles["Normal"]
    _set_style_font(
        normal,
        western="Times New Roman",
        east_asia="SimSun" if chinese else "Times New Roman",
        size=10.5,
    )
    normal.paragraph_format.line_spacing = 1.25
    normal.paragraph_format.space_after = Pt(3)
    _set_style_font(
        document.styles["Title"],
        western="Arial" if not chinese else "Microsoft YaHei",
        east_asia="Microsoft YaHei",
        size=18,
        bold=True,
    )
    for index, size in ((1, 15), (2, 13), (3, 11)):
        style = document.styles[f"Heading {index}"]
        _set_style_font(
            style,
            western="Arial",
            east_asia="Microsoft YaHei" if chinese else "Arial",
            size=size,
            bold=True,
        )
        style.paragraph_format.keep_with_next = True
        style.paragraph_format.space_before = Pt(8)
        style.paragraph_format.space_after = Pt(4)
    for style_name in ("Caption", "Intense Quote"):
        if style_name in document.styles:
            _set_style_font(
                document.styles[style_name],
                western="Times New Roman",
                east_asia="SimSun" if chinese else "Times New Roman",
                size=9,
            )
    if "Source Code" not in document.styles:
        code_style = document.styles.add_style("Source Code", WD_STYLE_TYPE.PARAGRAPH)
        _set_style_font(code_style, western="Consolas", east_asia="Consolas", size=8.5)
        code_style.paragraph_format.keep_together = True
    document.add_paragraph("AModeling reference style", style="Title")
    document.add_paragraph("This paragraph is removed by Pandoc and only defines document styles.")
    document.save(target)
    return target


def inspect_exported_docx(
    target: Path,
    expected: MarkdownDocxProfile,
) -> ExportedDocxProfile:
    issues: list[dict[str, str]] = []
    try:
        document = Document(target)
    except Exception as exc:
        raise RuntimeError(f"DOCX 结构损坏：{exc}") from exc
    headings = [
        paragraph
        for paragraph in document.paragraphs
        if paragraph.style and paragraph.style.name.startswith("Heading ")
    ]
    if len(headings) < expected.headings:
        issues.append(
            _issue(
                "error",
                "heading_loss",
                f"导出后标题数 {len(headings)} 少于 Markdown 标题数 {expected.headings}",
            )
        )
    if len(document.tables) < expected.tables:
        issues.append(
            _issue(
                "error",
                "table_loss",
                f"导出后表格数 {len(document.tables)} 少于 Markdown 表格数 {expected.tables}",
            )
        )
    if len(document.inline_shapes) < expected.figures:
        issues.append(
            _issue(
                "error",
                "figure_loss",
                f"导出后内嵌图片数 {len(document.inline_shapes)} 少于 Markdown 图片数 {expected.figures}",
            )
        )
    if not document.paragraphs:
        issues.append(_issue("error", "empty_document", "导出的 DOCX 没有正文段落"))

    styles: dict[str, dict[str, str | None]] = {}
    for name in ("Normal", "Title", "Heading 1", "Heading 2", "Heading 3", "Source Code"):
        if name not in document.styles:
            issues.append(_issue("error", "missing_style", f"导出后缺少样式：{name}"))
            continue
        style = document.styles[name]
        rfonts = style._element.rPr.rFonts if style._element.rPr is not None else None
        styles[name] = {
            "western": style.font.name,
            "east_asia": rfonts.get(qn("w:eastAsia")) if rfonts is not None else None,
        }
    with zipfile.ZipFile(target) as archive:
        embedded_fonts = sum(
            1 for name in archive.namelist() if name.lower().startswith("word/fonts/")
        )
    if embedded_fonts:
        issues.append(_issue("error", "embedded_font", "DOCX 包含嵌入字体，不符合字体资产策略"))

    return ExportedDocxProfile(
        path="paper/main.docx",
        paragraphs=len(document.paragraphs),
        headings=len(headings),
        tables=len(document.tables),
        inline_shapes=len(document.inline_shapes),
        sections=len(document.sections),
        headers=sum(1 for section in document.sections if section.header.paragraphs),
        footers=sum(1 for section in document.sections if section.footer.paragraphs),
        embedded_fonts=embedded_fonts,
        styles=styles,
        issues=issues,
    )


def write_docx_report(
    workspace: Path,
    markdown: MarkdownDocxProfile,
    exported: ExportedDocxProfile | None = None,
) -> None:
    issues = [*markdown.issues, *(exported.issues if exported else [])]
    lines = [
        "# Word 格式与结构检查",
        "",
        f"- 状态：{'失败' if any(item['severity'] == 'error' for item in issues) else '通过'}",
        f"- 模板：{markdown.template_id}",
        f"- 语言：{markdown.language}",
        f"- Markdown：{markdown.characters} 字符，{markdown.headings} 个标题，{markdown.figures} 幅图片，{markdown.tables} 个表格",
        "- 字体：系统字体优先；中文正文 SimSun，中文标题 Microsoft YaHei，英文正文 Times New Roman，英文无衬线 Arial，代码 Consolas",
        "- 字体嵌入：禁止",
    ]
    if exported:
        lines.extend(
            [
                f"- DOCX：{exported.paragraphs} 个段落，{exported.headings} 个标题，{exported.inline_shapes} 幅图片，{exported.tables} 个表格，{exported.sections} 个节",
                "- 导出后结构复核：已执行",
                "- 页面渲染复核：未执行（离线首版不内置 LibreOffice，无法承诺分页像素一致性）",
            ]
        )
    lines.extend(["", "## 问题", ""])
    if issues:
        lines.extend(
            f"- [{item['severity'].upper()}] `{item['code']}`：{item['message']}" for item in issues
        )
    else:
        lines.append("- 无阻断问题")
    (workspace / "DOCX_FORMAT_CHECK_REPORT.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


def blocking_issues(profile: MarkdownDocxProfile | ExportedDocxProfile) -> list[dict[str, str]]:
    return [item for item in profile.issues if item["severity"] == "error"]
