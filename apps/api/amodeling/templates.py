from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class Competition:
    id: str
    name: str
    short_name: str
    language: str
    max_pages: int
    template_class: str
    month: str
    icon: str
    rules: tuple[str, ...]


@dataclass(frozen=True)
class StepDef:
    skill_name: str
    display_name: str
    output_files: tuple[str, ...]
    primary_output: str
    checkpoint_type: str | None = None


class TemplateParamError(ValueError):
    """Raised when a known template parameter violates its public contract."""


OUTPUT_FORMATS = ("pdf", "docx")
FLOWCHART_ENGINES = ("html", "drawio")
VALIDATION_MODES = ("strict", "fast")

LEGACY_DOCUMENT_CONTRACT_VERSION = 1
DOCUMENT_CONTRACT_VERSION = 2
MAIN_MATTER_MIN_PAGES = 15
MAIN_MATTER_MAX_PAGES = 20
MIN_DATA_FIGURES = 5
MIN_DATA_TABLES = 5


COMMON_ZH = (
    "论文采用中文撰写并包含摘要、关键词、模型假设、符号说明和参考文献",
    "关键模型必须给出推导、算法、结果解释、检验和评价",
    "附录包含可复现的完整代码与必要数据说明",
)
COMMON_EN = (
    "Write the complete submission in English",
    "Include a summary, assumptions, notation, derivations, validation and references",
    "Append reproducible source code and supporting details",
)


def _c(id: str, name: str, short: str, lang: str, pages: int, cls: str, month: str, icon: str, *rules: str) -> Competition:
    common = COMMON_ZH if lang == "zh" else COMMON_EN
    return Competition(id, name, short, lang, pages, cls, month, icon, common + tuple(rules))


COMPETITIONS: dict[str, Competition] = {
    item.id: item
    for item in (
        _c("comp_tianfu", "天府杯数学建模竞赛", "天府杯", "zh", 30, "ctexart", "3月", "🐼", "正文不超过 30 页"),
        _c("comp_certcup", "认证杯数学建模", "认证杯", "zh", 35, "ctexart", "4-5月", "📝", "区分第一阶段方案与第二阶段完整论文"),
        _c("comp_mathorcup", "MathorCup 数学建模挑战赛", "MathorCup", "zh", 30, "MathorCupmodeling", "4月", "☕", "包含目录和队伍编号/题号信息"),
        _c("comp_teddy", "泰迪杯数据挖掘挑战赛", "泰迪杯", "zh", 40, "ctexart", "4月", "🧸", "突出数据预处理、特征工程和机器学习验证"),
        _c("comp_huadong", "华东杯数学建模邀请赛", "华东杯", "zh", 30, "ctexart", "4-5月", "🌊", "正文不超过 30 页"),
        _c("comp_huazhong", "华中杯数学建模邀请赛", "华中杯", "zh", 30, "cumcmthesis", "4-5月", "🏛️", "使用 withoutpreface 风格"),
        _c("comp_wuyi", "五一杯数学建模竞赛", "五一杯", "zh", 30, "cumcmthesis", "5月", "🎯", "保留承诺书与封面，附录首先给出文件列表"),
        _c("comp_zhongqing", "中青杯数学建模竞赛", "中青杯", "zh", 30, "ctexart", "5月", "🌱", "正文不超过 30 页"),
        _c("comp_yangtze", "长三角高校数学建模竞赛", "长三角", "zh", 30, "yrdmcm", "5月", "🌉", "正文不超过 30 页"),
        _c("comp_stats", "全国大学生统计建模大赛", "统计建模大赛", "zh", 30, "ctexart", "5月", "📈", "自主选题并使用真实可追溯数据", "报告 p 值、置信区间、诊断和模型比较"),
        _c("comp_shuwei", "数维杯数学建模国内赛", "数维杯", "zh", 30, "nmmcm", "5月", "🔢", "正文不超过 30 页"),
        _c("comp_diangong", "电工杯数学建模竞赛", "电工杯", "zh", 30, "neepumcm", "5-6月", "⚡", "正文不超过 30 页"),
        _c("comp_liaoning", "辽宁省/东三省数学建模联赛", "辽宁省/东三省", "zh", 30, "nemcmthesis", "6月", "🏔️", "正文不超过 30 页"),
        _c("comp_apmcm_zh", "亚太地区数学建模竞赛中文赛项", "亚太赛中文", "zh", 25, "MathorCupmodeling", "6月", "🌏", "使用中文赛项封面和关键词格式"),
        _c("comp_shenzhen", "深圳杯数学建模竞赛", "深圳杯", "zh", 30, "ctexart", "7-9月", "🏙️", "正文不超过 30 页"),
        _c("comp_huashu", "华数杯数学建模竞赛", "华数杯", "zh", 30, "JXUSTmodeling", "8月", "🔮", "正文不超过 30 页"),
        _c("comp_cumcm", "全国大学生数学建模竞赛 (CUMCM)", "国赛 (CUMCM)", "zh", 30, "cumcmthesis", "9月", "🏆", "仅需要中文摘要", "论文总页数不超过 30 页"),
        _c("comp_huawei", "华为杯全国研究生数学建模竞赛", "华为杯", "zh", 50, "gmcmthesis", "9月", "📱", "正文与附录代码分别计页", "突出完整推导、过程图和灵敏度分析"),
        _c("comp_mcm", "MCM/ICM (COMAP)", "美赛 (MCM/ICM)", "en", 25, "mcmthesis", "2月", "🌍", "The Summary Sheet is the first page", "Use a team control number"),
        _c("comp_shuwei_en", "数维杯国际赛 (ISTIC)", "数维杯国际赛", "en", 25, "article", "11月", "🔢", "Use an international competition structure"),
        _c("comp_apmcm", "亚太数学建模竞赛 (APMCM)", "亚太 (APMCM)", "en", 25, "apmcmthesis", "11月", "🌏", "Follow the official English submission format"),
        _c("comp_certcup_en", "认证杯国际赛", "小美赛", "en", 25, "article", "12月", "📝", "Put an English summary on a separate first page"),
    )
}


def default_template_params(template_id: str) -> dict[str, Any]:
    """Return the canonical defaults used by both the API and step resolver."""
    comp = COMPETITIONS[template_id]
    return {
        "competition": template_id.removeprefix("comp_"),
        "language": comp.language,
        "document_contract_version": DOCUMENT_CONTRACT_VERSION,
        "main_matter_min_pages": MAIN_MATTER_MIN_PAGES,
        "main_matter_max_pages": MAIN_MATTER_MAX_PAGES,
        "appendix_excluded_from_page_limit": True,
        "max_pages": MAIN_MATTER_MAX_PAGES,
        "output_format": "pdf",
        "flowchart_engine": "html",
        "validation_mode": "strict",
        "skip_improvement_loop": False,
        "improvement_rounds": 2,
        "step_retry_limit": 2,
        "checkpoint_timeout_seconds": 600,
        "min_figures": MIN_DATA_FIGURES,
        "min_tables": MIN_DATA_TABLES,
        "min_models": "auto",
    }


def template_param_schema(template_id: str) -> dict[str, Any]:
    """Expose a JSON-Schema-compatible description for workflow clients."""
    comp = COMPETITIONS[template_id]
    defaults = default_template_params(template_id)
    automatic_model_count = {
        "oneOf": [
            {"type": "integer", "minimum": 0, "maximum": 1000},
            {"type": "string", "const": "auto"},
        ],
        "default": "auto",
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        # Unknown keys remain allowed for compatibility with older clients and
        # template-specific extensions. Every execution-affecting core key is
        # nevertheless typed and normalized by normalize_template_params().
        "additionalProperties": True,
        "properties": {
            "competition": {"type": "string", "const": defaults["competition"], "default": defaults["competition"]},
            "language": {"type": "string", "const": comp.language, "default": comp.language},
            "document_contract_version": {
                "type": "integer",
                "const": DOCUMENT_CONTRACT_VERSION,
                "default": DOCUMENT_CONTRACT_VERSION,
            },
            "main_matter_min_pages": {
                "type": "integer",
                "minimum": 1,
                "maximum": comp.max_pages,
                "default": MAIN_MATTER_MIN_PAGES,
            },
            "main_matter_max_pages": {
                "type": "integer",
                "minimum": 1,
                "maximum": comp.max_pages,
                "default": MAIN_MATTER_MAX_PAGES,
            },
            "appendix_excluded_from_page_limit": {
                "type": "boolean",
                "const": True,
                "default": True,
            },
            "max_pages": {
                "type": "integer",
                "minimum": 1,
                "maximum": comp.max_pages,
                "default": MAIN_MATTER_MAX_PAGES,
                "description": "Compatibility alias for main_matter_max_pages.",
            },
            "output_format": {"type": "string", "enum": list(OUTPUT_FORMATS), "default": "pdf"},
            "flowchart_engine": {"type": "string", "enum": list(FLOWCHART_ENGINES), "default": "html"},
            "validation_mode": {"type": "string", "enum": list(VALIDATION_MODES), "default": "strict"},
            "skip_improvement_loop": {"type": "boolean", "default": False},
            "improvement_enabled": {
                "type": "boolean",
                "default": True,
                "deprecated": True,
                "description": "Compatibility alias; canonical storage uses skip_improvement_loop.",
            },
            "improvement_rounds": {"type": "integer", "minimum": 1, "maximum": 2, "default": 2},
            "step_retry_limit": {"type": "integer", "minimum": 1, "maximum": 3, "default": 2},
            "checkpoint_timeout_seconds": {"type": "integer", "minimum": 60, "maximum": 86400, "default": 600},
            "min_figures": {
                "type": "integer",
                "minimum": MIN_DATA_FIGURES,
                "maximum": 1000,
                "default": MIN_DATA_FIGURES,
            },
            "min_tables": {
                "type": "integer",
                "minimum": MIN_DATA_TABLES,
                "maximum": 1000,
                "default": MIN_DATA_TABLES,
            },
            "min_models": dict(automatic_model_count),
            "problem_id": {"type": "string", "minLength": 1, "maxLength": 200},
            "custom_title": {"type": "string", "minLength": 1, "maxLength": 500},
            "custom_requirements": {"type": "string", "maxLength": 20000},
            "tools": {"type": "string", "maxLength": 200},
        },
        "x-mutually-exclusive": [["problem_id", "custom_title"]],
    }


def _boolean(value: Any, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    raise TemplateParamError(f"{field} must be a boolean")


def _bounded_integer(value: Any, field: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise TemplateParamError(f"{field} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise TemplateParamError(f"{field} must be an integer") from exc
    if isinstance(value, float) and not value.is_integer():
        raise TemplateParamError(f"{field} must be an integer")
    if not minimum <= number <= maximum:
        raise TemplateParamError(f"{field} must be between {minimum} and {maximum}")
    return number


def normalize_template_params(
    template_id: str,
    params: dict[str, Any] | None = None,
    *,
    for_new_workflow: bool = False,
) -> dict[str, Any]:
    """Validate known fields, apply defaults, and retain compatible extensions."""
    if template_id not in COMPETITIONS:
        raise KeyError(template_id)
    comp = COMPETITIONS[template_id]
    raw = dict(params or {})
    if for_new_workflow:
        supplied_contract = raw.get("document_contract_version", DOCUMENT_CONTRACT_VERSION)
        if supplied_contract != DOCUMENT_CONTRACT_VERSION:
            raise TemplateParamError(
                f"new workflows require document_contract_version={DOCUMENT_CONTRACT_VERSION}"
            )
        contract_version = DOCUMENT_CONTRACT_VERSION
    else:
        # Persisted pre-V2 workflows did not carry a contract marker. Treating an
        # absent marker as legacy is the only non-destructive read/import policy.
        contract_version = int(raw.get("document_contract_version", LEGACY_DOCUMENT_CONTRACT_VERSION))
        if contract_version not in {LEGACY_DOCUMENT_CONTRACT_VERSION, DOCUMENT_CONTRACT_VERSION}:
            raise TemplateParamError("unsupported document_contract_version")

    if contract_version == DOCUMENT_CONTRACT_VERSION:
        normalized = default_template_params(template_id)
    else:
        normalized = default_template_params(template_id)
        normalized.update(
            {
                "document_contract_version": LEGACY_DOCUMENT_CONTRACT_VERSION,
                "main_matter_min_pages": None,
                "main_matter_max_pages": comp.max_pages,
                "appendix_excluded_from_page_limit": False,
                "max_pages": comp.max_pages,
                "min_figures": "auto",
                "min_tables": "auto",
            }
        )
    normalized.update(raw)
    normalized["document_contract_version"] = contract_version

    for field, choices in (
        ("output_format", OUTPUT_FORMATS),
        ("flowchart_engine", FLOWCHART_ENGINES),
        ("validation_mode", VALIDATION_MODES),
    ):
        value = str(normalized[field]).strip().lower()
        if value not in choices:
            raise TemplateParamError(f"{field} must be one of: {', '.join(choices)}")
        normalized[field] = value

    if "improvement_enabled" in raw:
        enabled = _boolean(raw["improvement_enabled"], "improvement_enabled")
        legacy_skip = not enabled
        if "skip_improvement_loop" in raw:
            supplied_skip = _boolean(raw["skip_improvement_loop"], "skip_improvement_loop")
            if supplied_skip != legacy_skip:
                raise TemplateParamError("improvement_enabled conflicts with skip_improvement_loop")
        normalized["skip_improvement_loop"] = legacy_skip
        normalized.pop("improvement_enabled", None)
    else:
        normalized["skip_improvement_loop"] = _boolean(
            normalized["skip_improvement_loop"], "skip_improvement_loop"
        )

    if contract_version == DOCUMENT_CONTRACT_VERSION:
        # 2026-07-27: page counts are USER-ADJUSTABLE (were locked to 15/20). The
        # only bounds are sanity (>=1) and the competition's own physical page
        # limit; max_pages is the compatibility alias for main_matter_max_pages.
        # If a caller sends max_pages but not main_matter_max_pages (or vice
        # versa), keep them consistent so the quota gate and the prompt agree.
        raw_min = raw.get("main_matter_min_pages")
        raw_max = raw.get("main_matter_max_pages", raw.get("max_pages"))
        min_pages = _bounded_integer(
            normalized["main_matter_min_pages"] if raw_min is None else raw_min,
            "main_matter_min_pages", 1, comp.max_pages,
        )
        max_pages = _bounded_integer(
            normalized["main_matter_max_pages"] if raw_max is None else raw_max,
            "main_matter_max_pages", 1, comp.max_pages,
        )
        if min_pages > max_pages:
            raise TemplateParamError(
                "main_matter_min_pages cannot exceed main_matter_max_pages"
            )
        normalized["main_matter_min_pages"] = min_pages
        normalized["main_matter_max_pages"] = max_pages
        normalized["max_pages"] = max_pages
        normalized["appendix_excluded_from_page_limit"] = _boolean(
            normalized["appendix_excluded_from_page_limit"],
            "appendix_excluded_from_page_limit",
        )
        if normalized["appendix_excluded_from_page_limit"] is not True:
            raise TemplateParamError("appendix_excluded_from_page_limit must be true")
    else:
        normalized["max_pages"] = _bounded_integer(
            normalized["max_pages"], "max_pages", 1, comp.max_pages
        )
        normalized["main_matter_max_pages"] = normalized["max_pages"]
    normalized["improvement_rounds"] = _bounded_integer(
        normalized["improvement_rounds"], "improvement_rounds", 1, 2
    )
    normalized["step_retry_limit"] = _bounded_integer(normalized["step_retry_limit"], "step_retry_limit", 1, 3)
    normalized["checkpoint_timeout_seconds"] = _bounded_integer(
        normalized["checkpoint_timeout_seconds"], "checkpoint_timeout_seconds", 60, 86400
    )
    if contract_version == DOCUMENT_CONTRACT_VERSION and "rich_mode" in raw:
        raise TemplateParamError("rich_mode is not available for new workflows")
    if contract_version == LEGACY_DOCUMENT_CONTRACT_VERSION and "rich_mode" in normalized:
        normalized["rich_mode"] = _boolean(normalized["rich_mode"], "rich_mode")

    for field in ("min_figures", "min_tables", "min_models"):
        value = normalized[field]
        if isinstance(value, str) and value.strip().lower() == "auto":
            if contract_version == DOCUMENT_CONTRACT_VERSION and field in {"min_figures", "min_tables"}:
                raise TemplateParamError(f"{field} must be an integer for V2 workflows")
            normalized[field] = "auto"
        else:
            minimum = (
                MIN_DATA_FIGURES
                if contract_version == DOCUMENT_CONTRACT_VERSION and field == "min_figures"
                else MIN_DATA_TABLES
                if contract_version == DOCUMENT_CONTRACT_VERSION and field == "min_tables"
                else 0
            )
            normalized[field] = _bounded_integer(value, field, minimum, 1000)

    expected_competition = template_id.removeprefix("comp_")
    if str(normalized["competition"]) != expected_competition:
        raise TemplateParamError(f"competition must be {expected_competition!r} for {template_id}")
    if str(normalized["language"]).lower() != comp.language:
        raise TemplateParamError(f"language must be {comp.language!r} for {template_id}")
    normalized["competition"] = expected_competition
    normalized["language"] = comp.language

    if raw.get("problem_id") and raw.get("custom_title"):
        raise TemplateParamError("problem_id and custom_title are mutually exclusive")
    for field, limit in (("problem_id", 200), ("custom_title", 500), ("custom_requirements", 20000)):
        if field not in raw:
            continue
        value = raw[field]
        if not isinstance(value, str):
            raise TemplateParamError(f"{field} must be a string")
        value = value.strip()
        if field != "custom_requirements" and not value:
            raise TemplateParamError(f"{field} cannot be empty")
        if len(value) > limit:
            raise TemplateParamError(f"{field} cannot exceed {limit} characters")
        normalized[field] = value
    return normalized


def resolve_steps(template_id: str, params: dict[str, Any] | None = None) -> list[StepDef]:
    if template_id not in COMPETITIONS:
        raise KeyError(template_id)
    params = normalize_template_params(template_id, params)
    comp = COMPETITIONS[template_id]
    output_format = str(params.get("output_format", "pdf")).lower()
    improve = not bool(params.get("skip_improvement_loop", False))
    if template_id == "comp_stats":
        steps = [
            StepDef("comp-stats-topic", "选题与数据规划", ("TOPIC_PLAN.md",), "TOPIC_PLAN.md", "approve"),
            StepDef("comp-code", "数据采集与统计分析", ("code/main.py", "RESULTS.md"), "RESULTS.md"),
        ]
    else:
        en = comp.language == "en"
        steps = [
            StepDef("comp-prob-analysis", "Problem Analysis" if en else "赛题分析", ("PROBLEM_ANALYSIS.md",), "PROBLEM_ANALYSIS.md", "approve"),
            StepDef("comp-modeling", "Modeling & Solution" if en else "建模求解", ("MODELING_REPORT.md",), "MODELING_REPORT.md", "feedback"),
            StepDef("comp-code", "Programming" if en else "编程实现", ("code/main.py", "RESULTS.md"), "RESULTS.md", "approve"),
        ]
    flowchart_engine = str(params.get("flowchart_engine", "html")).lower()
    flowchart_skill = "paper-figure-drawio" if flowchart_engine == "drawio" else "paper-figure-html"
    steps.extend(
        [
            StepDef("paper-figure", "Figure Generation" if comp.language == "en" else "图表生成", ("figures/latex_includes.tex",), "figures/"),
            StepDef(flowchart_skill, "Flow & Architecture Diagrams" if comp.language == "en" else "流程与架构图绘制", ("figures/latex_includes.tex",), "figures/"),
        ]
    )
    if output_format == "docx":
        skill = "comp-paper-en-docx" if comp.language == "en" else "comp-paper-zh-docx"
        steps.append(StepDef(skill, "Paper Writing" if comp.language == "en" else "竞赛论文撰写", ("paper/main.md",), "paper/main.md", "approve"))
        if improve:
            steps.append(StepDef("auto-paper-improvement-loop", "论文改进循环", ("paper/main.md", "paper/PAPER_IMPROVEMENT_LOG.md"), "paper/main.md"))
        steps.extend(
            [
                StepDef("docx-format-check", "Word 格式检查", ("DOCX_FORMAT_CHECK_REPORT.md",), "DOCX_FORMAT_CHECK_REPORT.md"),
                StepDef("docx-export", "导出 Word", ("paper/main.docx",), "paper/main.docx"),
            ]
        )
    else:
        paper_skill = "comp-paper-en" if comp.language == "en" else "comp-paper-zh"
        compile_skill = "comp-compile-en" if comp.language == "en" else "comp-compile-zh"
        steps.append(StepDef(paper_skill, "Paper Writing" if comp.language == "en" else "竞赛论文撰写", ("paper/main.tex",), "paper/main.tex", "approve"))
        steps.append(StepDef(compile_skill, "Compile & Compliance Check" if comp.language == "en" else "编译与合规检查", ("paper/main.pdf",), "paper/main.pdf"))
        if improve:
            steps.append(StepDef("auto-paper-improvement-loop", "论文改进循环", ("paper/main.pdf", "paper/PAPER_IMPROVEMENT_LOG.md"), "paper/main.pdf"))
    return steps


def serialize_template(comp: Competition) -> dict[str, Any]:
    data = asdict(comp)
    # ``max_pages`` is the CEILING the UI offers, so it must stay the real
    # competition limit (CUMCM 30, 泰迪杯 40, 华为杯 50). It used to be
    # overwritten with MAIN_MATTER_MAX_PAGES, which capped the page-limit input
    # at 20 even though normalize_params/template_param_schema accept up to
    # comp.max_pages — users could not ask for a longer paper than 20 pages.
    # The 20-page value is a DEFAULT, and it is already carried by
    # default_params.main_matter_max_pages, so expose it separately instead.
    data["legacy_max_pages"] = data["max_pages"]
    data["default_max_pages"] = MAIN_MATTER_MAX_PAGES
    data["default_params"] = default_template_params(comp.id)
    data["params_schema"] = template_param_schema(comp.id)
    data["steps"] = [asdict(step) for step in resolve_steps(comp.id)]
    return data
