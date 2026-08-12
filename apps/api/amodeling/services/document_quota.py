from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


REPORT_JSON = Path("paper/DOCUMENT_QUOTA_REPORT.json")
REPORT_MD = Path("paper/DOCUMENT_QUOTA_REPORT.md")
PAGE_MAIN_MARKER = "MASPAGE:MAIN"
PAGE_APPENDIX_MARKER = "MASPAGE:APPENDIX"


@dataclass(frozen=True)
class DocumentQuotaReport:
    schema_version: int
    source_format: str
    main_matter_pages: int | None
    appendix_pages: int | None
    physical_pages: int | None
    page_count_method: str
    valid_data_figures: int
    valid_tables: int
    editable_flow_figures: int
    required_min_pages: int
    required_max_pages: int
    required_min_figures: int
    required_min_tables: int
    appendix_excluded: bool
    valid: bool
    issues: list[dict[str, Any]]
    figure_evidence: list[dict[str, Any]]
    table_evidence: list[dict[str, Any]]


def _strip_comments(text: str) -> str:
    return re.sub(r"(?m)(?<!\\)%.*$", "", text)


def _expanded_tex(paper: Path) -> str:
    root = paper.resolve()

    def expand(path: Path, stack: tuple[Path, ...]) -> str:
        resolved = path.resolve()
        if resolved in stack or len(stack) >= 32:
            return ""
        try:
            resolved.relative_to(root)
        except ValueError:
            return ""
        if not resolved.is_file():
            return ""
        text = _strip_comments(resolved.read_text(encoding="utf-8", errors="replace"))

        def include(match: re.Match[str]) -> str:
            raw = match.group(1).strip()
            candidate = (resolved.parent / raw).with_suffix(".tex") if not Path(raw).suffix else resolved.parent / raw
            return expand(candidate, (*stack, resolved))

        return re.sub(r"\\(?:input|include)\s*\{([^}]+)\}", include, text)

    return expand(paper / "main.tex", ())


def _main_matter(text: str) -> str:
    boundary = re.search(
        r"\\gdef\s*\\maspagetype\s*\{APPENDIX\}|\\appendix\b|\\begin\s*\{appendices\}|"
        r"^#{1,6}\s*(?:appendix|附录)\b",
        text,
        re.I | re.M,
    )
    return text[: boundary.start()] if boundary else text


def _references(text: str) -> set[str]:
    result: set[str] = set()
    for values in re.findall(r"\\(?:ref|autoref|cref|Cref|eqref)\s*\{([^}]+)\}", text):
        result.update(item.strip() for item in values.split(",") if item.strip())
    return result


def _figure_manifest(workspace: Path) -> list[dict[str, Any]]:
    path = workspace / "figures" / "manifest.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    figures = payload.get("figures") if isinstance(payload, dict) else None
    return [item for item in figures or [] if isinstance(item, dict)]


def _figure_counts(workspace: Path, text: str) -> tuple[int, int, list[dict[str, Any]]]:
    references = _references(text)
    environments = re.findall(r"\\begin\s*\{figure\*?\}(.*?)\\end\s*\{figure\*?\}", text, re.S | re.I)
    # Join manifest figures to the LaTeX body by the \includegraphics FILENAME
    # stem — the only key both sides reliably share. (Figures are generated
    # BEFORE the paper is written, so the manifest can never know the writer's
    # eventual \label{fig:...} keys; requiring manifest `labels` to equal LaTeX
    # label keys made this gate unsatisfiable and stalled compilation. The
    # manifest `labels` field is free caption/legend text and is not a join key.)
    # A figure env counts as body-cited when it carries a \label that is \ref'd.
    cited_graphic_stems: set[str] = set()
    for body in environments:
        labels = re.findall(r"\\label\s*\{([^}]+)\}", body)
        if not any(label in references for label in labels):
            continue
        for item in re.findall(r"\\includegraphics\*?\s*(?:\[[^]]*\])?\s*\{([^}]+)\}", body):
            cited_graphic_stems.add(Path(item.strip()).stem.casefold())

    logical_data: set[str] = set()
    logical_flow: set[str] = set()
    evidence: list[dict[str, Any]] = []
    for item in _figure_manifest(workspace):
        figure_id = str(item.get("figure_id") or item.get("id") or "").strip()
        kind = str(item.get("kind") or item.get("semantic_type") or "data").casefold()
        files = [str(value).replace("\\", "/") for value in item.get("files") or []]
        stems = {Path(value).stem.casefold() for value in files}
        source_paths = [str(value) for value in item.get("source_json_paths") or []]
        cited = bool(stems & cited_graphic_stems)
        existing = [value for value in files if (workspace / value).is_file()]
        entry = {
            "figure_id": figure_id,
            "kind": kind,
            "cited": cited,
            "files": existing,
            "source_json_paths": source_paths,
            "counted": False,
        }
        if figure_id and cited and existing:
            if kind in {"flow", "architecture", "flowchart"}:
                editable = str(item.get("editable_source") or "")
                if editable and (workspace / editable).is_file():
                    logical_flow.add(figure_id)
                    entry["counted"] = True
            elif source_paths:
                logical_data.add(figure_id)
                entry["counted"] = True
        evidence.append(entry)
    return len(logical_data), len(logical_flow), evidence


def _markdown_figure_counts(
    workspace: Path, text: str
) -> tuple[int, int, list[dict[str, Any]]]:
    embedded = {
        Path(value.split("#", 1)[0].strip().strip("<>")).stem.casefold()
        for value in re.findall(r"!\[[^]]*\]\(([^)\s]+)", text)
    }
    logical_data: set[str] = set()
    logical_flow: set[str] = set()
    evidence: list[dict[str, Any]] = []
    for item in _figure_manifest(workspace):
        figure_id = str(item.get("figure_id") or item.get("id") or "").strip()
        kind = str(item.get("kind") or item.get("semantic_type") or "data").casefold()
        files = [str(value).replace("\\", "/") for value in item.get("files") or []]
        source_paths = [str(value) for value in item.get("source_json_paths") or []]
        matching = [
            value
            for value in files
            if Path(value).stem.casefold() in embedded and (workspace / value).is_file()
        ]
        counted = False
        if figure_id and matching:
            if kind in {"flow", "architecture", "flowchart"}:
                editable = str(item.get("editable_source") or "")
                if editable and (workspace / editable).is_file():
                    logical_flow.add(figure_id)
                    counted = True
            elif source_paths:
                logical_data.add(figure_id)
                counted = True
        evidence.append(
            {
                "figure_id": figure_id,
                "kind": kind,
                "files": matching,
                "source_json_paths": source_paths,
                "counted": counted,
            }
        )
    return len(logical_data), len(logical_flow), evidence


def _table_count(text: str) -> tuple[int, list[dict[str, Any]]]:
    references = _references(text)
    environments = re.findall(
        r"\\begin\s*\{(table\*?|longtable)\}(.*?)\\end\s*\{\1\}",
        text,
        re.S | re.I,
    )
    counted: set[str] = set()
    evidence: list[dict[str, Any]] = []
    for _kind, body in environments:
        label_match = re.search(r"\\label\s*\{([^}]+)\}", body)
        caption_match = re.search(r"\\caption(?:\[[^]]*\])?\s*\{([^}]+)\}", body, re.S)
        label = label_match.group(1).strip() if label_match else ""
        caption = re.sub(r"\s+", " ", caption_match.group(1)).strip() if caption_match else ""
        rows = [row for row in re.split(r"\\\\", body) if "&" in row and not re.search(r"\\(?:top|mid|bottom)rule", row)]
        unit = bool(re.search(r"单位|无量纲|unit|not applicable|n/?a", body, re.I))
        source = bool(re.search(r"数据来源|来源|source", body, re.I))
        valid = bool(label and label in references and caption and len(rows) >= 2 and unit and source)
        fingerprint = re.sub(r"\s+", "", body).casefold()
        unique = valid and fingerprint not in counted
        if unique:
            counted.add(fingerprint)
        evidence.append(
            {
                "label": label,
                "caption": caption[:240],
                "data_rows": len(rows),
                "has_unit": unit,
                "has_source": source,
                "referenced": label in references,
                "counted": unique,
            }
        )
    return len(counted), evidence


def _markdown_table_count(text: str) -> tuple[int, list[dict[str, Any]]]:
    lines = text.splitlines()
    evidence: list[dict[str, Any]] = []
    fingerprints: set[str] = set()
    divider = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")
    for index, line in enumerate(lines):
        if not divider.match(line) or index == 0:
            continue
        start = index - 1
        end = index + 1
        while end < len(lines) and "|" in lines[end] and lines[end].strip():
            end += 1
        block = "\n".join(lines[start:end])
        context = "\n".join(lines[max(0, start - 3) : min(len(lines), end + 3)])
        rows = max(0, end - index - 1)
        title = bool(re.search(r"表\s*\d+|table\s*\d+|caption", context, re.I))
        unit = bool(re.search(r"单位|无量纲|unit|not applicable|n/?a", context, re.I))
        source = bool(re.search(r"数据来源|来源|source", context, re.I))
        fingerprint = re.sub(r"\s+", "", block).casefold()
        unique = rows >= 1 and title and unit and source and fingerprint not in fingerprints
        if unique:
            fingerprints.add(fingerprint)
        evidence.append(
            {
                "line": start + 1,
                "data_rows": rows,
                "has_title": title,
                "has_unit": unit,
                "has_source": source,
                "counted": unique,
            }
        )
    return len(fingerprints), evidence


def _docx_page_estimate(path: Path) -> tuple[int, int, int]:
    from docx import Document

    document = Document(path)
    main_units = 0.0
    appendix_units = 0.0
    in_appendix = False
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if re.match(r"^(?:appendix|附录)\b", text, re.I):
            in_appendix = True
        style_name = paragraph.style.name if paragraph.style else ""
        size = float(paragraph.style.font.size.pt) if paragraph.style and paragraph.style.font.size else 10.5
        chars_per_line = max(24.0, 64.0 * 10.5 / max(size, 1.0))
        units = max(1.0, len(text) / chars_per_line)
        if style_name.startswith(("Title", "Heading")):
            units += 1.2
        if in_appendix:
            appendix_units += units
        else:
            main_units += units
    table_units = sum(max(2, len(table.rows)) * 1.2 for table in document.tables)
    shape_units = len(document.inline_shapes) * 10.0
    main_units += table_units + shape_units
    lines_per_page = 42.0
    main_pages = max(1, int((main_units + lines_per_page - 1) // lines_per_page))
    appendix_pages = int((appendix_units + lines_per_page - 1) // lines_per_page) if appendix_units else 0
    return main_pages, appendix_pages, main_pages + appendix_pages


def _pdf_pages(pdf: Path) -> tuple[int, int, int, list[dict[str, Any]]]:
    import fitz

    main = 0
    appendix = 0
    issues: list[dict[str, Any]] = []
    with fitz.open(pdf) as document:
        for page_number, page in enumerate(document, 1):
            text = re.sub(r"\s+", "", page.get_text("text"))
            if PAGE_APPENDIX_MARKER.replace(" ", "") in text:
                appendix += 1
            elif PAGE_MAIN_MARKER.replace(" ", "") in text:
                main += 1
            else:
                issues.append(
                    {
                        "code": "unclassified_pdf_page",
                        "message": f"PDF page {page_number} has no deterministic shipout marker",
                    }
                )
        return main, appendix, document.page_count, issues


def build_document_quota_report(
    workspace: Path,
    params: dict[str, Any],
    *,
    require_pdf: bool,
) -> DocumentQuotaReport:
    paper = workspace / "paper"
    tex = paper / "main.tex"
    markdown = paper / "main.md"
    source_format = "latex" if tex.is_file() else "docx_markdown"
    if source_format == "latex":
        expanded = _main_matter(_expanded_tex(paper))
    else:
        expanded = _main_matter(markdown.read_text(encoding="utf-8", errors="replace") if markdown.is_file() else "")

    if source_format == "latex":
        figures, flows, figure_evidence = _figure_counts(workspace, expanded)
        tables, table_evidence = _table_count(expanded)
    else:
        figures, flows, figure_evidence = _markdown_figure_counts(workspace, expanded)
        tables, table_evidence = _markdown_table_count(expanded)
    min_pages = int(params.get("main_matter_min_pages", 15))
    max_pages = int(params.get("main_matter_max_pages", params.get("max_pages", 20)))
    min_figures = int(params.get("min_figures", 5))
    min_tables = int(params.get("min_tables", 5))
    issues: list[dict[str, Any]] = []
    main_pages: int | None = None
    appendix_pages: int | None = None
    physical_pages: int | None = None
    page_method = "pending_pdf" if source_format == "latex" else "ooxml_estimate_pending"
    pdf = paper / "main.pdf"
    if source_format == "latex" and pdf.is_file():
        main_pages, appendix_pages, physical_pages, page_issues = _pdf_pages(pdf)
        issues.extend(page_issues)
        page_method = "latex_shipout_marker+PyMuPDF"
    elif require_pdf and source_format == "latex":
        issues.append({"code": "missing_pdf", "message": "paper/main.pdf is required"})
    elif source_format == "docx_markdown" and (paper / "main.docx").is_file():
        main_pages, appendix_pages, physical_pages = _docx_page_estimate(paper / "main.docx")
        page_method = "ooxml_layout_estimate"

    if main_pages is not None and not min_pages <= main_pages <= max_pages:
        issues.append(
            {
                "code": "main_matter_page_quota",
                "message": f"Main matter has {main_pages} pages; required range is {min_pages}-{max_pages}",
            }
        )
    if figures < min_figures:
        issues.append(
            {"code": "figure_quota", "message": f"Valid cited data figures: {figures}; required: {min_figures}"}
        )
    if tables < min_tables:
        issues.append(
            {"code": "table_quota", "message": f"Valid cited data tables: {tables}; required: {min_tables}"}
        )
    if flows < 1:
        issues.append(
            {"code": "editable_flow_quota", "message": "At least one cited flow/architecture figure with editable source is required"}
        )

    report = DocumentQuotaReport(
        schema_version=1,
        source_format=source_format,
        main_matter_pages=main_pages,
        appendix_pages=appendix_pages,
        physical_pages=physical_pages,
        page_count_method=page_method,
        valid_data_figures=figures,
        valid_tables=tables,
        editable_flow_figures=flows,
        required_min_pages=min_pages,
        required_max_pages=max_pages,
        required_min_figures=min_figures,
        required_min_tables=min_tables,
        appendix_excluded=bool(params.get("appendix_excluded_from_page_limit", True)),
        valid=not issues,
        issues=issues,
        figure_evidence=figure_evidence,
        table_evidence=table_evidence,
    )
    target = workspace / REPORT_JSON
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(asdict(report), ensure_ascii=False, indent=2), encoding="utf-8")
    (workspace / REPORT_MD).write_text(
        "# Document Quota Report\n\n"
        f"- Valid: {report.valid}\n"
        f"- Main matter pages: {report.main_matter_pages}\n"
        f"- Appendix pages: {report.appendix_pages}\n"
        f"- Physical pages: {report.physical_pages}\n"
        f"- Valid data figures: {report.valid_data_figures}\n"
        f"- Valid tables: {report.valid_tables}\n"
        f"- Editable flow figures: {report.editable_flow_figures}\n\n"
        + "\n".join(f"- [{item['code']}] {item['message']}" for item in issues)
        + "\n",
        encoding="utf-8",
    )
    return report
