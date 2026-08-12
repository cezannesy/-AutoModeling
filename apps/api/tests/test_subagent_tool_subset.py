"""A subagent may only be offered tools its parent step is allowed to use.

The SDK is handed the subagent's own tool list (sdk_runtime.py passes
``definition.allowed_tools`` as ``mcpToolNames``), but authorization at call time
runs against the STEP policy, whose ``allowed_tools`` is the PARENT skill's
``required_tools`` (policy.py ``_policy_from_manifest``). So a tool listed only on
the subagent is advertised to the model and then rejected as ``policy_denied`` the
moment it is called — the reviewer burns a turn discovering it cannot do its job.

Nine such gaps existed across four skills (three docx reviewers each needing
``search_files``, two data auditors needing ``query_json``, one topic reviewer
needing ``read_file``).
"""

from __future__ import annotations

import pathlib

import pytest

from amodeling.skills import load_skill_manifest

_SKILL_DIR = pathlib.Path(__file__).resolve().parents[1] / "amodeling" / "skills"


def _skill_names() -> list[str]:
    return sorted(path.stem for path in _SKILL_DIR.glob("*.md"))


@pytest.mark.parametrize("skill_name", _skill_names())
def test_subagent_tools_are_a_subset_of_the_parent_step(skill_name: str) -> None:
    manifest = load_skill_manifest(skill_name)
    parent_tools = set(manifest.required_tools)
    for subagent in manifest.subagents or ():
        missing = sorted(set(subagent.allowed_tools or ()) - parent_tools)
        assert not missing, (
            f"{skill_name}/{subagent.id} is offered {missing}, which the step policy "
            f"will deny at call time because the parent skill does not require them. "
            f"Add them to {skill_name}'s required_tools, or drop them from the subagent."
        )


def test_the_authorization_path_still_uses_the_parent_policy() -> None:
    """Guards the assumption above: if authorization ever moves to the subagent's
    own tool list, the subset rule stops being load-bearing and this file should be
    revisited rather than silently enforcing a constraint that no longer applies.
    """
    from amodeling.services.policy import policy_for_step

    manifest = load_skill_manifest("comp-code")
    policy = policy_for_step("comp-code")
    assert policy.allowed_tools == frozenset((*manifest.required_tools, "run_command"))
    assert policy.can_use_tool("run_python")
    assert policy.can_use_tool("run_command")
    assert not policy.can_use_tool("render_drawio_pdf")
