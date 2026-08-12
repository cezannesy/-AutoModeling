from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from amodeling.services.tools import WorkspaceTools


def _tools(tmp: Path) -> WorkspaceTools:
    return WorkspaceTools(tmp)  # no policy → all tools allowed


@pytest.mark.asyncio
async def test_verify_numbers_existence_and_precision(tmp_path: Path):
    (tmp_path / "figures").mkdir()
    (tmp_path / "figures" / "all_results.json").write_text(
        json.dumps({"models": {"main": {"cost": 73.2, "stations": [20, 29, 32], "note": "total 12.5 亿元"}}}),
        encoding="utf-8",
    )
    t = _tools(tmp_path)
    out = json.loads(await t.call("verify_numbers", {"claims": [
        {"id": "a", "value": 73.20, "source": "figures/all_results.json"},   # trailing zero → verified
        {"id": "b", "value": 73, "source": "figures/all_results.json"},       # integer ≠ 73.2 → not found
        {"id": "c", "value": 29, "source": "figures/all_results.json:$.models.main.stations"},  # scoped verified
        {"id": "d", "value": 999, "source": "figures/all_results.json"},      # absent
        {"id": "e", "value": 1, "source": "figures/missing.json"},            # path missing
        {"id": "f", "value": "12.5", "source": "figures/all_results.json"},   # string numeric in note
    ]}))
    got = {r["id"]: r["status"] for r in out["results"]}
    assert got == {
        "a": "verified", "b": "value_not_found", "c": "verified",
        "d": "value_not_found", "e": "path_missing", "f": "verified",
    }
    assert out["summary"]["verified"] == 3


@pytest.mark.asyncio
async def test_verify_numbers_decimal_rounding_is_allowed_but_integers_strict(tmp_path: Path):
    (tmp_path / "r.json").write_text(json.dumps({"v": 73.198}), encoding="utf-8")
    t = _tools(tmp_path)
    out = json.loads(await t.call("verify_numbers", {"claims": [
        {"id": "round", "value": 73.2, "source": "r.json"},   # paper rounded 73.198→73.2 (1dp) → verified
        {"id": "int", "value": 73, "source": "r.json"},        # integer must be exact → not found
    ]}))
    got = {r["id"]: r["status"] for r in out["results"]}
    assert got == {"round": "verified", "int": "value_not_found"}


@pytest.mark.asyncio
async def test_solve_optimization_milp(tmp_path: Path):
    t = _tools(tmp_path)
    # maximize 3x+2y s.t. x+y<=4, 0<=x<=2, y>=0 → x=2,y=2,obj=10
    out = json.loads(await t.call("solve_optimization", {
        "sense": "maximize",
        "objective": [3, 2],
        "variables": [{"name": "x", "low": 0, "high": 2}, {"name": "y", "low": 0}],
        "constraints": [{"coeffs": [1, 1], "op": "<=", "rhs": 4}],
    }))
    assert out["optimal"] and abs(out["objective_value"] - 10.0) < 1e-6
    assert abs(out["solution"]["x"] - 2.0) < 1e-6 and abs(out["solution"]["y"] - 2.0) < 1e-6

    # binary knapsack: max 60a+100b+120c s.t. 10a+20b+30c<=50 → b,c → 220
    out2 = json.loads(await t.call("solve_optimization", {
        "sense": "maximize",
        "objective": [60, 100, 120],
        "variables": [{"type": "binary"}, {"type": "binary"}, {"type": "binary"}],
        "constraints": [{"coeffs": [10, 20, 30], "op": "<=", "rhs": 50}],
    }))
    assert out2["optimal"] and abs(out2["objective_value"] - 220.0) < 1e-6


@pytest.mark.asyncio
async def test_solve_optimization_rejects_mismatched_constraint(tmp_path: Path):
    t = _tools(tmp_path)
    out = json.loads(await t.call("solve_optimization", {
        "objective": [1, 1],
        "constraints": [{"coeffs": [1], "op": "<=", "rhs": 3}],  # wrong width
    }))
    # domain error surfaces as recoverable tool error, not a crash
    assert "error" in out and out.get("code") == "recoverable_tool_error"


@pytest.mark.asyncio
async def test_solve_symbolic_ops(tmp_path: Path):
    t = _tools(tmp_path)
    d = json.loads(await t.call("solve_symbolic", {"operation": "diff", "expression": "x**2", "symbol": "x"}))
    assert d["result"] == "2*x"
    s = json.loads(await t.call("solve_symbolic", {"operation": "solve", "expression": "x**2 - 1", "symbol": "x"}))
    assert set(int(v) for v in eval(s["result"])) == {-1, 1}
    i = json.loads(await t.call("solve_symbolic", {"operation": "integrate", "expression": "2*x", "symbol": "x"}))
    assert i["result"].replace(" ", "") == "x**2"


@pytest.mark.asyncio
async def test_new_tools_are_exposed_in_registry_and_schema(tmp_path: Path):
    t = _tools(tmp_path)
    for name in ("verify_numbers", "solve_optimization", "solve_symbolic", "check_latex"):
        assert name in t.registry, f"{name} missing from registry"
    schema_names = {s["function"]["name"] for s in t.schemas()}
    assert {"verify_numbers", "solve_optimization", "solve_symbolic", "check_latex"} <= schema_names
