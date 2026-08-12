from __future__ import annotations

import json
from pathlib import Path

import fitz
import pytest

from amodeling.services.deterministic import _inject_page_classification
from amodeling.services.document_quota import build_document_quota_report


def _workspace(root: Path, main_pages: int, appendix_pages: int = 2) -> dict:
    paper = root / "paper"
    figures = root / "figures"
    paper.mkdir()
    figures.mkdir()
    figure_blocks: list[str] = []
    manifest: list[dict] = []
    references: list[str] = []
    for index in range(1, 6):
        (figures / f"data-{index}.png").write_bytes(b"figure")
        (figures / f"data-{index}.pdf").write_bytes(b"same-logical-figure")
        label = f"fig:data-{index}"
        references.append(f"\\ref{{{label}}}")
        figure_blocks.append(
            "\\begin{figure}\\includegraphics{../figures/data-"
            f"{index}.png}}\\caption{{Data figure {index}}}\\label{{{label}}}\\end{{figure}}"
        )
        manifest.append(
            {
                "figure_id": f"data-{index}",
                "kind": "data",
                "files": [f"figures/data-{index}.png", f"figures/data-{index}.pdf"],
                "labels": [label],
                "source_json_paths": [f"$.plot_data.datasets[{index - 1}]"],
            }
        )
    (figures / "flow.svg").write_text("<svg/>", encoding="utf-8")
    (figures / "flow.drawio").write_text("<mxfile/>", encoding="utf-8")
    references.append("\\ref{fig:flow}")
    figure_blocks.append(
        "\\begin{figure}\\includegraphics{../figures/flow.svg}"
        "\\caption{Flow}\\label{fig:flow}\\end{figure}"
    )
    manifest.append(
        {
            "figure_id": "flow",
            "kind": "flow",
            "files": ["figures/flow.svg"],
            "labels": ["fig:flow"],
            "editable_source": "figures/flow.drawio",
            "source_json_paths": [],
        }
    )
    tables = []
    for index in range(1, 6):
        references.append(f"\\ref{{tab:data-{index}}}")
        tables.append(
            "\\begin{table}\\caption{Data table "
            f"{index}}}\\label{{tab:data-{index}}}"
            "\\begin{tabular}{cc}Value (unit)&Result\\\\1&2\\\\"
            "\\end{tabular}\\par Source: all_results.json\\end{table}"
        )
    tex = (
        "\\documentclass{article}\n\\usepackage{graphicx}\n\\begin{document}\n"
        + " ".join(references)
        + "\n"
        + "\n".join(figure_blocks)
        + "\n"
        + "\n".join(tables)
        + "\n\\appendix\nAppendix material\n\\end{document}\n"
    )
    (paper / "main.tex").write_text(tex, encoding="utf-8")
    (figures / "manifest.json").write_text(
        json.dumps({"schema_version": 1, "figures": manifest}, indent=2),
        encoding="utf-8",
    )
    document = fitz.open()
    for _ in range(main_pages):
        page = document.new_page()
        page.insert_text((72, 72), "MASPAGE:MAIN")
    for _ in range(appendix_pages):
        page = document.new_page()
        page.insert_text((72, 72), "MASPAGE:APPENDIX")
    document.save(paper / "main.pdf")
    document.close()
    return {
        "document_contract_version": 2,
        "main_matter_min_pages": 15,
        "main_matter_max_pages": 20,
        "appendix_excluded_from_page_limit": True,
        "min_figures": 5,
        "min_tables": 5,
    }


@pytest.mark.parametrize(
    ("pages", "valid"),
    [(14, False), (15, True), (20, True), (21, False)],
)
def test_exact_main_matter_page_contract_excludes_appendix(
    tmp_path: Path, pages: int, valid: bool
) -> None:
    params = _workspace(tmp_path, pages, appendix_pages=7)

    report = build_document_quota_report(tmp_path, params, require_pdf=True)

    assert report.main_matter_pages == pages
    assert report.appendix_pages == 7
    assert report.physical_pages == pages + 7
    assert report.valid is valid
    assert report.valid_data_figures == 5
    assert report.valid_tables == 5
    assert report.editable_flow_figures == 1


def test_figures_counted_when_manifest_labels_are_caption_text(tmp_path: Path) -> None:
    """Regression: manifest `labels` hold caption/legend text (图1, axis names),
    NOT the LaTeX \\label{fig:...} keys — figures are generated before the paper
    is written, so the manifest cannot know the writer's eventual label keys. The
    gate must join manifest→LaTeX by the \\includegraphics FILENAME, not by label
    text. Before the fix this reported 0 figures and stalled compilation forever."""
    params = _workspace(tmp_path, main_pages=16, appendix_pages=2)
    manifest_path = tmp_path / "figures" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for item in manifest["figures"]:
        # Overwrite labels with realistic Chinese caption text that shares NOTHING
        # with the LaTeX label keys. Filenames (in `files`) stay aligned.
        item["labels"] = ["图X", "候选方案编号", "总建设费用（亿元）"]
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    report = build_document_quota_report(tmp_path, params, require_pdf=True)

    assert report.valid_data_figures == 5
    assert report.editable_flow_figures == 1
    assert report.valid is True


def test_page_classification_injection_is_idempotent(tmp_path: Path) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()
    main = paper / "main.tex"
    main.write_text(
        "\\documentclass{article}\n\\begin{document}\nBody\n\\appendix\nA\n\\end{document}",
        encoding="utf-8",
    )

    _inject_page_classification(paper)
    first = main.read_text(encoding="utf-8")
    _inject_page_classification(paper)
    second = main.read_text(encoding="utf-8")

    assert first == second
    assert first.count("MAS_PAGE_CLASSIFICATION_V1") == 1
    assert first.count(r"\gdef\maspagetype{APPENDIX}") == 1
