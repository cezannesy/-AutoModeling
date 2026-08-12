from __future__ import annotations

import json
from pathlib import Path

import pytest

from amodeling.services.tools import WorkspaceTools


@pytest.mark.asyncio
async def test_batch_reads_json_queries_and_artifact_summaries(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("one\ntwo\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("three\nfour\n", encoding="utf-8")
    figures = tmp_path / "figures"
    figures.mkdir()
    (figures / "all_results.json").write_text(
        json.dumps({"prefix": "x" * 7000, "runs": [{"gap": 0.01}], "plot_data": {"values": list(range(80))}}),
        encoding="utf-8",
    )
    tools = WorkspaceTools(tmp_path)

    files = json.loads(
        await tools.call(
            "read_files", {"paths": ["a.md", "b.md"], "max_lines_per_file": 10}
        )
    )
    assert [item["path"] for item in files] == ["a.md", "b.md"]
    assert all(len(item["sha256"]) == 64 for item in files)

    queried = json.loads(
        await tools.call(
            "query_json",
            {"path": "figures/all_results.json", "json_path": "$.plot_data.values", "max_items": 5},
        )
    )
    assert queried["length"] == 80
    assert queried["value"] == [0, 1, 2, 3, 4]
    assert queried["truncated"] is True


@pytest.mark.asyncio
async def test_read_ledger_dedups_unchanged_reads_but_not_after_edit(tmp_path: Path) -> None:
    """Context hygiene: a repeat read of an unchanged file returns a compact
    'unchanged' stub (not the full text), an edit invalidates it, and force=true
    always re-reads. This is the fix for the 31x re-read → context-overflow loop.
    """
    doc = tmp_path / "PROBLEM_ANALYSIS.md"
    doc.write_text("# Title\n" + "\n".join(f"line {i}" for i in range(60)), encoding="utf-8")
    tools = WorkspaceTools(tmp_path)

    first = await tools.call("read_file", {"path": "PROBLEM_ANALYSIS.md", "max_lines": 100})
    assert "line 10" in first and '"unchanged"' not in first  # full content

    second = await tools.call("read_file", {"path": "PROBLEM_ANALYSIS.md", "max_lines": 100})
    payload = json.loads(second)
    assert payload["unchanged"] is True                       # deduped stub
    assert "line 10" not in second                            # NOT re-injected
    assert "force" in payload["note"]                         # escape hatch advertised

    forced = await tools.call("read_file", {"path": "PROBLEM_ANALYSIS.md", "max_lines": 100, "force": True})
    assert "line 10" in forced                                # force re-reads full

    # An edit changes the hash -> next read returns fresh full content (not stub).
    edit = json.loads(await tools.call("write_file", {"path": "PROBLEM_ANALYSIS.md", "content": "# Title\nCHANGED\n"}))
    assert "diff" in edit and "content_hash" in edit          # edit returns a diff receipt
    after_edit = await tools.call("read_file", {"path": "PROBLEM_ANALYSIS.md", "max_lines": 100})
    assert "CHANGED" in after_edit and '"unchanged"' not in after_edit


@pytest.mark.asyncio
async def test_read_files_dedup_marks_unchanged_without_content(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("alpha\nbeta\n", encoding="utf-8")
    tools = WorkspaceTools(tmp_path)
    one = json.loads(await tools.call("read_files", {"paths": ["a.md"]}))
    assert "content" in one[0]
    two = json.loads(await tools.call("read_files", {"paths": ["a.md"]}))
    assert two[0].get("unchanged") is True and "content" not in two[0]

    summary = json.loads(await tools.call("artifact_summary", {"paths": ["a.md"]}))
    assert summary[0]["line_count"] == 2
    assert summary[0]["bytes"] == (tmp_path / "a.md").stat().st_size


@pytest.mark.asyncio
async def test_search_files_supports_explicit_modes_and_latex_auto(tmp_path: Path) -> None:
    text = r"$\kappa = 1$ and $\theta = 2$"
    (tmp_path / "paper.tex").write_text(text, encoding="utf-8")
    tools = WorkspaceTools(tmp_path)

    literal_matches = json.loads(
        await tools.call(
            "search_files", {"pattern": r"\kappa", "glob": "*.tex", "mode": "literal"}
        )
    )
    auto_matches = json.loads(
        await tools.call(
            "search_files", {"pattern": r"\theta", "glob": "*.tex", "mode": "auto"}
        )
    )
    regex_matches = json.loads(
        await tools.call(
            "search_files", {"pattern": r"theta\s*=", "glob": "*.tex", "mode": "regex"}
        )
    )

    expected = [{"path": "paper.tex", "line": 1, "text": text}]
    assert literal_matches == expected
    assert auto_matches == expected
    assert regex_matches == expected


@pytest.mark.asyncio
async def test_search_files_regex_mode_keeps_invalid_regex_visible(tmp_path: Path) -> None:
    (tmp_path / "paper.tex").write_text(r"$\kappa = 1$", encoding="utf-8")
    tools = WorkspaceTools(tmp_path)

    result = json.loads(
        await tools.call("search_files", {"pattern": r"\kappa", "glob": "*.tex", "mode": "regex"})
    )

    assert result["code"] == "recoverable_tool_error"
    assert "bad escape" in result["error"]


@pytest.mark.asyncio
async def test_batch_patch_validates_every_edit_before_writing(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("alpha", encoding="utf-8")
    (tmp_path / "b.md").write_text("beta", encoding="utf-8")
    tools = WorkspaceTools(tmp_path)

    failed = json.loads(
        await tools.call(
            "apply_patch_batch",
            {
                "edits": [
                    {"path": "a.md", "old": "alpha", "new": "changed"},
                    {"path": "b.md", "old": "missing", "new": "changed"},
                ]
            },
        )
    )
    assert "error" in failed
    assert (tmp_path / "a.md").read_text(encoding="utf-8") == "alpha"

    applied = json.loads(
        await tools.call(
            "apply_patch_batch",
            {
                "edits": [
                    {"path": "a.md", "old": "alpha", "new": "one"},
                    {"path": "b.md", "old": "beta", "new": "two"},
                ]
            },
        )
    )
    assert applied["ok"] is True
    assert (tmp_path / "a.md").read_text(encoding="utf-8") == "one"
    assert (tmp_path / "b.md").read_text(encoding="utf-8") == "two"
