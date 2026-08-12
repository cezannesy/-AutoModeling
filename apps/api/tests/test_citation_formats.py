from __future__ import annotations

from pathlib import Path

import pytest

from amodeling.database import db, now
from amodeling.services.citations import (
    CitationVerificationRequired,
    _cited_keys,
    collect_citation_entries,
    verify_citations,
)
from amodeling.services.deterministic import run_deterministic
from amodeling.services.quality import _citation_delivery_gate


def test_pandoc_markdown_citations_are_discovered(tmp_path: Path) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.md").write_text(
        "Evidence [@smith2024, pp. 4-5] and combined results [@li2023; @doe2022].\n",
        encoding="utf-8",
    )

    assert _cited_keys(tmp_path) == {"smith2024", "li2023", "doe2022"}


def test_latex_extended_commands_bibitems_and_bibtex_are_discovered(
    tmp_path: Path,
) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        "\n".join(
            [
                r"Evidence \autocite{auto2024}, \parencite{paren2023},",
                r"\textcite{text2022}, \footcite{foot2021}, and \smartcite{smart2020}.",
                r"\begin{thebibliography}{9}",
                r"\bibitem[Manual]{manual2019} Smith, J. Manual reference title. Journal, 2019.",
                r"\end{thebibliography}",
            ]
        ),
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{library2018, title={Library-only reference}, author={Doe, Jane}, year={2018}}\n",
        encoding="utf-8",
    )

    assert _cited_keys(tmp_path) == {
        "auto2024",
        "paren2023",
        "text2022",
        "foot2021",
        "smart2020",
        "manual2019",
        "library2018",
    }


def test_plaintext_chinese_and_english_reference_sections_are_discovered(
    tmp_path: Path,
) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.md").write_text(
        """# 参考文献

[1] 张三, 李四. 农作物优化模型研究[J]. 系统工程学报, 2024, 39(2): 10-20.
[2] Smith, J. A reproducible optimization study. Operations Research, 2023, 71(4): 1-9. https://doi.org/10.1234/example.2023.1
""",
        encoding="utf-8",
    )

    entries = collect_citation_entries(tmp_path)
    assert len(entries) == 2
    assert any(key.startswith("plaintext:") for key in entries)
    assert "doi:10.1234/example.2023.1" in entries
    assert {entry["kind"] for entry in entries.values()} == {"plaintext"}


def test_compile_diagnostics_do_not_create_phantom_citation_records(tmp_path: Path) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        r"\begin{thebibliography}{9}\bibitem{real} Doe. A real source. Journal, 2024. DOI: 10.1234/real.1.\end{thebibliography}",
        encoding="utf-8",
    )
    (paper / "COMPILE_REPORT.md").write_text(
        "main.tex: Missing $ inserted. DOI: 10.1007/978-1-4757-3762-2_6.",
        encoding="utf-8",
    )

    entries = collect_citation_entries(tmp_path)

    assert set(entries) == {"real"}
    assert entries["real"]["doi"] == "10.1234/real.1"


def test_escaped_latex_doi_is_collected_once_with_its_full_value(tmp_path: Path) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        r"\begin{thebibliography}{9}\bibitem{source} Doe. Source title. Press, 2003. DOI: 10.1007/978-1-4757-3762-2\_6.\end{thebibliography}",
        encoding="utf-8",
    )

    entries = collect_citation_entries(tmp_path)

    assert set(entries) == {"source"}
    assert entries["source"]["doi"] == "10.1007/978-1-4757-3762-2_6"


@pytest.mark.asyncio
async def test_plaintext_references_create_unverified_ledger_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    paper = workspace / "paper"
    paper.mkdir(parents=True)
    (paper / "main.md").write_text(
        "# References\n\n1. Smith, J. An unverifiable study. Example Journal, 2024, 1(1): 1-9.\n",
        encoding="utf-8",
    )
    timestamp = now()
    db.execute(
        """INSERT INTO workflows(id,template,title,params,status,workspace_dir,
           enable_checkpoints,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
        ("citation-ledger", "comp_cumcm", "citation", "{}", "pending", str(workspace), 0, timestamp, timestamp),
    )

    async def no_match(_entry):
        return [], 1

    monkeypatch.setattr("amodeling.services.citations._provider_results", no_match)
    result = await verify_citations("citation-ledger", workspace)

    assert len(result["records"]) == 1
    assert len(result["unresolved"]) == 1
    record = db.one(
        "SELECT * FROM citation_records WHERE workflow_id=?", ("citation-ledger",)
    )
    assert record and record["status"] == "unverified"
    assert '"kind": "plaintext"' in record["evidence"]


def test_plaintext_reference_section_cannot_bypass_delivery_gate(tmp_path: Path) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.md").write_text(
        "# References\n\n1. Smith, J. A listed paper. Example Journal, 2024, 3(2): 10-20.\n",
        encoding="utf-8",
    )
    findings = []

    _citation_delivery_gate(tmp_path, "strict", findings)

    assert any(item.level == "error" for item in findings)
    assert "尚未验证" in findings[0].message


def test_empty_reference_section_is_treated_as_no_citations(tmp_path: Path) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.md").write_text("# References\n\nNone.\n", encoding="utf-8")
    findings = []

    _citation_delivery_gate(tmp_path, "strict", findings)

    assert findings == []
    report = (tmp_path / "CITATION_VERIFICATION_REPORT.md").read_text(encoding="utf-8")
    assert "Cited records: 0" in report
    assert "no citation or bibliography entries detected" in report


@pytest.mark.asyncio
async def test_docx_export_runs_the_same_citation_gate_as_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unresolved(_workflow_id: str, _workspace: Path):
        return {
            "unresolved": [{"citation_key": "missing"}],
            "unavailable": False,
        }

    monkeypatch.setattr("amodeling.services.citations.verify_citations", unresolved)
    workflow = {"id": "wf", "workspace_dir": str(tmp_path), "params": {}}
    step = {"skill_name": "docx-export"}
    with pytest.raises(CitationVerificationRequired):
        await run_deterministic(workflow, step)

    exported: list[Path] = []

    async def verified(_workflow_id: str, _workspace: Path):
        return {"unresolved": [], "unavailable": False}

    async def fake_export(workspace: Path, **_kwargs):
        exported.append(workspace)

    monkeypatch.setattr("amodeling.services.citations.verify_citations", verified)
    monkeypatch.setattr("amodeling.services.deterministic.export_docx", fake_export)
    assert await run_deterministic(workflow, step) is True
    assert exported == [tmp_path]
