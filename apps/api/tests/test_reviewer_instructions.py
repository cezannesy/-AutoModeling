"""A required reviewer with no instructions rubber-stamps everything.

Three of the four modeling/coding reviewers shipped with EMPTY instructions
(assumption_reviewer, code_reviewer, numerical_reviewer), and the fourth
(model_reviewer) only checked stage ownership — whether a number belonged to comp-code —
so nothing audited the mathematics at all. That is the same failure already seen with
the vision reviewers, which returned issue_count 0 every run until they were told what
to look at.

The reviewers are the only stage that can judge whether a formula matches reality; a
deterministic gate cannot re-derive a derivation. So an empty instruction on a required
reviewer is a silent hole, and this file refuses to let one reappear.
"""

from __future__ import annotations

import re

import pytest

from amodeling.skills import load_skill_manifest

_READ_TOOLS = {
    "list_files", "read_file", "read_files", "read_file_section", "search_files",
    "query_json", "artifact_summary", "read_document", "render_document_page",
    "profile_dataset", "query_dataset", "extract_document_tables", "ocr_document_page",
}

_MATH_REVIEWERS = [
    ("comp-modeling", "assumption_reviewer"),
    ("comp-modeling", "model_reviewer"),
    ("comp-code", "code_reviewer"),
    ("comp-code", "numerical_reviewer"),
]


def _reviewer(skill_name: str, reviewer_id: str):
    manifest = load_skill_manifest(skill_name)
    for subagent in manifest.subagents:
        if subagent.id == reviewer_id:
            return subagent
    raise AssertionError(f"{skill_name} has no subagent {reviewer_id}")


@pytest.mark.parametrize("skill_name,reviewer_id", _MATH_REVIEWERS)
def test_math_reviewers_have_substantive_instructions(skill_name, reviewer_id) -> None:
    reviewer = _reviewer(skill_name, reviewer_id)
    instructions = (reviewer.instructions or "").strip()
    assert len(instructions) >= 400, (
        f"{skill_name}/{reviewer_id} needs real instructions; an unspecified reviewer "
        f"defaults to approving (got {len(instructions)} chars)"
    )


@pytest.mark.parametrize("skill_name,reviewer_id", _MATH_REVIEWERS)
def test_they_demand_per_item_evidence(skill_name, reviewer_id) -> None:
    """A verdict without a recorded derivation is indistinguishable from a guess."""
    instructions = _reviewer(skill_name, reviewer_id).instructions or ""
    assert "逐" in instructions, "must require item-by-item work, not a global verdict"
    assert "视为未审查" in instructions or "失职" in instructions, (
        "must state that skipping the per-item record counts as not reviewing"
    )


@pytest.mark.parametrize("skill_name,reviewer_id", _MATH_REVIEWERS)
def test_they_forbid_defaulting_to_none(skill_name, reviewer_id) -> None:
    """Uncertainty must be reported, not silently resolved as 'no issues'."""
    instructions = _reviewer(skill_name, reviewer_id).instructions or ""
    assert "拿不准" in instructions and "None" in instructions


@pytest.mark.parametrize("skill_name,reviewer_id", _MATH_REVIEWERS)
def test_instructions_only_name_granted_tools(skill_name, reviewer_id) -> None:
    """Telling a reviewer to use a tool it lacks wastes a turn on policy_denied."""
    reviewer = _reviewer(skill_name, reviewer_id)
    named = set(re.findall(r"`([a-z_]{4,})", reviewer.instructions or "")) & _READ_TOOLS
    missing = sorted(named - set(reviewer.allowed_tools))
    assert not missing, f"{skill_name}/{reviewer_id} is told to use {missing}"


def test_the_modeling_side_checks_formulas_and_units() -> None:
    """Between them the two modeling reviewers must cover derivation, sign and units."""
    combined = " ".join(
        (_reviewer("comp-modeling", rid).instructions or "")
        for rid in ("assumption_reviewer", "model_reviewer")
    )
    for topic in ("量纲", "符号", "极限", "守恒", "定义区间"):
        assert topic in combined, f"modeling review must cover {topic}"


def _all_maths_instructions() -> dict[str, str]:
    return {
        reviewer: (_reviewer(skill, reviewer).instructions or "")
        for skill, reviewer in _MATH_REVIEWERS
    }


# One typical error per problem family, each from a different domain, with the
# domain-independent criterion that must catch it.
_CROSS_DOMAIN_CASES = [
    ("traffic flow reports a negative vehicle count", "本应非负的量出现负值"),
    ("epidemic model yields an infected fraction of 1.3", "比率/概率越出其定义区间"),
    ("scheduling flips a half-open time window", "边界包含性"),
    ("finance mixes an interest rate of 5 with 0.05", "百分比与小数混用"),
    ("NLP class proportions do not sum to one", "占比之和不为 1"),
    ("logistics leaves a non-zero conservation residual", "守恒"),
    ("power grid maximises where it should minimise", "目标方向"),
    ("graph problem mixes 0-based and 1-based indices", "下标基准"),
    ("economics reuses one name for two meanings", "物理含义不同"),
    ("any domain: a term is dropped from a formula", "漏项"),
    ("any domain: the homogeneous limit is untested", "同质极限"),
    ("any domain: a vacuous assertion self-certifies", "assert True"),
]


@pytest.mark.parametrize("scenario,criterion", _CROSS_DOMAIN_CASES)
def test_criteria_generalise_across_problem_families(scenario, criterion) -> None:
    """Instructions must be problem-agnostic.

    These reviewers run on every competition template — traffic, epidemics, scheduling,
    finance, NLP, logistics, power systems, graphs, economics. A criterion phrased for
    one domain silently stops applying to the rest, so each criterion here is stated in
    terms of a property (non-negativity, a defined interval, boundary inclusivity, an
    index base, a conservation law) rather than a named quantity.
    """
    combined = " ".join(_all_maths_instructions().values())
    assert criterion in combined, f"no domain-independent criterion catches: {scenario}"


def test_instructions_do_not_hardcode_one_domain() -> None:
    """The instructions were first drafted around a composite-laminate problem.

    Terms like Poisson ratio, CTE, GPa/MPa and z=-h/2 only mean anything for solid
    mechanics; a reviewer told to check those learns nothing about a traffic or NLP
    problem. Domain nouns may appear ONLY inside an explicitly illustrative list
    (e.g. naming unit families), never as the criterion itself.
    """
    forbidden = [
        "泊松比", "CTE", "弹性模量", "陶瓷", "高分子", "层合", "焊球",
        "比热", "导热", "GPa", "MPa", "kN", "受拉", "受压", "z=-h/2", "h**3",
    ]
    offenders = {
        reviewer: [word for word in forbidden if word in instructions]
        for reviewer, instructions in _all_maths_instructions().items()
    }
    offenders = {name: words for name, words in offenders.items() if words}
    assert not offenders, f"domain-specific criteria found: {offenders}"


def test_reviewers_are_told_to_derive_the_ranges_themselves() -> None:
    """Since no fixed table can cover every domain, judgement must be self-sourced."""
    instructions = _all_maths_instructions()["assumption_reviewer"]
    assert "方向无关" in instructions
    assert "自己判断" in instructions or "自行判断" in instructions
    assert "不要套任何预设清单" in instructions or "不要套" in instructions


def test_the_coding_side_compares_code_against_the_report() -> None:
    combined = " ".join(
        (_reviewer("comp-code", rid).instructions or "")
        for rid in ("code_reviewer", "numerical_reviewer")
    )
    for topic in ("逐项对照", "幂次", "系数", "单位换算", "assert", "独立复算"):
        assert topic in combined, f"code review must cover {topic}"


def test_stage_ownership_duty_was_not_dropped() -> None:
    """model_reviewer gained maths duties; its original job must survive."""
    instructions = _reviewer("comp-modeling", "model_reviewer").instructions or ""
    assert "stage_ownership" in instructions


def test_no_maths_reviewer_regresses_to_a_bare_display_name() -> None:
    """The four maths reviewers specifically cannot run on their display name.

    An empty instruction is not wholly blank: sdk_runtime falls back to the
    display_name plus a substantial generic prompt (false-positive discipline, the
    artifact list, the review contract). For writing review that is workable — a role
    called 科学性审查 conveys the job, which is why those reviewers produce good
    findings today despite empty instructions.

    Maths is different. '模型审查' does not tell anyone to re-derive each formula, build
    degenerate cases with known answers, or check the sign convention and coordinate
    origin. Those are procedures that must be spelled out, so only these four are
    required to carry explicit instructions.
    """
    blank = [
        f"{skill}/{reviewer}"
        for skill, reviewer in _MATH_REVIEWERS
        if not (_reviewer(skill, reviewer).instructions or "").strip()
    ]
    assert not blank, f"maths reviewers cannot run on a display name alone: {blank}"
