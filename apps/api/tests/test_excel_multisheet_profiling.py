"""Excel profiling must see every sheet, not just the first.

`pd.read_excel(path)` without `sheet_name` returns ONLY the first sheet, silently and
without warning. Our own dataset tools did exactly that, so a workbook holding
train/test/labels on separate sheets profiled as its first sheet alone: the tool
reported 100 rows for a 600-row file and never mentioned that other sheets existed.
The Agent then modelled a sixth of the data believing it had all of it — and the
row-count assertions comp-code is told to write would have been checked against that
same wrong baseline.
"""

from __future__ import annotations

import inspect
import json

import pandas as pd
import pytest

import amodeling.services.tools as tools_module


def _dataset_tools():
    for _, obj in inspect.getmembers(tools_module):
        if inspect.isclass(obj) and hasattr(obj, "_profile_dataset_sync"):
            return obj
    raise AssertionError("dataset tool class not found")


@pytest.fixture
def workbook(tmp_path):
    path = tmp_path / "multi.xlsx"
    with pd.ExcelWriter(path) as writer:
        pd.DataFrame({"a": range(100)}).to_excel(writer, sheet_name="train", index=False)
        pd.DataFrame({"a": range(200)}).to_excel(writer, sheet_name="test", index=False)
        pd.DataFrame({"a": range(300), "label": range(300)}).to_excel(
            writer, sheet_name="labels", index=False
        )
    return path


def test_profile_counts_every_sheet(workbook) -> None:
    profile = json.loads(_dataset_tools()._profile_dataset_sync(workbook))
    assert profile["rows"] == 600, "row count must cover all sheets, not just the first"
    assert profile["n_sheets"] == 3


def test_profile_exposes_the_per_sheet_breakdown(workbook) -> None:
    """A total alone still reads like a flat table; the breakdown is what reveals
    that labels live on a third sheet the model has to go and use."""
    profile = json.loads(_dataset_tools()._profile_dataset_sync(workbook))
    census = {item["sheet"]: item for item in profile["sheets"]}
    assert census["train"]["rows"] == 100
    assert census["test"]["rows"] == 200
    assert census["labels"]["rows"] == 300
    assert census["labels"]["columns"] == ["a", "label"]


def test_queries_can_target_a_single_sheet(workbook) -> None:
    rows = json.loads(
        _dataset_tools()._query_dataset_sync(
            workbook,
            "SELECT __sheet, COUNT(*) AS n FROM dataset GROUP BY __sheet ORDER BY __sheet",
            10,
        )
    )
    assert {item["__sheet"]: item["n"] for item in rows} == {
        "labels": 300, "test": 200, "train": 100,
    }


def test_single_sheet_workbooks_are_unchanged(tmp_path) -> None:
    path = tmp_path / "one.xlsx"
    pd.DataFrame({"a": range(42)}).to_excel(path, index=False)
    profile = json.loads(_dataset_tools()._profile_dataset_sync(path))
    assert profile["rows"] == 42
    assert profile["n_sheets"] == 1


def test_non_excel_inputs_carry_no_sheet_fields(tmp_path) -> None:
    path = tmp_path / "x.csv"
    path.write_text("a,b\n1,2\n3,4\n", encoding="utf-8")
    profile = json.loads(_dataset_tools()._profile_dataset_sync(path))
    assert profile["rows"] == 2
    assert "sheets" not in profile
    assert "n_sheets" not in profile


def test_empty_sheets_do_not_break_profiling(tmp_path) -> None:
    path = tmp_path / "with_empty.xlsx"
    with pd.ExcelWriter(path) as writer:
        pd.DataFrame({"a": range(5)}).to_excel(writer, sheet_name="data", index=False)
        pd.DataFrame().to_excel(writer, sheet_name="blank", index=False)
    profile = json.loads(_dataset_tools()._profile_dataset_sync(path))
    assert profile["rows"] == 5
