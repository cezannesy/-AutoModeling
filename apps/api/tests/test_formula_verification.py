"""Formulas must be proven by degenerate cases, not by results looking plausible.

This is a different layer from the range checks. A dropped term, a flipped sign, a
wrong coordinate origin or a factor-of-1000 unit slip normally leaves the result INSIDE
its plausible range, so no bound test can see it — only a case with a known answer can.

Concretely: one modeling report demanded "同 CTE 同质极限等于该 CTE" and the code never
evaluated it. Hand-recomputing the laminate showed the implementation was in fact
correct (all three degenerate tests passed: homogeneous limit exact, single layer back
to E/(1-v^2), symmetric stack B=0) — but that was luck, not verification. A sign error
would have shipped identically, because the magnitudes stay ordinary.
"""

from __future__ import annotations

from amodeling.services.quality import _formula_verification_check


def _run(data) -> list:
    findings: list = []
    _formula_verification_check(data, findings)
    return findings


_TWO_SUBPROBLEMS = {"models": {"subproblems": {"q1": {}, "q2": {}}}}


def test_absent_formula_checks_are_reported() -> None:
    """The live shape: audits carried only formal booleans."""
    data = dict(_TWO_SUBPROBLEMS)
    data["audits"] = {"finite_json": True, "subproblems_complete": True}
    findings = _run(data)
    assert len(findings) == 1
    assert "缺 formula_checks" in findings[0].message


def test_full_coverage_passes() -> None:
    data = dict(_TWO_SUBPROBLEMS)
    data["audits"] = {
        "formula_checks": {
            "q1": {
                "homogeneous_limit": "pass", "symmetry": "pass",
                "dual_route": {"verdict": "pass", "rel_diff": 0.003},
            },
            "q2": {"homogeneous_limit": "pass", "symmetry": "pass"},
        }
    }
    assert not _run(data)


def test_a_subproblem_without_verification_is_named() -> None:
    data = dict(_TWO_SUBPROBLEMS)
    data["audits"] = {
        "formula_checks": {"q1": {"homogeneous_limit": "pass", "symmetry": "pass"}}
    }
    findings = _run(data)
    assert any("q2" in item.message for item in findings)


def test_a_failed_degenerate_test_is_escalated() -> None:
    """Failing symmetry means a sign or origin error; only the formula may change."""
    data = {"models": {"subproblems": {"q1": {}}}}
    data["audits"] = {
        "formula_checks": {
            "q1": {
                "homogeneous_limit": "pass",
                "symmetry": {"verdict": "fail", "value": 1.2e-3},
            }
        }
    }
    findings = _run(data)
    assert any("q1.symmetry" in item.message for item in findings)
    assert any("只能改公式" in item.message for item in findings)


def test_a_single_token_check_is_called_thin() -> None:
    """One test proves little; symmetry is the one that catches sign errors."""
    data = {"models": {"subproblems": {"q1": {}}}}
    data["audits"] = {"formula_checks": {"q1": {"homogeneous_limit": "pass"}}}
    findings = _run(data)
    thin = [item for item in findings if "单薄" in item.message]
    assert len(thin) == 1
    assert thin[0].level == "warning"


def test_runs_without_subproblems_are_silent() -> None:
    assert not _run({"models": {}})
    assert not _run({})
    assert not _run("not-a-dict")


def test_the_gate_is_registered_as_advisory() -> None:
    from amodeling.services.gate_registry import (
        GATE_REGISTRY, HARD_CHECKS, effective_finding_level,
    )

    definition = GATE_REGISTRY["formula_verification"]
    assert definition.severity == "advisory"
    assert "comp-code" in definition.applies_to
    assert "formula_verification" not in HARD_CHECKS
    assert effective_finding_level("formula_verification", "error") == "warning"
