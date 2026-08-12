"""A swapped query_json argument must read as a correctable mistake, not a denial.

Passing the JSON path as `path` reached the policy check and returned
``policy_denied: paper-figure cannot read plot_data``. From that the model concludes it
lacks permission and abandons the read, instead of moving the argument. Observed live:
four consecutive denials in one paper-figure step (plot_data, metrics,
models/subproblems, plot_data/datasets) — every one a path INSIDE
figures/all_results.json, so the step went on without verifying its own numbers.
"""

from __future__ import annotations

import json

import pytest

from amodeling.services.policy import policy_for_step
from amodeling.services.tools import WorkspaceTools


@pytest.fixture
def runtime(tmp_path):
    (tmp_path / "figures").mkdir()
    (tmp_path / "figures" / "all_results.json").write_text(
        json.dumps({"plot_data": {"datasets": [1, 2, 3]}, "metrics": {"rmse": 0.5}}),
        encoding="utf-8",
    )
    return WorkspaceTools(tmp_path, policy_for_step("paper-figure"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "swapped", ["plot_data", "metrics", "models/subproblems", "plot_data/datasets"]
)
async def test_json_path_in_the_path_argument_is_named_as_such(runtime, swapped) -> None:
    with pytest.raises(ValueError) as caught:
        await runtime.query_json({"path": swapped})
    message = str(caught.value)
    assert "json_path" in message, "the fix must name the argument to move it to"
    assert swapped in message
    # Must NOT look like a permission problem; that is what made the model give up.
    assert "policy_denied" not in message


@pytest.mark.asyncio
async def test_correct_usage_is_unaffected(runtime) -> None:
    raw = await runtime.query_json(
        {"path": "figures/all_results.json", "json_path": "plot_data"}
    )
    payload = json.loads(raw)
    assert payload["json_path"] == "plot_data"
    assert payload["type"] == "dict"


@pytest.mark.asyncio
async def test_a_genuine_permission_denial_still_denies(runtime) -> None:
    """The guard must not become a way around the policy.

    paper-figure may not read paper/**, and a .json there must still be refused by
    the policy rather than slipping through the new argument check.
    """
    from amodeling.services.policy import PolicyViolation

    (runtime.workspace / "paper").mkdir()
    (runtime.workspace / "paper" / "secret.json").write_text("{}", encoding="utf-8")
    with pytest.raises(PolicyViolation):
        await runtime.query_json({"path": "paper/secret.json"})


@pytest.mark.asyncio
async def test_a_missing_json_file_still_reports_as_missing(runtime) -> None:
    with pytest.raises((FileNotFoundError, ValueError)):
        await runtime.query_json({"path": "figures/nope.json"})
