"""Every declared result constraint must carry a verdict.

Live failure: MODELING_REPORT.md declared "模量 应在输入材料 Reuss–Voigt 宽包络内",
q1.py computed Q_Reuss_MPa=18433 and Q_Voigt_MPa=26758, and reported E_t_GPa=33.19 —
24% ABOVE its own Voigt upper bound, which the mixture-law theorem forbids. Nothing
compared them. audits held {finite_json, subproblems_complete, method_claims}: three
formal checks and no physical one. The constraint was written, the bounds were
computed, and the comparison never happened.

The gate cannot judge the physics — rows are free prose and every problem differs. It
requires that each declared row was evaluated and its verdict recorded, which is the
step that was missing.
"""

from __future__ import annotations

import pytest

from amodeling.services.quality import _constraint_rows, _constraint_verdicts_check

_REPORT = """## 9. 结果约束清单

| 输出量 | 档位 | 约束 | 单位 | 越界处理预案 |
|---|---|---|---|---|
| 模量 | magnitude | 应在 Reuss–Voigt 包络内 | GPa | 跳 A4 |
| 等效 CTE | hard | 有限值 | K^-1 | 跳 A2 |
| 能量 | hard | U>=0 | mJ | 跳 A1 |

## 10. 预期行为
- 稳态趋于常数
"""


@pytest.fixture
def workspace(tmp_path):
    (tmp_path / "MODELING_REPORT.md").write_text(_REPORT, encoding="utf-8")
    return tmp_path


def _run(workspace, audits):
    findings: list = []
    _constraint_verdicts_check(
        workspace, {"skill_name": "comp-code"}, {"audits": audits}, findings
    )
    return findings


def test_rows_are_parsed_without_header_or_separator(workspace) -> None:
    rows = _constraint_rows(_REPORT)
    assert rows == ["模量", "等效 CTE", "能量"]


def test_missing_constraints_block_is_reported(workspace) -> None:
    """The exact shape of the live failure: formal checks only, no verdicts."""
    findings = _run(
        workspace,
        {"finite_json": True, "subproblems_complete": True, "method_claims": ["M1"]},
    )
    assert len(findings) == 1
    assert "没有 constraints 裁决" in findings[0].message
    assert "3 条" in findings[0].message


def test_partial_coverage_names_the_unjudged_rows(workspace) -> None:
    findings = _run(workspace, {"constraints": {"能量": {"verdict": "pass"}}})
    assert len(findings) == 1
    message = findings[0].message
    assert "模量" in message and "等效 CTE" in message


def test_full_coverage_passes(workspace) -> None:
    assert not _run(
        workspace,
        {
            "constraints": {
                "模量": {"verdict": "pass", "value": 24.1, "bound": [18.4, 26.8]},
                "等效 CTE": {"verdict": "pass", "value": 1.6e-05, "bound": "finite"},
                "能量": {"verdict": "pass", "value": 0.44, "bound": ">=0"},
            }
        },
    )


def test_a_recorded_failure_is_not_allowed_to_ship(workspace) -> None:
    """Recording `fail` and continuing is shipping a known violation."""
    findings = _run(
        workspace,
        {
            "constraints": {
                "模量": {"verdict": "fail", "value": 33.19, "bound": 26.76},
                "等效 CTE": {"verdict": "pass"},
                "能量": {"verdict": "pass"},
            }
        },
    )
    assert any("判为不满足" in item.message and "模量" in item.message for item in findings)


def test_a_list_of_verdicts_is_accepted(workspace) -> None:
    assert not _run(
        workspace,
        {
            "constraints": [
                {"name": "模量", "verdict": "pass"},
                {"name": "等效 CTE", "verdict": "pass"},
                {"name": "能量", "verdict": "pass"},
            ]
        },
    )


def test_problems_without_a_constraint_list_are_silent(tmp_path) -> None:
    """A pure statistics problem legitimately declares no hard constraints."""
    (tmp_path / "MODELING_REPORT.md").write_text(
        "## 9. 结果约束清单\n\n（无硬约束 — 题面未给定边界条件）\n", encoding="utf-8"
    )
    assert not _run(tmp_path, {})


def test_missing_report_is_silent(tmp_path) -> None:
    assert not _run(tmp_path, {})


def test_the_gate_is_registered_as_advisory() -> None:
    from amodeling.services.gate_registry import (
        GATE_REGISTRY, HARD_CHECKS, effective_finding_level,
    )

    definition = GATE_REGISTRY["constraint_verdicts"]
    assert definition.severity == "advisory"
    assert "comp-code" in definition.applies_to
    assert "constraint_verdicts" not in HARD_CHECKS
    assert effective_finding_level("constraint_verdicts", "error") == "warning"
