"""One broken check must not blind the whole semantic-quality gate.

Live failure: semantic_quality was recorded as failed with a bare
``AttributeError: 'list' object has no attribute 'get'``. figures/manifest.json held a
top-level array, ``machine_value.get("figures")`` raised, and the except clause caught
only OSError/JSONDecodeError — so the exception left run_quality_gate and NOT ONE of
the other checks ran. The paper shipped with zero semantic validation while the
reviewers' physics and consistency findings were left unenforced.
"""

from __future__ import annotations

import json

import pytest

from amodeling.services import quality
from amodeling.services.quality import run_quality_gate


@pytest.fixture
def paper_workspace(tmp_path):
    (tmp_path / "figures").mkdir()
    (tmp_path / "paper").mkdir()
    (tmp_path / "paper" / "main.tex").write_text(
        r"\documentclass{article}\begin{document}x\end{document}", encoding="utf-8"
    )
    return tmp_path


# The live crash was on paper-figure: _figure_health_check parses
# figures/manifest.json and runs only for the three figure skills.
_STEP = {"skill_name": "paper-figure", "output_files": ["figures/"], "run_id": "srun_t"}
_PARAMS = {
    "document_contract_version": 2, "language": "zh",
    "competition": "cumcm", "validation_mode": "strict",
}


def _run(workspace):
    """Return the findings, treating a business-level block as a normal outcome."""
    try:
        return list(run_quality_gate(workspace, _STEP, _PARAMS).findings)
    except RuntimeError:
        report = json.loads(
            (workspace / ".quality" / "paper-figure.json").read_text(encoding="utf-8")
        )
        return report["findings"]


def _checks(findings) -> set[str]:
    return {
        (item["check"] if isinstance(item, dict) else item.check) for item in findings
    }


def test_array_manifest_is_a_finding_not_a_crash(paper_workspace) -> None:
    (paper_workspace / "figures" / "manifest.json").write_text(
        json.dumps([{"figure_id": "f1", "files": ["figures/a.pdf"]}]), encoding="utf-8"
    )
    findings = _run(paper_workspace)  # must not raise AttributeError
    messages = " ".join(
        (item["message"] if isinstance(item, dict) else item.message) for item in findings
    )
    assert "figures/manifest.json 顶层必须是对象" in messages


def test_a_well_formed_manifest_still_parses(paper_workspace) -> None:
    (paper_workspace / "figures" / "manifest.json").write_text(
        json.dumps({"figures": [{"figure_id": "f1", "files": ["figures/a.pdf"]}]}),
        encoding="utf-8",
    )
    findings = _run(paper_workspace)
    messages = " ".join(
        (item["message"] if isinstance(item, dict) else item.message) for item in findings
    )
    assert "顶层必须是对象" not in messages


def test_a_crashing_check_does_not_stop_the_others(paper_workspace, monkeypatch) -> None:
    """Isolation is the structural guarantee: 16 checks must survive 1 defect."""
    def exploding(*args, **kwargs):
        raise AttributeError("'list' object has no attribute 'get'")

    monkeypatch.setattr(quality, "_figure_health_check", exploding)
    findings = _run(paper_workspace)

    # The crash is attributed to the responsible check...
    crash = [
        item for item in findings
        if "自身执行失败" in (item["message"] if isinstance(item, dict) else item.message)
    ]
    assert len(crash) == 1
    assert (crash[0]["check"] if isinstance(crash[0], dict) else crash[0].check) == "figure_health"
    # ...and it is a warning, since a check that crashed proved nothing and must not
    # become an unfixable delivery block.
    assert (crash[0]["level"] if isinstance(crash[0], dict) else crash[0].level) == "warning"
    # ...while other checks still reported.
    assert _checks(findings) - {"figure_health"}, "other checks must still have run"


def test_the_sweep_survives_several_broken_checks(paper_workspace, monkeypatch) -> None:
    def exploding(*args, **kwargs):
        raise TypeError("string indices must be integers")

    for name in ("_clean_prose_check", "_paper_structure_check", "_delivery_audit"):
        monkeypatch.setattr(quality, name, exploding)
    findings = _run(paper_workspace)
    crashed = {
        (item["check"] if isinstance(item, dict) else item.check)
        for item in findings
        if "自身执行失败" in (item["message"] if isinstance(item, dict) else item.message)
    }
    assert crashed == {"clean_prose", "paper_structure", "delivery_audit"}
