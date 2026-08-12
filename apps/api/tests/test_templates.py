from __future__ import annotations

import pytest

from amodeling.templates import (
    COMMON_EN,
    COMMON_ZH,
    COMPETITIONS,
    TemplateParamError,
    default_template_params,
    normalize_template_params,
    resolve_steps,
    serialize_template,
)
from amodeling.schemas import WorkflowCreate


COMPETITION_SNAPSHOT = {
    "comp_tianfu": ("天府杯数学建模竞赛", "天府杯", "zh", 30, "ctexart", "3月", ("正文不超过 30 页",)),
    "comp_certcup": ("认证杯数学建模", "认证杯", "zh", 35, "ctexart", "4-5月", ("区分第一阶段方案与第二阶段完整论文",)),
    "comp_mathorcup": ("MathorCup 数学建模挑战赛", "MathorCup", "zh", 30, "MathorCupmodeling", "4月", ("包含目录和队伍编号/题号信息",)),
    "comp_teddy": ("泰迪杯数据挖掘挑战赛", "泰迪杯", "zh", 40, "ctexart", "4月", ("突出数据预处理、特征工程和机器学习验证",)),
    "comp_huadong": ("华东杯数学建模邀请赛", "华东杯", "zh", 30, "ctexart", "4-5月", ("正文不超过 30 页",)),
    "comp_huazhong": ("华中杯数学建模邀请赛", "华中杯", "zh", 30, "cumcmthesis", "4-5月", ("使用 withoutpreface 风格",)),
    "comp_wuyi": ("五一杯数学建模竞赛", "五一杯", "zh", 30, "cumcmthesis", "5月", ("保留承诺书与封面，附录首先给出文件列表",)),
    "comp_zhongqing": ("中青杯数学建模竞赛", "中青杯", "zh", 30, "ctexart", "5月", ("正文不超过 30 页",)),
    "comp_yangtze": ("长三角高校数学建模竞赛", "长三角", "zh", 30, "yrdmcm", "5月", ("正文不超过 30 页",)),
    "comp_stats": ("全国大学生统计建模大赛", "统计建模大赛", "zh", 30, "ctexart", "5月", ("自主选题并使用真实可追溯数据", "报告 p 值、置信区间、诊断和模型比较")),
    "comp_shuwei": ("数维杯数学建模国内赛", "数维杯", "zh", 30, "nmmcm", "5月", ("正文不超过 30 页",)),
    "comp_diangong": ("电工杯数学建模竞赛", "电工杯", "zh", 30, "neepumcm", "5-6月", ("正文不超过 30 页",)),
    "comp_liaoning": ("辽宁省/东三省数学建模联赛", "辽宁省/东三省", "zh", 30, "nemcmthesis", "6月", ("正文不超过 30 页",)),
    "comp_apmcm_zh": ("亚太地区数学建模竞赛中文赛项", "亚太赛中文", "zh", 25, "MathorCupmodeling", "6月", ("使用中文赛项封面和关键词格式",)),
    "comp_shenzhen": ("深圳杯数学建模竞赛", "深圳杯", "zh", 30, "ctexart", "7-9月", ("正文不超过 30 页",)),
    "comp_huashu": ("华数杯数学建模竞赛", "华数杯", "zh", 30, "JXUSTmodeling", "8月", ("正文不超过 30 页",)),
    "comp_cumcm": ("全国大学生数学建模竞赛 (CUMCM)", "国赛 (CUMCM)", "zh", 30, "cumcmthesis", "9月", ("仅需要中文摘要", "论文总页数不超过 30 页")),
    "comp_huawei": ("华为杯全国研究生数学建模竞赛", "华为杯", "zh", 50, "gmcmthesis", "9月", ("正文与附录代码分别计页", "突出完整推导、过程图和灵敏度分析")),
    "comp_mcm": ("MCM/ICM (COMAP)", "美赛 (MCM/ICM)", "en", 25, "mcmthesis", "2月", ("The Summary Sheet is the first page", "Use a team control number")),
    "comp_shuwei_en": ("数维杯国际赛 (ISTIC)", "数维杯国际赛", "en", 25, "article", "11月", ("Use an international competition structure",)),
    "comp_apmcm": ("亚太数学建模竞赛 (APMCM)", "亚太 (APMCM)", "en", 25, "apmcmthesis", "11月", ("Follow the official English submission format",)),
    "comp_certcup_en": ("认证杯国际赛", "小美赛", "en", 25, "article", "12月", ("Put an English summary on a separate first page",)),
}


def test_all_22_competitions_are_available():
    assert len(COMPETITIONS) == 22
    assert set(COMPETITIONS) == set(COMPETITION_SNAPSHOT)


def test_all_22_competition_metadata_and_rules_match_frozen_snapshot():
    for template_id, expected in COMPETITION_SNAPSHOT.items():
        competition = COMPETITIONS[template_id]
        name, short_name, language, max_pages, template_class, month, custom_rules = expected
        assert (
            competition.name,
            competition.short_name,
            competition.language,
            competition.max_pages,
            competition.template_class,
            competition.month,
        ) == (name, short_name, language, max_pages, template_class, month)
        assert competition.rules == (COMMON_ZH if language == "zh" else COMMON_EN) + custom_rules


def test_every_template_resolves_both_document_branches():
    for template_id, competition in COMPETITIONS.items():
        pdf = resolve_steps(template_id, {"output_format": "pdf", "flowchart_engine": "html", "skip_improvement_loop": True})
        docx = resolve_steps(template_id, {"output_format": "docx", "flowchart_engine": "drawio", "skip_improvement_loop": True})
        assert pdf and docx
        assert pdf[-1].skill_name in {"comp-compile-zh", "comp-compile-en"}
        assert docx[-1].skill_name == "docx-export"
        assert any(step.skill_name == "paper-figure-html" for step in pdf)
        assert any(step.skill_name == "paper-figure-drawio" for step in docx)
        paper_skill = "comp-paper-en" if competition.language == "en" else "comp-paper-zh"
        assert any(step.skill_name == paper_skill for step in pdf)


@pytest.mark.parametrize("template_id", tuple(COMPETITION_SNAPSHOT))
def test_each_template_freezes_branch_lengths_steps_and_checkpoints(template_id: str):
    competition = COMPETITIONS[template_id]
    statistical = template_id == "comp_stats"
    expected_lengths = {
        ("pdf", True): 6 if statistical else 7,
        ("pdf", False): 7 if statistical else 8,
        ("docx", True): 7 if statistical else 8,
        ("docx", False): 8 if statistical else 9,
    }
    for (output_format, skip_improvement), expected_length in expected_lengths.items():
        steps = resolve_steps(
            template_id,
            {
                "output_format": output_format,
                "flowchart_engine": "html",
                "skip_improvement_loop": skip_improvement,
            },
        )
        assert len(steps) == expected_length
        assert [step.checkpoint_type for step in steps if step.checkpoint_type] == (
            ["approve", "approve"] if statistical else ["approve", "feedback", "approve", "approve"]
        )
        assert sum(step.skill_name == "auto-paper-improvement-loop" for step in steps) == (not skip_improvement)
        assert any(step.skill_name == "paper-figure-html" for step in steps)
        assert not any(step.skill_name == "paper-figure-drawio" for step in steps)
        paper = "comp-paper-en" if competition.language == "en" else "comp-paper-zh"
        if output_format == "docx":
            paper += "-docx"
            assert [step.skill_name for step in steps][-2:] == ["docx-format-check", "docx-export"]
        else:
            assert any(step.skill_name.startswith("comp-compile-") for step in steps)
        assert any(step.skill_name == paper for step in steps)


def test_default_standard_chain_uses_html_as_162_fifth_step():
    steps = resolve_steps("comp_cumcm")
    assert steps[4].skill_name == "paper-figure-html"
    assert len(steps) == 8


def test_improvement_loop_is_enabled_by_default_and_follows_compile():
    steps = resolve_steps("comp_cumcm", {"output_format": "pdf"})
    assert steps[-2].skill_name == "comp-compile-zh"
    assert steps[-1].skill_name == "auto-paper-improvement-loop"
def test_standard_chinese_chain_matches_reference():
    steps = resolve_steps("comp_cumcm", {"skip_improvement_loop": True, "flowchart_engine": "drawio"})
    assert [step.skill_name for step in steps] == [
        "comp-prob-analysis",
        "comp-modeling",
        "comp-code",
        "paper-figure",
        "paper-figure-drawio",
        "comp-paper-zh",
        "comp-compile-zh",
    ]
    assert [step.checkpoint_type for step in steps] == ["approve", "feedback", "approve", None, None, "approve", None]


def test_html_and_docx_dynamic_branches():
    steps = resolve_steps("comp_mcm", {"output_format": "docx", "flowchart_engine": "html", "skip_improvement_loop": False})
    names = [step.skill_name for step in steps]
    assert "paper-figure-html" in names
    assert "comp-paper-en-docx" in names
    assert names[-2:] == ["docx-format-check", "docx-export"]
    assert "auto-paper-improvement-loop" in names


def test_statistics_chain_has_topic_step_without_modeling_step():
    names = [step.skill_name for step in resolve_steps("comp_stats", {"skip_improvement_loop": True})]
    assert names[0] == "comp-stats-topic"
    assert "comp-modeling" not in names


def test_typed_parameter_schema_and_defaults_are_exposed():
    serialized = serialize_template(COMPETITIONS["comp_cumcm"])
    defaults = serialized["default_params"]
    schema = serialized["params_schema"]
    assert defaults["output_format"] == "pdf"
    assert defaults["flowchart_engine"] == "html"
    assert defaults["skip_improvement_loop"] is False
    assert defaults["document_contract_version"] == 2
    assert defaults["main_matter_min_pages"] == 15
    assert defaults["main_matter_max_pages"] == 20
    assert defaults["appendix_excluded_from_page_limit"] is True
    assert defaults["max_pages"] == 20
    assert defaults["min_figures"] == 5
    assert defaults["min_tables"] == 5
    assert defaults["checkpoint_timeout_seconds"] == 600
    assert schema["properties"]["output_format"]["enum"] == ["pdf", "docx"]
    assert schema["properties"]["flowchart_engine"]["enum"] == ["html", "drawio"]
    # 2026-07-27: page count is user-adjustable — ranged (default 20, max = the
    # competition's own physical page limit), no longer a const lock.
    assert schema["properties"]["max_pages"]["default"] == 20
    assert schema["properties"]["max_pages"]["maximum"] == 30
    assert "const" not in schema["properties"]["max_pages"]
    assert schema["properties"]["min_figures"]["minimum"] == 5
    assert serialized["legacy_max_pages"] == 30
    # The UI ceiling is the competition's own limit; 20 is only the default.
    assert serialized["max_pages"] == 30
    assert serialized["default_max_pages"] == 20
    assert schema["x-mutually-exclusive"] == [["problem_id", "custom_title"]]


def test_parameter_normalization_keeps_legacy_aliases_compatible():
    params = normalize_template_params(
        "comp_mcm",
        {
            "output_format": "DOCX",
            "flowchart_engine": "DRAWIO",
            "improvement_enabled": "false",
            "min_figures": "12",
            "future_extension": {"enabled": True},
        },
    )
    assert params["output_format"] == "docx"
    assert params["flowchart_engine"] == "drawio"
    assert params["skip_improvement_loop"] is True
    assert "improvement_enabled" not in params
    assert params["min_figures"] == 12
    assert params["future_extension"] == {"enabled": True}


@pytest.mark.parametrize(
    "params",
    [
        {"output_format": "markdown"},
        {"flowchart_engine": "mermaid"},
        {"validation_mode": "none"},
        {"max_pages": 31},
        {"improvement_rounds": 3},
        {"step_retry_limit": 0},
        {"problem_id": "A", "custom_title": "conflict"},
        {"language": "en"},
        {"improvement_enabled": True, "skip_improvement_loop": True},
    ],
)
def test_invalid_or_conflicting_core_parameters_are_rejected(params: dict):
    with pytest.raises(TemplateParamError):
        normalize_template_params("comp_cumcm", params)


def test_default_params_are_independent_copies():
    first = default_template_params("comp_cumcm")
    first["max_pages"] = 1
    assert default_template_params("comp_cumcm")["max_pages"] == 20


def test_new_workflow_enforces_v2_document_contract():
    workflow = WorkflowCreate(template="comp_huawei", title="new", params={})
    assert workflow.params["document_contract_version"] == 2
    assert workflow.params["max_pages"] == 20
    assert workflow.params["min_figures"] == 5
    assert workflow.params["min_tables"] == 5
    assert "rich_mode" not in workflow.params

    # 2026-07-27: page count is user-adjustable up to the competition's own limit
    # (comp_cumcm = 30). 21 is now VALID; only exceeding the competition limit or
    # min>max is rejected.
    ok = WorkflowCreate(template="comp_cumcm", title="ok", params={"max_pages": 28})
    assert ok.params["max_pages"] == 28 and ok.params["main_matter_max_pages"] == 28
    with pytest.raises(ValueError):
        WorkflowCreate(template="comp_cumcm", title="invalid", params={"max_pages": 31})
    with pytest.raises(ValueError):
        WorkflowCreate(
            template="comp_cumcm", title="invalid",
            params={"main_matter_min_pages": 25, "main_matter_max_pages": 20},
        )
    with pytest.raises(ValueError):
        WorkflowCreate(template="comp_cumcm", title="invalid", params={"min_figures": 4})
    with pytest.raises(ValueError):
        WorkflowCreate(template="comp_huawei", title="invalid", params={"rich_mode": True})


def test_import_context_preserves_legacy_document_contract():
    workflow = WorkflowCreate.model_validate(
        {
            "template": "comp_huawei",
            "title": "legacy",
            "params": {"max_pages": 50, "min_figures": "auto", "rich_mode": True},
        },
        context={"preserve_document_contract": True},
    )
    assert workflow.params["document_contract_version"] == 1
    assert workflow.params["max_pages"] == 50
    assert workflow.params["min_figures"] == "auto"
    assert workflow.params["rich_mode"] is True
