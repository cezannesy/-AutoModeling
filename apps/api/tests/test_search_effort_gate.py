"""A declared metaheuristic must leave evidence that it actually searched.

Live failure this guards: a problem needing long heuristic search got a few-second
greedy and nothing objected. Skill instructions alone did not change the behaviour,
so the claim in MODELING_REPORT.md is now checked against the result data.
"""

from __future__ import annotations

import json
from pathlib import Path

from amodeling.services.quality import _search_effort_check


def _findings(tmp_path: Path, report: str | None, data: object) -> list[str]:
    if report is not None:
        (tmp_path / "MODELING_REPORT.md").write_text(report, encoding="utf-8")
    collected: list = []
    _search_effort_check(tmp_path, data, collected)
    return [item.check for item in collected]


def test_declared_metaheuristic_without_a_search_trace_is_reported(tmp_path) -> None:
    assert _findings(
        tmp_path,
        "### 求解算法设计\n采用模拟退火求解大规模 VRP,降温系数 0.995。",
        {"models": {"subproblems": {"q1": {"main": {"total_cost": 42.0}}}}},
    ) == ["search_effort_evidence"]


def test_english_declarations_are_caught_too(tmp_path) -> None:
    assert _findings(
        tmp_path, "We solve the assignment with tabu search.", {"models": {}}
    ) == ["search_effort_evidence"]


def test_a_recorded_convergence_trajectory_satisfies_the_check(tmp_path) -> None:
    """A real search records how its objective improved; that is the evidence."""
    assert not _findings(
        tmp_path,
        "采用遗传算法,种群 200,迭代 1e5。",
        {"convergence": {"q1": [[1, 99.0, 0.5], [500, 71.2, 30.4]]}},
    )
    # The trace may be recorded under other conventional keys.
    assert not _findings(
        tmp_path, "采用禁忌搜索。", {"q1": {"iteration_log": [[1, 5.0]]}}
    )


def test_exactly_solved_problems_are_not_asked_for_a_convergence_curve(tmp_path) -> None:
    """No metaheuristic claimed means nothing to prove — this must not false-positive."""
    assert not _findings(
        tmp_path,
        "采用整数规划,PuLP/HiGHS 求解至最优,gap=0。",
        {"models": {"subproblems": {"q1": {"main": {"z": 7}}}}},
    )


def test_missing_or_unreadable_report_is_silent(tmp_path) -> None:
    assert not _findings(tmp_path, None, {"models": {}})
    assert not _findings(tmp_path, "采用模拟退火。", "not-a-dict")


def test_the_gate_is_registered_as_advisory() -> None:
    """Advisory on purpose: the convergence key is a convention, not a schema."""
    from amodeling.services.gate_registry import (
        GATE_REGISTRY,
        HARD_CHECKS,
        effective_finding_level,
    )

    definition = GATE_REGISTRY["search_effort_evidence"]
    assert definition.severity == "advisory"
    assert "comp-code" in definition.applies_to
    assert "search_effort_evidence" not in HARD_CHECKS
    # Advisory findings are downgraded, so a possibly-correct run is never blocked.
    assert effective_finding_level("search_effort_evidence", "error") == "warning"


def test_a_faked_metaheuristic_is_reported_even_when_the_contract_is_incomplete(
    tmp_path,
) -> None:
    """The check runs before the missing-fields bail-out.

    A faked run tends to produce a thin result set, so ordering it after the
    contract-completeness return would hide exactly the case it exists to catch.
    """
    from amodeling.services.quality import _plot_data_contract_check

    (tmp_path / "MODELING_REPORT.md").write_text("采用蚁群算法。", encoding="utf-8")
    (tmp_path / "figures").mkdir()
    # Deliberately missing most PlotDataContract fields.
    (tmp_path / "figures" / "all_results.json").write_text(
        json.dumps({"models": {"subproblems": {"q1": {"main": {"cost": 1.0}}}}}),
        encoding="utf-8",
    )
    collected: list = []
    _plot_data_contract_check(
        tmp_path,
        {"skill_name": "comp-code"},
        {"document_contract_version": 2},
        collected,
    )
    checks = [item.check for item in collected]
    assert "search_effort_evidence" in checks
    assert "plot_data_contract" in checks
