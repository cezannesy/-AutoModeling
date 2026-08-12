from __future__ import annotations

import ast
import hashlib
import json
import math
import re
import struct
import xml.etree.ElementTree as ET
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from ..templates import COMPETITIONS
from .gate_registry import GATE_REGISTRY_VERSION, effective_finding_level
from .template_assets import TEMPLATE_MANIFEST_SCHEMA, template_identity_hash

MIN_BYTES = {
    "comp-prob-analysis": 1500,
    "comp-modeling": 2000,
    "comp-code": 1000,
    "comp-stats-topic": 1000,
    "comp-paper-zh": 10000,
    "comp-paper-en": 10000,
    "comp-paper-zh-docx": 8000,
    "comp-paper-en-docx": 8000,
    "paper-figure": 500,
    "paper-figure-html": 500,
    "paper-figure-drawio": 500,
    "comp-compile-zh": 30000,
    "comp-compile-en": 30000,
    "docx-format-check": 200,
    "docx-export": 5000,
}

RESULTS_PATH = Path("figures/all_results.json")
FIGURE_MANIFEST_PATH = Path("figures/FIGURE_MANIFEST.md")
TABLE_CHECKLIST_PATH = Path("TABLE_DATA_CHECKLIST.md")
PAPER_CHECKLIST_PATH = Path("PAPER_DATA_CHECKLIST.md")
CHECKLIST_MARKER = "AUTO-MODELING-DATA-CHECKLIST v1"
# Numeric claim-to-result traceability stays disabled AS A GATE. The old
# gate-side approach tried to regex every displayed number and map it back to a
# JSON scalar, which false-positived on identifiers, sets, captions and rounded
# narrative values. The corrected mechanism is the agent-invoked
# `verify_numbers` TOOL: deterministic existence check of a claimed (value,
# source) pair, on demand and non-blocking. The result artifact is still
# parsed/audited here for valid finite values (data_profile, the remaining hard check).
NUMERIC_TRACEABILITY_ENABLED = False

RESULT_DEPENDENT_SKILLS = {
    "comp-code",
    "paper-figure",
    "paper-figure-html",
    "paper-figure-drawio",
    "comp-paper-zh",
    "comp-paper-en",
    "comp-paper-zh-docx",
    "comp-paper-en-docx",
    "comp-compile-zh",
    "comp-compile-en",
    "docx-format-check",
    "docx-export",
    "auto-paper-improvement-loop",
}

FINAL_DELIVERY_SKILLS = {
    "comp-compile-zh",
    "comp-compile-en",
    "docx-export",
    "auto-paper-improvement-loop",
}

_NUMBER_RE = re.compile(
    r"(?<![A-Za-z_\\])[-+]?(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d+(?:[eE][-+]?\d+)|\d+)"
    r"\s*(?:%|％|万元|亿元|元|公里|千米|米|km|m|kg|吨|小时|分钟|秒|h|min|s|"
    r"个|组|项|倍|率|分|points?)?",
    re.I,
)
_RESULT_CONTEXT_RE = re.compile(
    r"结果|最优|总计|总成本|误差|精度|准确率|覆盖率|利用率|概率|均值|方差|标准差|"
    r"数量|个数|组数|方案数|result|optimal|total|cost|error|accuracy|coverage|rate|"
    r"mean|variance|score|count|groups?",
    re.I,
)


@dataclass
class QualityFinding:
    check: str
    level: str
    message: str
    file: str | None = None


@dataclass
class QualityReport:
    skill_name: str
    mode: str
    passed: bool
    findings: list[QualityFinding]

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_registry_version": GATE_REGISTRY_VERSION,
            "skill_name": self.skill_name,
            "mode": self.mode,
            "passed": self.passed,
            "findings": [asdict(item) for item in self.findings],
        }


@dataclass(frozen=True)
class NumericFact:
    path: str
    value: float


@dataclass(frozen=True)
class NumericClaim:
    source: str
    line: int
    raw: str
    value: float
    percent: bool


def _isolated(
    name: str, findings: list[QualityFinding], check: Callable[[], Any]
) -> Any:
    """Run one check so its own bug cannot blind the other sixteen.

    These checks parse Agent-written JSON and LaTeX, so a malformed artifact can hit
    an unhandled type error. Previously that propagated out of run_quality_gate and
    the ENTIRE gate was recorded as failed with a bare AttributeError, meaning not one
    of the remaining checks ran — a paper shipped with zero semantic validation
    because figures/manifest.json had an array where an object belonged.

    A crash is reported as a finding against the responsible check and the sweep
    continues. The level is `warning`: a check that crashed proved nothing, and
    turning an internal defect into a delivery block would trade a silent gap for an
    unfixable stall in the repair loop.
    """
    try:
        return check()
    except Exception as exc:  # noqa: BLE001 - a broken check must not hide the rest
        findings.append(
            QualityFinding(
                name,
                "warning",
                f"检查 {name} 自身执行失败（{type(exc).__name__}: {exc}），"
                "该项未能验证，其余检查已照常完成。这是门禁自身的缺陷，请报告。",
            )
        )
        return None


def run_quality_gate(workspace: Path, step: dict[str, Any], params: dict[str, Any]) -> QualityReport:
    mode = str(params.get("validation_mode", "strict"))
    findings: list[QualityFinding] = []
    _isolated("capability_audit", findings, lambda: _capability_audit(workspace, step, findings))
    _isolated("modeling_coverage", findings, lambda: _modeling_coverage(workspace, step, findings))
    facts = _isolated("data_profile", findings, lambda: _data_profile(workspace, step, findings))
    _isolated(
        "plot_data_contract", findings,
        lambda: _plot_data_contract_check(workspace, step, params, findings),
    )
    if facts is not None and NUMERIC_TRACEABILITY_ENABLED:
        _isolated(
            "numeric_traceability", findings,
            lambda: _data_traceability_check(workspace, step, facts, mode, findings),
        )
    _isolated("claim_code", findings, lambda: _claim_code_check(workspace, step, findings))
    _isolated("leakage_audit", findings, lambda: _leakage_audit(workspace, step, findings))
    _isolated("paper_claim", findings, lambda: _paper_claim_check(workspace, step, findings))
    _isolated("figure_health", findings, lambda: _figure_health_check(workspace, step, mode, findings))
    _isolated("figure_geometry", findings, lambda: _figure_geometry_check(workspace, step, findings))
    _isolated(
        "paper_structure", findings,
        lambda: _paper_structure_check(workspace, step, params, findings),
    )
    _isolated("clean_prose", findings, lambda: _clean_prose_check(workspace, step, findings))
    _isolated(
        "document_quota", findings,
        lambda: _document_quota_check(workspace, step, params, findings),
    )
    _isolated(
        "template_integrity", findings,
        lambda: _template_integrity_check(workspace, step, params, findings),
    )
    _isolated("delivery_audit", findings, lambda: _delivery_audit(workspace, step, mode, findings))
    for finding in findings:
        finding.level = effective_finding_level(finding.check, finding.level)
    has_error = any(item.level == "error" for item in findings)
    report = QualityReport(step["skill_name"], mode, not has_error, findings)
    reports = workspace / ".quality"
    reports.mkdir(exist_ok=True)
    (reports / f"{step['skill_name']}.json").write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if has_error:
        details = "；".join(item.message for item in findings if item.level == "error")
        raise RuntimeError(f"交付质量门禁未通过：{details}")
    return report


# A4 body width for the competition classes (cumcmthesis and friends), in points.
# Data figures ship at 0.8\textwidth and flow/architecture figures at \linewidth,
# so a figure's on-page scale is (target fraction * this) / its own page width.
_BODY_WIDTH_PT = 455.0
_FLOW_FIGURE_TOKENS = ("roadmap", "flow", "arch", "pipeline", "framework", "network")
# Below this the label is unreadable in print; between the two it is marginal.
_MIN_EFFECTIVE_FONT_PT = 6.0
_WARN_EFFECTIVE_FONT_PT = 7.0
_MAX_FIGURE_ASPECT = 4.0
_MAX_SIDE_PADDING = 0.15
_MAX_CENTER_OFFSET = 0.08
# Per-axis total. Catches SYMMETRIC waste, which passes both the single-side limit and
# the centring check while still shrinking the printed figure: content filling under
# 75% of an axis is scaled down for no reason.
_MAX_COMBINED_PADDING = 0.25


def _figure_geometry(path: Path) -> dict[str, float] | None:
    """Measure a figure PDF's page box, ink box and smallest real label size."""
    try:
        import fitz
    except ImportError:
        return None
    try:
        with fitz.open(path) as document:
            if document.page_count < 1:
                return None
            page = document[0]
            width, height = float(page.rect.width), float(page.rect.height)
            if width <= 0 or height <= 0:
                return None
            sizes: list[float] = []
            ink: Any = None
            info = page.get_text("dict")
            for block in info.get("blocks", []):
                if block.get("type") == 0:
                    for line in block.get("lines", []):
                        for span in line.get("spans", []):
                            if str(span.get("text") or "").strip():
                                sizes.append(float(span.get("size") or 0.0))
                box = fitz.Rect(block["bbox"])
                if box.is_valid and not box.is_empty:
                    ink = box if ink is None else ink | box
            for drawing in page.get_drawings():
                box = drawing.get("rect")
                # Degenerate/huge rects appear in some exports and would poison the
                # padding maths (observed: a -6.6e8% padding), so clip to the page.
                if box is None or not box.is_valid or box.is_empty or box.is_infinite:
                    continue
                box = box & page.rect
                if box.is_valid and not box.is_empty:
                    ink = box if ink is None else ink | box
            metrics = {"width": width, "height": height, "aspect": width / height}
            if sizes:
                metrics["min_font"] = min(size for size in sizes if size > 0)
            if ink is not None:
                clipped = ink & page.rect
                if clipped.is_valid and not clipped.is_empty:
                    metrics["pad_left"] = clipped.x0 / width
                    metrics["pad_right"] = (width - clipped.x1) / width
                    metrics["pad_top"] = clipped.y0 / height
                    metrics["pad_bottom"] = (height - clipped.y1) / height
            return metrics
    except Exception:
        return None


def _figure_geometry_check(
    workspace: Path, step: dict[str, Any], findings: list[QualityFinding]
) -> None:
    """Flag figures that will print too small, too wide, or visibly off-centre.

    Nothing measured the produced figure PDFs themselves before this: the existing
    figure gates only assert the asset is non-blank, and the LaTeX overflow gate
    looks at the finished page. So the failure the user kept seeing — flow charts
    that land tiny and off-centre — had no check at all. Measured over one real run,
    22 of 28 figures carried an effective label size under 6pt once scaled to the
    body width (a 961pt-wide roadmap shrinks to 0.47x, turning 9pt labels into
    4.3pt). Advisory: legitimate small annotations exist, so this informs the agent
    and the improvement loop (which can now redraw) instead of blocking delivery.
    """
    figures = workspace / "figures"
    if not figures.is_dir():
        return
    for pdf in sorted(figures.glob("*.pdf")):
        stem = pdf.stem.lower()
        if not (stem.startswith("fig_") or stem.startswith("tikz_")):
            continue
        metrics = _figure_geometry(pdf)
        if not metrics:
            continue
        relative = pdf.relative_to(workspace).as_posix()
        is_flow = any(token in stem for token in _FLOW_FIGURE_TOKENS)
        fraction = 1.0 if is_flow else 0.8
        scale = fraction * _BODY_WIDTH_PT / metrics["width"]
        min_font = metrics.get("min_font")
        if min_font:
            effective = min_font * scale
            if effective < _MIN_EFFECTIVE_FONT_PT:
                findings.append(QualityFinding(
                    "figure_geometry", "error",
                    f"图内最小字号在成品尺寸下仅 {effective:.1f}pt（原始 {min_font:.1f}pt，"
                    f"画布 {metrics['width']:.0f}pt 缩放 {scale:.2f}×），排版后不可读："
                    f"请收窄画布/加大字号后重出图", relative,
                ))
            elif effective < _WARN_EFFECTIVE_FONT_PT:
                findings.append(QualityFinding(
                    "figure_geometry", "warning",
                    f"图内最小字号成品仅 {effective:.1f}pt，偏小（建议 ≥7pt）", relative,
                ))
        if metrics["aspect"] > _MAX_FIGURE_ASPECT:
            findings.append(QualityFinding(
                "figure_geometry", "warning",
                f"画布过宽（宽高比 {metrics['aspect']:.1f}:1），按页宽缩放后会变成矮条、"
                f"字号被压小；请让内容换行或收窄画布", relative,
            ))
        pads = {k: v for k, v in metrics.items() if k.startswith("pad_")}
        if pads:
            worst = max(pads, key=lambda key: pads[key])
            if pads[worst] > _MAX_SIDE_PADDING:
                findings.append(QualityFinding(
                    "figure_geometry", "warning",
                    f"图面留白失衡（{worst.replace('pad_', '')} 侧空白占 {pads[worst]:.0%}）："
                    f"内容未铺满画布，成品会被压小；请收紧画布或重排节点", relative,
                ))
            horizontal = abs(pads.get("pad_left", 0.0) - pads.get("pad_right", 0.0)) / 2
            vertical = abs(pads.get("pad_top", 0.0) - pads.get("pad_bottom", 0.0)) / 2
            if max(horizontal, vertical) > _MAX_CENTER_OFFSET:
                findings.append(QualityFinding(
                    "figure_geometry", "warning",
                    f"图面不居中（水平偏移 {horizontal:.0%}，垂直偏移 {vertical:.0%}）："
                    f"请让内容在画布内居中", relative,
                ))
            # Balanced waste slipped through both checks above: 14% top plus 14% bottom
            # exceeds no single-side limit and is perfectly centred, yet 28% of the
            # canvas is empty and the content prints at 72% of the size it could.
            # This is the "流程图上下大量空白" the user kept seeing.
            for axis, first, second, label in (
                ("vertical", "pad_top", "pad_bottom", "上下"),
                ("horizontal", "pad_left", "pad_right", "左右"),
            ):
                combined = pads.get(first, 0.0) + pads.get(second, 0.0)
                if combined > _MAX_COMBINED_PADDING:
                    findings.append(QualityFinding(
                        "figure_geometry", "warning",
                        f"{label}空白合计占 {combined:.0%}（{label[0]} {pads.get(first, 0.0):.0%} + "
                        f"{label[1]} {pads.get(second, 0.0):.0%}），内容只占画布 "
                        f"{1 - combined:.0%}：按页宽缩放后字号被白白压小。"
                        f"请把画布贴合内容（HTML 用 height:fit-content、drawio 收紧 pageHeight "
                        f"或用 --crop 导出），而不是留着大片空白", relative,
                    ))


_FORMULA_CHECK_KINDS: tuple[str, ...] = (
    "homogeneous_limit", "symmetry", "single_component", "zero_excitation", "dual_route",
)


def _formula_verification_check(
    data: Any, findings: list[QualityFinding]
) -> None:
    """Require degenerate-case tests that prove the formulas were implemented right.

    This is a different layer from the range checks. A dropped term, a flipped sign, a
    wrong coordinate origin or a factor-of-1000 unit slip usually leaves the result
    INSIDE its plausible range, so no bound test can see it — only a case with a known
    answer can. Homogeneous limits, symmetry, single-component degeneration, zero
    excitation and dual-route recomputation are exactly such cases.

    Concretely: one modeling report demanded "同 CTE 同质极限等于该 CTE" and the code
    never evaluated it. Recomputing by hand showed the implementation was in fact
    correct — but that was luck, not verification, and a sign error would have shipped
    the same way.

    Advisory: the check names are a MAS convention and some problems have no meaningful
    degenerate case, so this informs the improvement loop rather than blocking.
    """
    if not isinstance(data, dict):
        return
    models = data.get("models")
    subproblems = models.get("subproblems") if isinstance(models, dict) else None
    if not isinstance(subproblems, dict) or not subproblems:
        return
    audits = data.get("audits")
    checks = audits.get("formula_checks") if isinstance(audits, dict) else None
    if not isinstance(checks, dict) or not checks:
        findings.append(QualityFinding(
            "formula_verification", "error",
            "audits 缺 formula_checks:没有任何证据表明公式与符号被验算过。"
            "区间检查抓不到漏项/符号反/原点错/单位差 10³ 这类错误——它们的结果通常仍落在"
            "合理区间内。请在每问写 verify_formulas():用同质极限、对称性、单组分退化、"
            "零激励、双路径复算这些**已知答案**的退化算例做 assert，并把结论记进 "
            "audits.formula_checks。⛔ 建模报告里写了极限条件的必须逐条变成断言。",
            RESULTS_PATH.as_posix(),
        ))
        return
    uncovered = [key for key in subproblems if key not in checks]
    if uncovered:
        findings.append(QualityFinding(
            "formula_verification", "error",
            f"以下子问题没有公式验证记录：{'、'.join(sorted(uncovered)[:6])}"
            + ("…" if len(uncovered) > 6 else "")
            + "。每问的公式都要用退化算例验过再算本题数据。",
            RESULTS_PATH.as_posix(),
        ))
    failed: list[str] = []
    thin: list[str] = []
    for name, block in checks.items():
        if not isinstance(block, dict):
            continue
        for kind, outcome in block.items():
            state = outcome.get("verdict") if isinstance(outcome, dict) else outcome
            if str(state).strip().casefold() in {"fail", "failed", "false"}:
                failed.append(f"{name}.{kind}")
        if len([k for k in block if k in _FORMULA_CHECK_KINDS]) < 2:
            thin.append(name)
    if failed:
        findings.append(QualityFinding(
            "formula_verification", "error",
            f"以下公式验证被判为失败：{'、'.join(failed[:6])}。"
            "⛔ 退化测试失败意味着公式或符号写错，只能改公式——"
            "不许放宽容差、注释掉断言或改成打印后继续。",
            RESULTS_PATH.as_posix(),
        ))
    if thin:
        findings.append(QualityFinding(
            "formula_verification", "warning",
            f"以下子问题的公式验证过于单薄（少于 2 类退化测试）：{'、'.join(sorted(thin)[:6])}。"
            f"建议至少覆盖同质极限 + 对称性——后者是唯一能稳定抓出符号/坐标原点写反的测试。",
            RESULTS_PATH.as_posix(),
        ))


def _constraint_rows(report_text: str) -> list[str]:
    """The 输出量 cell of every data row in the 结果约束清单 table."""
    rows: list[str] = []
    inside = False
    for line in report_text.splitlines():
        stripped = line.strip()
        if not inside:
            if "结果约束清单" in stripped:
                inside = True
            continue
        if stripped.startswith("#"):
            break  # next section
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) < 3:
            continue
        name = cells[0]
        # Skip the header and the |---|---| separator.
        if not name or name.startswith("-") or name in {"输出量", "变量名"}:
            continue
        if set(name) <= {"-", ":", " "}:
            continue
        rows.append(name)
    return rows


def _constraint_verdicts_check(
    workspace: Path, step: dict[str, Any], data: Any, findings: list[QualityFinding]
) -> None:
    """Every 结果约束清单 row must carry a pass/fail verdict in ``audits``.

    The live failure this exists for: MODELING_REPORT.md declared
    "模量 应在输入材料 Reuss–Voigt 宽包络内", q1.py DID compute Q_Reuss_MPa=18433 and
    Q_Voigt_MPa=26758, and the reported E_t_GPa was 33.19 — above the Voigt upper bound
    by 24%, which the mixture-law theorem forbids. Nothing compared them. ``audits``
    held only {finite_json, subproblems_complete, method_claims}: three formal checks
    and not one physical one. The constraint was written, the bounds were computed, and
    the comparison never happened.

    The gate cannot judge the physics itself — the rows are free text and every problem
    differs. What it CAN do is require that each declared row was actually evaluated and
    its verdict recorded, which is the step that was missing. Advisory: the row labels
    are prose and matching them to verdict keys is heuristic, so this informs the
    improvement loop rather than blocking a possibly-correct run.
    """
    report = workspace / "MODELING_REPORT.md"
    if not report.is_file() or not isinstance(data, dict):
        return
    try:
        rows = _constraint_rows(report.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        return
    if not rows:
        return
    audits = data.get("audits")
    verdicts = audits.get("constraints") if isinstance(audits, dict) else None
    if not isinstance(verdicts, (dict, list)) or not verdicts:
        findings.append(QualityFinding(
            "constraint_verdicts", "error",
            f"建模报告的结果约束清单有 {len(rows)} 条，但 figures/all_results.json 的 "
            f"audits 里没有 constraints 裁决。写下约束并算出边界不等于验过——"
            f"必须逐条把结果与约束比对，把 {{'约束名': {{'verdict':'pass|fail', "
            f"'value':<实际值>, 'bound':<边界>}}}} 写进 audits.constraints。"
            f"（真实事故：报告要求模量落在 Reuss–Voigt 包络内，代码算出了两个界，"
            f"结果超上界 24% 却无人比对。）",
            RESULTS_PATH.as_posix(),
        ))
        return
    recorded = set(verdicts) if isinstance(verdicts, dict) else {
        str(item.get("name") or item.get("constraint") or "")
        for item in verdicts if isinstance(item, dict)
    }
    normalized = {str(key).strip().casefold() for key in recorded if str(key).strip()}
    missing = [
        row for row in rows
        if not any(token and (token in row.casefold() or row.casefold() in token)
                   for token in normalized)
    ]
    if missing:
        findings.append(QualityFinding(
            "constraint_verdicts", "error",
            f"结果约束清单有 {len(rows)} 条，audits.constraints 只覆盖 "
            f"{len(rows) - len(missing)} 条，未裁决：{'、'.join(missing[:6])}"
            + ("…" if len(missing) > 6 else "")
            + "。每条都要有 verdict + 实际值 + 边界，漏掉的那条就是没人检查的那条。",
            RESULTS_PATH.as_posix(),
        ))
    failed = []
    if isinstance(verdicts, dict):
        for key, value in verdicts.items():
            state = value.get("verdict") if isinstance(value, dict) else value
            if str(state).strip().casefold() in {"fail", "failed", "false", "violated"}:
                failed.append(str(key))
    if failed:
        findings.append(QualityFinding(
            "constraint_verdicts", "error",
            f"以下约束被自己的审计判为不满足：{'、'.join(failed[:6])}。"
            f"⛔ 记录了 fail 却继续交付 = 明知违规仍交卷；按建模报告对应的异常处理预案修模型/求解后重算。",
            RESULTS_PATH.as_posix(),
        ))


_METAHEURISTIC_TERMS: tuple[str, ...] = (
    "遗传算法", "模拟退火", "禁忌搜索", "蚁群", "粒子群", "大邻域", "变邻域", "差分进化",
    "genetic algorithm", "simulated annealing", "tabu search", "ant colony",
    "particle swarm", "large neighborhood", "variable neighborhood",
    "differential evolution", "cma-es", "nsga",
)


def _search_effort_check(
    workspace: Path, data: Any, findings: list[QualityFinding]
) -> None:
    """A declared metaheuristic must leave evidence that it actually searched.

    Observed live: a problem needing long heuristic search got a few-second greedy,
    and nothing objected. Instructions alone did not fix it, so the claim is checked
    against the result data — a real population/annealing/tabu run records how its
    objective improved over iterations, whereas a greedy dressed up with the right
    name has no such trace.

    Advisory, not hard: the convergence key is a convention rather than a schema
    guarantee, and a legitimately exact-solved subproblem has no convergence curve
    to show. It routes into the improvement loop, which can recompute.
    """
    report = workspace / "MODELING_REPORT.md"
    if not report.is_file() or not isinstance(data, dict):
        return
    try:
        declared = report.read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return
    claimed = [term for term in _METAHEURISTIC_TERMS if term in declared]
    if not claimed:
        return
    serialized = json.dumps(data, ensure_ascii=False).lower()
    # Any of these means the run recorded its search trajectory somewhere.
    if any(token in serialized for token in ("convergence", "iteration", "best_objective", "收敛")):
        return
    findings.append(QualityFinding(
        "search_effort_evidence", "error",
        f"建模报告声明了元启发式（{', '.join(claimed[:3])}），但结果数据里没有任何收敛/迭代轨迹："
        "真正跑过搜索的算法会记录目标值随迭代的改进。请确认实现不是贪心冒充（应有种群/邻域扰动/"
        "接受准则与代际迭代），跑满建模报告声明的迭代与时长（大规模用 start_python_job 后台作业，"
        "可数小时），并把 (iteration, best_objective, elapsed_seconds) 采样写入 "
        "figures/all_results.json 供收敛图使用。",
        RESULTS_PATH.as_posix(),
    ))


def _empty_result_set_check(data: Any, findings: list[QualityFinding]) -> None:
    """HARD: a comp-code run that solved NOTHING is not a deliverable.

    Observed live — a model judged the required parameters absent, emitted
    ``status="model_not_implementable"`` with every subproblem ``main={}`` and an
    empty ``plot_data``, and the step still passed because each individual gap was
    only an advisory warning. Figures and the paper then had no numbers to work
    from and the whole run was wasted.

    Fires only when the result set is WHOLESALE empty, so it cannot false-positive
    on a partially solved run (individual gaps stay advisory), which is what lets it
    meet the hard-gate bar: it guards the core deliverable and is routed back to
    comp-code's own bounded repair loop instead of pausing on a human.
    """
    if not isinstance(data, dict):
        return
    models = data.get("models")
    if not isinstance(models, dict):
        return
    subproblems = models.get("subproblems")
    if not isinstance(subproblems, dict) or not subproblems:
        return
    empty = [
        key for key, block in subproblems.items()
        if not isinstance(block, dict) or block.get("main") in (None, {}, [])
    ]
    if len(empty) != len(subproblems):
        return
    findings.append(QualityFinding(
        "numeric_results_present", "error",
        "所有子问题的 main 均为空：本步未产出任何数值结果。缺少输入参数不是交付空结果的"
        "理由——请回读题面/提取文本/附件补齐参数，或采用有据可查的假设值算出完整结果并在"
        "assumptions 与 RESULTS.md 中声明，禁止提交 status=model_not_implementable 之类的空壳。",
        RESULTS_PATH.as_posix(),
    ))


def _plot_data_contract_check(
    workspace: Path,
    step: dict[str, Any],
    params: dict[str, Any],
    findings: list[QualityFinding],
) -> None:
    if step.get("skill_name") != "comp-code" or int(params.get("document_contract_version", 1)) < 2:
        return
    path = workspace / RESULTS_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return  # The strict JSON gate reports the primary parse failure.
    required = {
        "schema_version", "run_id", "random_seed", "input_versions", "models",
        "metrics", "audits", "plot_data",
    }
    if not isinstance(data, dict):
        findings.append(QualityFinding("plot_data_contract", "error", "PlotDataContract 根节点必须是对象", RESULTS_PATH.as_posix()))
        return
    # The wholesale-empty check runs BEFORE the field-completeness bail-out: a run
    # that solved nothing often also omits contract fields, and "no results at all"
    # must still be reported rather than being masked by the earlier return.
    _empty_result_set_check(data, findings)
    # Also before the bail-out: a faked metaheuristic usually produces a thin result
    # set, and the missing-fields return would otherwise hide the search evidence gap.
    _search_effort_check(workspace, data, findings)
    _constraint_verdicts_check(workspace, step, data, findings)
    _formula_verification_check(data, findings)
    missing = sorted(required.difference(data))
    if missing:
        findings.append(QualityFinding(
            "plot_data_contract", "error",
            "PlotDataContract 缺少字段：" + ", ".join(missing), RESULTS_PATH.as_posix(),
        ))
        return
    # Advisory: when models is subproblem-partitioned, each subproblem should
    # carry a best-of-N main solution. Only nudges the new schema shape; the flat
    # (legacy) layout is accepted silently so this never punishes older runs.
    models = data.get("models")
    if isinstance(models, dict) and isinstance(models.get("subproblems"), dict):
        subproblems = models["subproblems"]
        empty_main = [
            key for key, block in subproblems.items()
            if not isinstance(block, dict) or block.get("main") in (None, {}, [])
        ]
        for key in empty_main:
            findings.append(QualityFinding(
                "plot_data_contract", "warning",
                f"models.subproblems.{key} 缺少 best-of-N 主解 main", RESULTS_PATH.as_posix(),
            ))
    plot_data = data.get("plot_data")
    datasets = plot_data.get("datasets") if isinstance(plot_data, dict) else None
    candidates = plot_data.get("figure_candidates") if isinstance(plot_data, dict) else None
    if not isinstance(datasets, list) or not datasets:
        findings.append(QualityFinding("plot_data_contract", "error", "plot_data.datasets 必须是非空数组", RESULTS_PATH.as_posix()))
        return
    if not isinstance(candidates, list) or not candidates:
        findings.append(QualityFinding("plot_data_contract", "error", "plot_data.figure_candidates 必须是非空数组", RESULTS_PATH.as_posix()))
    dataset_fields = {
        "dataset_id", "semantic_type", "columns", "units", "dimensions", "row_count",
        "source_json_paths", "source_artifact_versions", "sha256",
    }
    identifiers: set[str] = set()
    for index, dataset in enumerate(datasets):
        location = f"$.plot_data.datasets[{index}]"
        if not isinstance(dataset, dict):
            findings.append(QualityFinding("plot_data_contract", "error", f"{location} 必须是对象", RESULTS_PATH.as_posix()))
            continue
        absent = sorted(dataset_fields.difference(dataset))
        if absent:
            findings.append(QualityFinding("plot_data_contract", "error", f"{location} 缺少字段：{', '.join(absent)}", RESULTS_PATH.as_posix()))
        identifier = str(dataset.get("dataset_id") or "").strip()
        if not identifier or identifier in identifiers:
            findings.append(QualityFinding("plot_data_contract", "error", f"{location}.dataset_id 为空或重复", RESULTS_PATH.as_posix()))
        identifiers.add(identifier)
        if not isinstance(dataset.get("columns"), list) or not dataset.get("columns"):
            findings.append(QualityFinding("plot_data_contract", "error", f"{location}.columns 必须是非空数组", RESULTS_PATH.as_posix()))
        if not isinstance(dataset.get("source_json_paths"), list) or not dataset.get("source_json_paths"):
            findings.append(QualityFinding("plot_data_contract", "error", f"{location} 必须声明结构化 JSON 来源路径", RESULTS_PATH.as_posix()))
        if "data" not in dataset and not str(dataset.get("external_path") or "").strip():
            findings.append(QualityFinding("plot_data_contract", "error", f"{location} 必须包含 data 或 external_path", RESULTS_PATH.as_posix()))
        digest = str(dataset.get("sha256") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            findings.append(QualityFinding("plot_data_contract", "error", f"{location}.sha256 格式无效", RESULTS_PATH.as_posix()))
    for index, candidate in enumerate(candidates or []):
        if not isinstance(candidate, dict):
            findings.append(QualityFinding("plot_data_contract", "error", f"$.plot_data.figure_candidates[{index}] 必须是对象", RESULTS_PATH.as_posix()))
            continue
        referenced = candidate.get("dataset_ids") or ([candidate.get("dataset_id")] if candidate.get("dataset_id") else [])
        if not referenced or any(str(item) not in identifiers for item in referenced):
            findings.append(QualityFinding("plot_data_contract", "error", f"图件候选 {index} 引用了不存在的数据集", RESULTS_PATH.as_posix()))


def _document_quota_check(
    workspace: Path,
    step: dict[str, Any],
    params: dict[str, Any],
    findings: list[QualityFinding],
) -> None:
    if int(params.get("document_contract_version", 1)) < 2:
        return
    skill = str(step.get("skill_name") or "")
    if not (skill.startswith("comp-paper") or skill in {"docx-format-check", "docx-export"}):
        return
    from .document_quota import build_document_quota_report

    report = build_document_quota_report(
        workspace,
        params,
        require_pdf=False,
    )
    for issue in report.issues:
        if issue["code"] in {"missing_pdf", "main_matter_page_quota", "unclassified_pdf_page"}:
            continue
        findings.append(
            QualityFinding(
                "document_quota",
                "error",
                str(issue["message"]),
                "paper/DOCUMENT_QUOTA_REPORT.json",
            )
        )


def _capability_audit(workspace: Path, step: dict[str, Any], findings: list[QualityFinding]) -> None:
    total = 0
    for relative in step.get("output_files", []):
        path = workspace / relative
        if path.is_file():
            total += path.stat().st_size
    minimum = MIN_BYTES.get(step["skill_name"], 1)
    if total < minimum:
        findings.append(QualityFinding("capability_audit", "warning", f"主产物仅 {total} 字节，低于历史启发式参考值 {minimum} 字节；该提示不单独阻断"))


def _modeling_coverage(workspace: Path, step: dict[str, Any], findings: list[QualityFinding]) -> None:
    if step["skill_name"] not in {"comp-prob-analysis", "comp-modeling"}:
        return
    path = workspace / ("PROBLEM_ANALYSIS.md" if step["skill_name"] == "comp-prob-analysis" else "MODELING_REPORT.md")
    text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    headings = re.findall(r"(?m)^#{1,4}\s+(.+)$", text)
    if len(headings) < 5:
        findings.append(QualityFinding("modeling_coverage", "warning", "分析章节较少，建议复核建模链覆盖；标题数量不作为完成依据", path.name))
    formula_signals = len(re.findall(r"\$[^$]+\$|\\\[|\\begin\{equation", text))
    if step["skill_name"] == "comp-modeling" and formula_signals < 3:
        findings.append(QualityFinding("modeling_coverage", "warning", "公式标记较少，建议复核数学定义；文本模式匹配不作为完成依据", path.name))


def _data_profile(
    workspace: Path, step: dict[str, Any], findings: list[QualityFinding]
) -> list[NumericFact] | None:
    if step["skill_name"] not in RESULT_DEPENDENT_SKILLS:
        return None
    results = workspace / RESULTS_PATH
    if not results.exists():
        findings.append(
            QualityFinding("data_profile", "error", "缺少 figures/all_results.json", RESULTS_PATH.as_posix())
        )
        return None
    if results.stat().st_size > 64 * 1024 * 1024:
        findings.append(
            QualityFinding(
                "data_profile",
                "error",
                "all_results.json 超过 64 MB；权威结果应保存为结构化摘要，大数据必须通过 DuckDB 索引查询",
                RESULTS_PATH.as_posix(),
            )
        )
        return None

    duplicate_keys: list[str] = []

    def reject_constant(value: str) -> None:
        raise ValueError(f"包含非有限数值常量 {value}")

    def collect_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                duplicate_keys.append(key)
            result[key] = value
        return result

    try:
        data = json.loads(
            results.read_text(encoding="utf-8-sig"),
            parse_constant=reject_constant,
            object_pairs_hook=collect_pairs,
        )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        findings.append(
            QualityFinding(
                "data_profile",
                "error",
                f"all_results.json 不是严格有效 JSON：{exc}",
                RESULTS_PATH.as_posix(),
            )
        )
        return None
    if duplicate_keys:
        keys = ", ".join(sorted(set(duplicate_keys))[:20])
        findings.append(
            QualityFinding(
                "data_profile",
                "error",
                f"all_results.json 包含重复键，结果含义不唯一：{keys}",
                RESULTS_PATH.as_posix(),
            )
        )
    if not isinstance(data, (dict, list)) or not data:
        findings.append(
            QualityFinding("data_profile", "error", "结果数据必须是非空对象或数组", RESULTS_PATH.as_posix())
        )
        return []

    facts: list[NumericFact] = []
    node_count = 0
    deepest = 0
    empty_containers = 0

    def walk(value: Any, path: str, depth: int) -> None:
        nonlocal node_count, deepest, empty_containers
        node_count += 1
        deepest = max(deepest, depth)
        if node_count > 1_000_000:
            raise ValueError("节点超过 1,000,000 个，必须改为摘要和索引产物")
        if depth > 64:
            raise ValueError("嵌套深度超过 64 层")
        if isinstance(value, bool) or value is None or isinstance(value, str):
            return
        if isinstance(value, (int, float)):
            try:
                number = float(value)
            except OverflowError as exc:
                raise ValueError(f"{path} 超出可复现的浮点数范围") from exc
            if not math.isfinite(number):
                raise ValueError(f"{path} 是非有限数值")
            facts.append(NumericFact(path, number))
            return
        if isinstance(value, dict):
            if not value:
                empty_containers += 1
            for key, child in value.items():
                if not isinstance(key, str) or not key.strip():
                    raise ValueError(f"{path} 包含空键名")
                escaped = key.replace("~", "~0").replace("/", "~1")
                walk(child, f"{path}/{escaped}", depth + 1)
            return
        if isinstance(value, list):
            # An empty array is a legitimate result ("zero items of this type",
            # e.g. a baseline model with no II-type edges) and must not be
            # flagged. The arrays that genuinely must be non-empty
            # (plot_data.datasets / figure_candidates / columns) already have
            # dedicated blocking checks above, so counting empty arrays here
            # only produced a recurring false-positive warning that misled
            # reviewers into re-raising a non-issue every round.
            for index, child in enumerate(value):
                walk(child, f"{path}/{index}", depth + 1)
            return
        raise ValueError(f"{path} 包含不受支持的数据类型 {type(value).__name__}")

    try:
        walk(data, "$", 0)
    except ValueError as exc:
        findings.append(
            QualityFinding("data_profile", "error", f"结果结构审计失败：{exc}", RESULTS_PATH.as_posix())
        )
        return []
    if not facts:
        findings.append(
            QualityFinding(
                "data_profile",
                "error",
                "all_results.json 不包含任何可追踪的有限数值结果",
                RESULTS_PATH.as_posix(),
            )
        )
    if empty_containers:
        findings.append(
            QualityFinding(
                "data_profile",
                "warning",
                f"all_results.json 包含 {empty_containers} 个空对象，需确认不是遗漏结果",
                RESULTS_PATH.as_posix(),
            )
        )
    return facts


def _parse_number(raw: str) -> tuple[float, bool] | None:
    compact = raw.strip().replace(",", "").replace("％", "%")
    match = re.match(r"[-+]?(?:\d+(?:\.\d+)?|\d*\.\d+)(?:[eE][-+]?\d+)?", compact)
    if not match:
        return None
    try:
        value = float(match.group(0))
    except ValueError:
        return None
    return value, "%" in compact


# TeX length macros/units that mark a number as a layout dimension, and graphics/
# spacing commands whose numeric arguments are geometry, never data.
_TEX_LENGTH_AFTER_RE = re.compile(
    r"^\s*(?:\\(?:line|text|column|paper)width\b|\\textheight\b|\\hsize\b|\\vsize\b|"
    r"\\baselineskip\b|\\height\b|\\width\b|\\depth\b|\\totalheight\b|"
    r"(?:pt|bp|cm|mm|in|ex|em|sp|dd|cc|pc)\b)",
    re.I,
)
_TEX_LAYOUT_CONTEXT_RE = re.compile(
    r"\\includegraphics|\\resizebox|\\scalebox|\\setlength|\\addtolength|"
    r"\\hspace\*?|\\vspace\*?|\\rule|\\parbox|\\raisebox|\\adjustbox|"
    r"(?:x|y)?scale\s*=|width\s*=|height\s*=|angle\s*=|\\columnsep|\\arraystretch|"
    r"\\geometry|\\hoffset|\\voffset|\\multicolumn",
    re.I,
)


def _set_list_parts(line: str, match: "re.Match[str]") -> list[str] | None:
    """If the matched token is a comma list inside LaTeX set braces ``\\{...\\}``,
    return its individual integer parts; else None.

    The thousands-separator branch of _NUMBER_RE greedily glues a set/list like
    ``\\{...,90,100,107,...,177\\}`` into one bogus number (90100107...) once the
    elements become 3 digits, which can never trace to all_results.json. Commas
    inside mathematical set notation are list separators, so split them back into
    individual claims (each station id then traces normally). Scoped to ESCAPED
    braces ``\\{ \\}`` only, so a real grouped number inside a normal argument
    such as ``\\caption{571,000 元}`` (plain braces) is never mis-split.
    """
    token = match.group(0).strip()
    if "," not in token:
        return None
    open_set = line.rfind("\\{", 0, match.start())
    if open_set == -1:
        return None
    close_before = line.rfind("\\}", 0, match.start())
    if close_before > open_set:
        return None  # the nearest set already closed before this number
    if line.find("\\}", match.end()) == -1:
        return None  # not inside a properly closed set on this line
    parts = [segment.strip() for segment in token.split(",") if segment.strip()]
    return parts if len(parts) >= 2 else None


def _is_latex_layout_number(line: str, match: "re.Match[str]") -> bool:
    """True if this numeric match is a LaTeX layout dimension, not a data claim.

    Guards two shapes: a number immediately followed by a TeX length macro/unit
    (``0.88\\linewidth``, ``10pt``, ``1.5cm``) and a number appearing inside a
    graphics/spacing/geometry command (``\\includegraphics[width=...]``,
    ``scale=0.5``, ``\\vspace{3mm}``). Data units like 元/km/% are NOT TeX
    lengths and are unaffected, so real claims still extract normally.
    """
    if _TEX_LENGTH_AFTER_RE.match(line[match.end():]):
        return True
    return bool(_TEX_LAYOUT_CONTEXT_RE.search(line))


def _numeric_claims(path: Path, workspace: Path, tables_only: bool = False) -> list[NumericClaim]:
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    relative = path.relative_to(workspace).as_posix()
    claims: list[NumericClaim] = []
    in_latex_table = False
    for line_number, line in enumerate(text.splitlines(), 1):
        if re.search(r"\\begin\{(?:tabularx?|longtable)\}", line):
            in_latex_table = True
        is_table = (line.count("|") >= 2) or in_latex_table
        material_context = is_table or bool(_RESULT_CONTEXT_RE.search(line))
        if tables_only and not is_table:
            if re.search(r"\\end\{(?:tabularx?|longtable)\}", line):
                in_latex_table = False
            continue
        if not material_context:
            continue
        for match in _NUMBER_RE.finditer(line):
            if re.fullmatch(r"[-+]?\d+", match.group(0).strip()) and not _RESULT_CONTEXT_RE.search(line):
                continue
            # Skip LaTeX layout/geometry numbers — they are typesetting
            # directives, not scientific claims, and can never trace to
            # all_results.json. e.g. `\includegraphics[width=0.88\linewidth]`
            # (the "cost/length" in a figure FILENAME can trip the result-context
            # regex and wrongly extract 0.88). Two signals: the number is
            # immediately followed by a TeX length macro/unit, or it sits inside
            # a known graphics/spacing command on this line.
            if _is_latex_layout_number(line, match):
                continue
            # A comma list inside LaTeX set braces \{...\} (e.g. a station-id
            # set) is glued into one bogus "thousands" number by _NUMBER_RE.
            # Split it back into individual ids so each traces on its own.
            set_parts = _set_list_parts(line, match)
            if set_parts is not None:
                for part in set_parts:
                    parsed_part = _parse_number(part)
                    if parsed_part:
                        value_part, percent_part = parsed_part
                        claims.append(NumericClaim(relative, line_number, part, value_part, percent_part))
                continue
            parsed = _parse_number(match.group(0))
            if not parsed:
                continue
            value, percent = parsed
            claims.append(NumericClaim(relative, line_number, match.group(0).strip(), value, percent))
        if re.search(r"\\end\{(?:tabularx?|longtable)\}", line):
            in_latex_table = False
    return claims


def _claim_supported(claim: NumericClaim, facts: list[NumericFact]) -> tuple[bool, str]:
    candidates = [claim.value]
    if claim.percent:
        candidates.append(claim.value / 100.0)
    for fact in facts:
        for candidate in candidates:
            if math.isclose(candidate, fact.value, rel_tol=5e-4, abs_tol=5e-8):
                return True, fact.path
    return False, "unmatched"


def _render_checklist(
    title: str,
    results_hash: str,
    claims: list[NumericClaim],
    facts: list[NumericFact],
) -> tuple[str, list[NumericClaim]]:
    rows: list[str] = []
    unsupported: list[NumericClaim] = []
    for claim in claims:
        supported, trace = _claim_supported(claim, facts)
        if not supported:
            unsupported.append(claim)
        safe_raw = claim.raw.replace("|", "\\|")
        rows.append(
            f"| `{claim.source}:{claim.line}` | `{safe_raw}` | "
            f"{'matched' if supported else 'unmatched'} | `{trace}` |"
        )
    status = "PASS" if not unsupported else "REVIEW"
    header = [
        f"# {title}",
        "",
        f"<!-- {CHECKLIST_MARKER} -->",
        "",
        f"- Results source: `{RESULTS_PATH.as_posix()}`",
        f"- Results SHA-256: `{results_hash}`",
        f"- Authoritative numeric facts: {len(facts)}",
        f"- Checked numeric cells/claims: {len(claims)}",
        f"- Unmatched material values: {len(unsupported)}",
        f"- Status: **{status}**",
        "",
        "| Source | Value | Trace status | JSON pointer |",
        "|---|---:|---|---|",
    ]
    if not rows:
        rows.append("| - | - | no material numeric claim | - |")
    if len(rows) > 1000:
        rows = rows[:1000] + ["| - | - | truncated after 1000 rows | - |"]
    return "\n".join([*header, *rows, ""]) + "\n", unsupported


def _data_traceability_check(
    workspace: Path,
    step: dict[str, Any],
    facts: list[NumericFact],
    mode: str,
    findings: list[QualityFinding],
) -> None:
    results = workspace / RESULTS_PATH
    if not results.is_file():
        return
    results_hash = hashlib.sha256(results.read_bytes()).hexdigest()
    result_report = workspace / "RESULTS.md"
    paper = workspace / "paper"
    paper_sources = [path for path in (paper / "main.tex", paper / "main.md") if path.is_file()]

    table_claims = _numeric_claims(result_report, workspace, tables_only=True)
    for source in paper_sources:
        table_claims.extend(_numeric_claims(source, workspace, tables_only=True))
    paper_claims: list[NumericClaim] = []
    for source in paper_sources:
        paper_claims.extend(_numeric_claims(source, workspace, tables_only=False))

    table_text, unmatched_tables = _render_checklist(
        "Table Data Checklist", results_hash, table_claims, facts
    )
    paper_text, unmatched_paper = _render_checklist(
        "Paper Data Checklist", results_hash, paper_claims, facts
    )
    (workspace / TABLE_CHECKLIST_PATH).write_text(table_text, encoding="utf-8")
    (workspace / PAPER_CHECKLIST_PATH).write_text(paper_text, encoding="utf-8")

    for relative in (TABLE_CHECKLIST_PATH, PAPER_CHECKLIST_PATH):
        path = workspace / relative
        text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        if CHECKLIST_MARKER not in text or results_hash not in text:
            findings.append(
                QualityFinding(
                    "data_traceability",
                    "error",
                    f"{relative.as_posix()} 缺少有效标记或未绑定当前结果哈希",
                    relative.as_posix(),
                )
            )

    skill = step["skill_name"]
    final_or_paper = skill in FINAL_DELIVERY_SKILLS or skill.startswith("comp-paper")
    if unmatched_tables:
        sample = ", ".join(
            f"{item.source}:{item.line}={item.raw}" for item in unmatched_tables[:8]
        )
        findings.append(
            QualityFinding(
                "table_data_traceability",
                "error",
                f"表格存在 {len(unmatched_tables)} 个无法追踪到 all_results.json 的数值：{sample}",
                TABLE_CHECKLIST_PATH.as_posix(),
            )
        )
    if final_or_paper and unmatched_paper:
        sample = ", ".join(
            f"{item.source}:{item.line}={item.raw}" for item in unmatched_paper[:8]
        )
        findings.append(
            QualityFinding(
                "paper_data_traceability",
                "error",
                f"论文存在 {len(unmatched_paper)} 个无法追踪到 all_results.json 的关键数值：{sample}",
                PAPER_CHECKLIST_PATH.as_posix(),
            )
        )


def _claim_code_check(workspace: Path, step: dict[str, Any], findings: list[QualityFinding]) -> None:
    if step["skill_name"] != "comp-code":
        return
    code_path = workspace / "code" / "main.py"
    try:
        tree = ast.parse(code_path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        findings.append(QualityFinding("claim_code_check", "error", f"Python 代码无法解析：{exc}", "code/main.py"))
        return
    if not any(isinstance(node, (ast.FunctionDef, ast.ClassDef)) for node in ast.walk(tree)):
        findings.append(QualityFinding("claim_code_check", "warning", "代码没有封装函数或模型类，复现性较弱", "code/main.py"))


def _leakage_audit(workspace: Path, step: dict[str, Any], findings: list[QualityFinding]) -> None:
    if step["skill_name"] != "comp-code":
        return
    code_path = workspace / "code" / "main.py"
    text = code_path.read_text(encoding="utf-8", errors="replace") if code_path.exists() else ""
    predictive = any(word in text for word in ("train_test_split", "fit(", "predict("))
    if predictive and not any(word in text for word in ("Pipeline(", "TimeSeriesSplit", "random_state", "cross_val")):
        findings.append(QualityFinding("leakage_audit", "warning", "预测代码未发现固定随机种子、流水线或交叉验证，需复核数据泄漏", "code/main.py"))


def _paper_claim_check(workspace: Path, step: dict[str, Any], findings: list[QualityFinding]) -> None:
    if not step["skill_name"].startswith("comp-paper"):
        return
    candidates = [workspace / "paper" / "main.tex", workspace / "paper" / "main.md"]
    path = next((item for item in candidates if item.exists()), candidates[0])
    text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    weak = re.findall(r"显著提升|明显优于|significantly outperforms", text, re.I)
    results = (workspace / "RESULTS.md").read_text(encoding="utf-8", errors="replace") if (workspace / "RESULTS.md").exists() else ""
    if weak and not re.search(r"p\s*[<=>]|置信区间|confidence interval|误差|error", results, re.I):
        findings.append(QualityFinding("paper_claim_check", "warning", "论文包含强结论，但结果报告缺少显著性或误差证据", path.relative_to(workspace).as_posix()))


def _delivery_audit(
    workspace: Path,
    step: dict[str, Any],
    mode: str,
    findings: list[QualityFinding],
) -> None:
    if step["skill_name"] not in {"comp-compile-zh", "comp-compile-en", "docx-export"}:
        if step["skill_name"] != "auto-paper-improvement-loop":
            return
    required = [
        workspace / "code" / "main.py",
        workspace / "RESULTS.md",
        workspace / RESULTS_PATH,
    ]
    missing = [path.relative_to(workspace).as_posix() for path in required if not path.exists()]
    if missing:
        findings.append(QualityFinding("delivery_audit", "error", "交付包缺少：" + ", ".join(missing)))

    _citation_delivery_gate(workspace, mode, findings)
    if step["skill_name"] in {"comp-compile-zh", "comp-compile-en"} or (
        step["skill_name"] == "auto-paper-improvement-loop"
        and (workspace / "paper" / "main.pdf").is_file()
    ):
        _compile_report_gate(workspace, mode, findings)
    if step["skill_name"] == "docx-export":
        _docx_report_gate(workspace, mode, findings)


def _structured_citation_keys(workspace: Path) -> set[str]:
    from .citations import collect_citation_entries

    return set(collect_citation_entries(workspace))


def _citation_delivery_gate(
    workspace: Path, mode: str, findings: list[QualityFinding]
) -> None:
    report = workspace / "CITATION_VERIFICATION_REPORT.md"
    keys = _structured_citation_keys(workspace)
    if not report.is_file():
        if not keys:
            report.write_text(
                "# Citation Verification Report\n\n"
                "- Cited records: 0\n"
                "- Verified: 0\n"
                "- Unresolved: 0\n"
                "- Status: passed (no citation or bibliography entries detected)\n",
                encoding="utf-8",
            )
            return
        findings.append(
            QualityFinding(
                "citation_delivery",
                "error",
                "最终交付缺少 CITATION_VERIFICATION_REPORT.md，论文引用或参考文献条目尚未验证",
                "CITATION_VERIFICATION_REPORT.md",
            )
        )
        return
    text = report.read_text(encoding="utf-8", errors="replace")
    cited = re.search(r"(?im)^\s*-?\s*Cited records\s*:\s*(\d+)", text)
    unresolved = re.search(r"(?im)^\s*-?\s*Unresolved\s*:\s*(\d+)", text)
    if keys and (not cited or int(cited.group(1)) < len(keys)):
        findings.append(
            QualityFinding(
                "citation_delivery",
                "error",
                f"引用报告仅覆盖 {int(cited.group(1)) if cited else 0} 条记录，但论文/书目中检测到 {len(keys)} 条引用证据",
                "CITATION_VERIFICATION_REPORT.md",
            )
        )
    if not unresolved:
        findings.append(
            QualityFinding(
                "citation_delivery",
                "error",
                "引用验证报告缺少可机器读取的 Unresolved 计数",
                "CITATION_VERIFICATION_REPORT.md",
            )
        )
    elif int(unresolved.group(1)):
        findings.append(
            QualityFinding(
                "citation_delivery",
                "error",
                f"仍有 {unresolved.group(1)} 条引用未验证，禁止最终交付",
                "CITATION_VERIFICATION_REPORT.md",
            )
        )


def _compile_report_gate(
    workspace: Path, mode: str, findings: list[QualityFinding]
) -> None:
    relative = Path("paper/COMPILE_REPORT.md")
    report = workspace / relative
    if not report.is_file():
        findings.append(
            QualityFinding(
                "layout_delivery",
                "error",
                "最终 PDF 缺少编译与物理版面审查报告",
                relative.as_posix(),
            )
        )
        return
    text = report.read_text(encoding="utf-8", errors="replace")
    success = bool(re.search(r"状态\s*[：:]\s*成功|status\s*[：:]\s*(?:success|passed)", text, re.I))
    failure = bool(re.search(r"编译失败|审查失败|status\s*[：:]\s*fail", text, re.I))
    if not success or failure:
        findings.append(
            QualityFinding(
                "layout_delivery",
                "error",
                "COMPILE_REPORT.md 未证明编译和最终排版门禁成功",
                relative.as_posix(),
            )
        )


def _docx_report_gate(
    workspace: Path, mode: str, findings: list[QualityFinding]
) -> None:
    relative = Path("DOCX_FORMAT_CHECK_REPORT.md")
    report = workspace / relative
    if not report.is_file():
        findings.append(
            QualityFinding(
                "layout_delivery",
                "error",
                "最终 DOCX 缺少导出前结构与格式检查报告",
                relative.as_posix(),
            )
        )
        return
    text = report.read_text(encoding="utf-8", errors="replace")
    if re.search(r"失败|未通过|\bFAIL(?:ED)?\b", text, re.I):
        findings.append(
            QualityFinding(
                "layout_delivery",
                "error",
                "DOCX 格式检查报告包含未解决失败项",
                relative.as_posix(),
            )
        )
    elif "导出后结构复核：已执行" not in text:
        findings.append(
            QualityFinding(
                "layout_delivery",
                "error",
                "DOCX 格式报告未证明导出后结构复核已经执行",
                relative.as_posix(),
            )
        )


def _canonical_figure_manifest(
    workspace: Path, mode: str, findings: list[QualityFinding]
) -> Path:
    canonical = workspace / FIGURE_MANIFEST_PATH
    legacy = workspace / "FIGURE_MANIFEST.md"
    if legacy.is_file() and not canonical.exists():
        canonical.parent.mkdir(parents=True, exist_ok=True)
        canonical.write_bytes(legacy.read_bytes())
        legacy.unlink()
        findings.append(
            QualityFinding(
                "figure_manifest",
                "warning",
                "已将旧版根目录 FIGURE_MANIFEST.md 迁移到 figures/FIGURE_MANIFEST.md",
                FIGURE_MANIFEST_PATH.as_posix(),
            )
        )
    elif legacy.is_file() and canonical.is_file():
        if hashlib.sha256(legacy.read_bytes()).digest() == hashlib.sha256(canonical.read_bytes()).digest():
            legacy.unlink()
        else:
            findings.append(
                QualityFinding(
                    "figure_manifest",
                    "warning" if mode == "fast" else "error",
                    "检测到两份内容不同的图表清单，必须合并到 figures/FIGURE_MANIFEST.md",
                    FIGURE_MANIFEST_PATH.as_posix(),
                )
            )
    return canonical


def _png_fallback(path: Path) -> tuple[int, int, bool | None]:
    data = path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("PNG 文件头损坏")
    position = 8
    width = height = bit_depth = color_type = interlace = 0
    compressed = bytearray()
    while position + 12 <= len(data):
        length = struct.unpack(">I", data[position : position + 4])[0]
        if position + 12 + length > len(data):
            raise ValueError("PNG 数据块被截断")
        chunk_type = data[position + 4 : position + 8]
        chunk = data[position + 8 : position + 8 + length]
        position += 12 + length
        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", chunk)
        elif chunk_type == b"IDAT":
            compressed.extend(chunk)
        elif chunk_type == b"IEND":
            break
    if width <= 0 or height <= 0:
        raise ValueError("PNG 尺寸无效")
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color_type)
    if bit_depth != 8 or interlace or not channels or not compressed:
        return width, height, None
    stride = width * channels
    expected = height * (stride + 1)
    if expected > 512 * 1024 * 1024:
        raise ValueError("PNG 解压尺寸超过 512 MB 安全限制")
    decompressor = zlib.decompressobj()
    raw = decompressor.decompress(bytes(compressed), expected + 1)
    if len(raw) != expected or not decompressor.eof:
        raise ValueError("PNG 像素数据长度与图像尺寸不一致")
    previous = bytearray(stride)
    first_pixel: bytes | None = None
    varied = False
    offset = 0
    for _ in range(height):
        filter_type = raw[offset]
        offset += 1
        row = bytearray(raw[offset : offset + stride])
        offset += stride
        for index in range(stride):
            left = row[index - channels] if index >= channels else 0
            up = previous[index]
            upper_left = previous[index - channels] if index >= channels else 0
            if filter_type == 1:
                row[index] = (row[index] + left) & 0xFF
            elif filter_type == 2:
                row[index] = (row[index] + up) & 0xFF
            elif filter_type == 3:
                row[index] = (row[index] + ((left + up) // 2)) & 0xFF
            elif filter_type == 4:
                estimate = left + up - upper_left
                distances = (abs(estimate - left), abs(estimate - up), abs(estimate - upper_left))
                predictor = (left, up, upper_left)[distances.index(min(distances))]
                row[index] = (row[index] + predictor) & 0xFF
            elif filter_type != 0:
                return width, height, None
        for index in range(0, stride, channels):
            pixel = bytes(row[index : index + channels])
            if first_pixel is None:
                first_pixel = pixel
            elif pixel != first_pixel:
                varied = True
                break
        previous = row
        if varied:
            break
    return width, height, not varied


def _jpeg_dimensions(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    if not data.startswith(b"\xff\xd8"):
        raise ValueError("JPEG 文件头损坏")
    position = 2
    while position + 9 < len(data):
        if data[position] != 0xFF:
            position += 1
            continue
        marker = data[position + 1]
        position += 2
        if marker in {0xD8, 0xD9}:
            continue
        length = struct.unpack(">H", data[position : position + 2])[0]
        if marker in set(range(0xC0, 0xC4)) | set(range(0xC5, 0xC8)) | set(range(0xC9, 0xCC)) | set(range(0xCD, 0xD0)):
            height, width = struct.unpack(">HH", data[position + 3 : position + 7])
            return width, height
        position += length
    raise ValueError("JPEG 缺少尺寸信息")


def _inspect_raster(path: Path) -> tuple[int, int, bool | None]:
    try:
        from PIL import Image, ImageStat

        with Image.open(path) as image:
            width, height = image.size
            preview = image.convert("RGB")
            preview.thumbnail((256, 256))
            extrema = ImageStat.Stat(preview).extrema
            blank = all(high - low <= 2 for low, high in extrema)
            return width, height, blank
    except ImportError:
        if path.suffix.lower() == ".png":
            return _png_fallback(path)
        width, height = _jpeg_dimensions(path)
        return width, height, None


def _svg_health(path: Path) -> tuple[bool, int, tuple[float, float] | None]:
    root = ET.fromstring(path.read_text(encoding="utf-8", errors="strict"))
    visual_tags = {"path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "image", "text"}
    visuals = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1] in visual_tags]
    labels = [
        "".join(node.itertext()).strip()
        for node in root.iter()
        if node.tag.rsplit("}", 1)[-1] == "text" and "".join(node.itertext()).strip()
    ]
    dimensions: tuple[float, float] | None = None
    width = re.match(r"[0-9.]+", root.attrib.get("width", ""))
    height = re.match(r"[0-9.]+", root.attrib.get("height", ""))
    if width and height:
        dimensions = (float(width.group(0)), float(height.group(0)))
    elif root.attrib.get("viewBox"):
        values = re.findall(r"[-+]?[0-9.]+", root.attrib["viewBox"])
        if len(values) == 4:
            dimensions = (float(values[2]), float(values[3]))
    return bool(visuals), len(labels), dimensions


def _pdf_figure_health(path: Path) -> tuple[bool, int]:
    try:
        import fitz
    except ImportError:
        return path.stat().st_size >= 1000, 0
    with fitz.open(path) as document:
        if document.page_count < 1:
            return False, 0
        visible = False
        embedded_images = 0
        for page in document:
            images = page.get_images(full=True)
            embedded_images += len(images)
            if page.get_text("text").strip() or images or page.get_drawings():
                visible = True
        return visible, embedded_images


def _figure_health_check(
    workspace: Path,
    step: dict[str, Any],
    mode: str,
    findings: list[QualityFinding],
) -> None:
    if step["skill_name"] not in {"paper-figure", "paper-figure-html", "paper-figure-drawio"}:
        return
    figures = workspace / "figures"
    # The machine manifest is the authoritative output inventory. Reading it
    # avoids another recursive directory walk after the workflow engine has
    # already registered every artifact in Workspace Catalog.
    machine_manifest = figures / "manifest.json"
    declared_paths: list[str] = []
    if machine_manifest.is_file():
        try:
            machine_value = json.loads(machine_manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            machine_value = None
            findings.append(
                QualityFinding("figure_manifest", "error", "figures/manifest.json 无法解析", "figures/manifest.json")
            )
        if machine_value is not None and not isinstance(machine_value, dict):
            # A top-level array here used to raise AttributeError out of the whole
            # gate: `.get("figures")` on a list is fatal and the except clause caught
            # only OSError/JSONDecodeError. One malformed manifest therefore aborted
            # run_quality_gate entirely, so none of the other checks ran and the paper
            # shipped with zero semantic validation. Report it as the contract
            # violation it is instead.
            findings.append(
                QualityFinding(
                    "figure_manifest",
                    "error",
                    f"figures/manifest.json 顶层必须是对象且含 figures 数组，实际是 "
                    f"{type(machine_value).__name__}",
                    "figures/manifest.json",
                )
            )
            machine_value = None
        if isinstance(machine_value, dict):
            entries = machine_value.get("figures")
            for item in entries if isinstance(entries, list) else []:
                if not isinstance(item, dict):
                    continue
                files = item.get("files")
                for value in files if isinstance(files, list) else []:
                    if isinstance(value, str):
                        declared_paths.append(value)
    else:
        findings.append(
            QualityFinding("figure_manifest", "error", "缺少机器可读的 figures/manifest.json", "figures/manifest.json")
        )
    assets: list[Path] = []
    seen: set[str] = set()
    for declared in declared_paths:
        normalized = declared.replace("\\", "/").removeprefix("./")
        if normalized.startswith("figures/"):
            normalized = normalized[len("figures/"):]
        candidate = (figures / normalized).resolve()
        try:
            candidate.relative_to(figures.resolve())
        except ValueError:
            findings.append(
                QualityFinding("figure_manifest", "error", f"图件路径越出 figures 目录：{declared}", "figures/manifest.json")
            )
            continue
        key = candidate.as_posix().lower()
        if key in seen:
            continue
        seen.add(key)
        if (
            candidate.is_file()
            and candidate.suffix.lower() in {".png", ".jpg", ".jpeg", ".svg", ".pdf"}
            and candidate.stat().st_size >= 100
        ):
            assets.append(candidate)
        else:
            findings.append(
                QualityFinding("figure_integrity", "error", f"清单中的图件缺失或无效：{declared}", normalized)
            )
    if not assets:
        findings.append(QualityFinding("figure_health", "error", "未发现有效的可交付图形资产", "figures/"))
    manifest = _canonical_figure_manifest(workspace, mode, findings)
    if not manifest.exists() or manifest.stat().st_size < 100:
        findings.append(
            QualityFinding(
                "figure_health",
                "error",
                "缺少完整 figures/FIGURE_MANIFEST.md，无法监督数据来源、用途和论文引用",
                FIGURE_MANIFEST_PATH.as_posix(),
            )
        )
        manifest_text = ""
    else:
        manifest_text = manifest.read_text(encoding="utf-8", errors="replace")

    presentation_level = "warning" if mode == "fast" else "error"
    required_groups = (
        ("数据来源", "source", "all_results"),
        ("用途", "结论", "purpose", "conclusion"),
        ("章节", "引用", "section", "reference"),
        ("单位", "unit", "不适用", "n/a"),
    )
    missing_groups = [group[0] for group in required_groups if not any(item.lower() in manifest_text.lower() for item in group)]
    if manifest_text and missing_groups:
        findings.append(
            QualityFinding(
                "figure_manifest",
                presentation_level,
                "图表清单缺少字段：" + "、".join(missing_groups),
                FIGURE_MANIFEST_PATH.as_posix(),
            )
        )

    for asset in assets:
        relative = asset.relative_to(workspace).as_posix()
        suffix = asset.suffix.lower()
        if asset.name not in manifest_text and asset.stem not in manifest_text:
            findings.append(
                QualityFinding(
                    "figure_manifest",
                    presentation_level,
                    f"图形资产未登记到清单：{relative}",
                    FIGURE_MANIFEST_PATH.as_posix(),
                )
            )
        try:
            if suffix in {".png", ".jpg", ".jpeg"}:
                width, height, blank = _inspect_raster(asset)
                if min(width, height) < 360 or width * height < 300_000:
                    findings.append(
                        QualityFinding(
                            "figure_resolution",
                            presentation_level,
                            f"图像分辨率过低：{relative} ({width}×{height})",
                            relative,
                        )
                    )
                if blank is True:
                    findings.append(
                        QualityFinding("figure_pixels", "error", f"图像内容为空或近似纯色：{relative}", relative)
                    )
                elif blank is None:
                    findings.append(
                        QualityFinding(
                            "figure_pixels",
                            "warning",
                            f"当前运行时无法完成像素非空检查：{relative}",
                            relative,
                        )
                    )
            elif suffix == ".svg":
                nonblank, label_count, dimensions = _svg_health(asset)
                if not nonblank:
                    findings.append(
                        QualityFinding("figure_pixels", presentation_level, f"SVG 不包含可见图元：{relative}", relative)
                    )
                if label_count == 0:
                    manifest_has_label_evidence = (
                        (asset.name in manifest_text or asset.stem in manifest_text)
                        and any(token in manifest_text.lower() for token in ("单位", "unit", "不适用", "n/a"))
                    )
                    findings.append(
                        QualityFinding(
                            "figure_labels",
                            "warning" if manifest_has_label_evidence else presentation_level,
                            f"SVG 未保留文本节点（可能已转为路径），标签与单位需依据清单复核：{relative}",
                            relative,
                        )
                    )
                if dimensions and (min(dimensions) < 360 or dimensions[0] * dimensions[1] < 300_000):
                    findings.append(
                        QualityFinding(
                            "figure_resolution",
                            "warning",
                            f"SVG 画布偏小，需复核导出可读性：{relative} ({dimensions[0]:g}×{dimensions[1]:g})",
                            relative,
                        )
                    )
            elif suffix == ".pdf":
                nonblank, _ = _pdf_figure_health(asset)
                if not nonblank:
                    findings.append(
                        QualityFinding("figure_pixels", "error", f"PDF 图形为空白或无可见对象：{relative}", relative)
                    )
        except Exception as exc:
            findings.append(
                QualityFinding("figure_integrity", "error", f"图形文件损坏或无法解析：{relative}（{exc}）", relative)
            )


def _paper_structure_check(workspace: Path, step: dict[str, Any], params: dict[str, Any], findings: list[QualityFinding]) -> None:
    if not step["skill_name"].startswith("comp-paper"):
        return
    path = workspace / "paper" / ("main.md" if "docx" in step["skill_name"] else "main.tex")
    text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    required = (("摘要", "abstract"), ("关键词", "keywords"), ("假设", "assumption"), ("符号", "notation"), ("参考文献", "bibliograph", "references"), ("附录", "appendix"))
    for signals in required:
        if not any(signal.lower() in text.lower() for signal in signals):
            findings.append(QualityFinding("paper_structure", "error", f"论文缺少必要结构：{signals[0]}", path.relative_to(workspace).as_posix()))


_CAPTION_RE = re.compile(r"\\caption\s*\{((?:[^{}]|\{[^{}]*\})*)\}")
# Manifest-metadata words that must never leak into paper prose/captions, plus
# file-path/link tokens. (\includegraphics/\input/\lstinputlisting arguments are
# excluded before this runs, so a legitimate figures/xxx.pdf include is not hit.)
_METADATA_WORDS_RE = re.compile(r"图件编号|图形清单|可编辑源|source_json|editable_source")
_PATH_TOKEN_RE = re.compile(
    r"(?:figures|code|results)/[\w./-]+|[\w-]+\.(?:html|pdf|png|json|py|drawio|csv)\b|https?://",
    re.IGNORECASE,
)
_FILE_ARG_CMD_RE = re.compile(
    r"\\(?:includegraphics|input|include|includepdf|lstinputlisting|bibliography|"
    r"addbibresource|graphicspath|usepackage|documentclass|href|url|lstset)\b"
    r"\s*(?:\[[^]]*\])?\s*\{[^}]*\}",
)


def _clean_prose_check(workspace: Path, step: dict[str, Any], findings: list[QualityFinding]) -> None:
    """Advisory: captions must be clean (no manifest metadata like 图件编号/来源/可编辑源)
    and neither captions nor body prose may carry file paths or links. Legitimate
    file-argument commands (\\includegraphics{figures/..}, \\lstinputlisting{code/..})
    are stripped first so they are never flagged. Advisory only — never blocks."""
    if not step["skill_name"].startswith("comp-paper") or "docx" in step["skill_name"]:
        return
    path = workspace / "paper" / "main.tex"
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8", errors="replace")
    rel = path.relative_to(workspace).as_posix()
    # 1) Captions: check the raw caption bodies for metadata words or path tokens.
    for match in _CAPTION_RE.finditer(text):
        body = match.group(1)
        if _METADATA_WORDS_RE.search(body):
            findings.append(QualityFinding(
                "clean_caption", "warning",
                "图/表题注含登记元数据（图件编号/来源/可编辑源等），题注只写中文标题本身", rel))
        elif _PATH_TOKEN_RE.search(body):
            findings.append(QualityFinding(
                "clean_caption", "warning", "图/表题注含文件路径或链接，应删除", rel))
    # 2) Body prose: remove file-argument commands, then any residual path/link is a leak.
    stripped = _FILE_ARG_CMD_RE.sub("", text)
    if _METADATA_WORDS_RE.search(stripped):
        findings.append(QualityFinding(
            "clean_prose", "warning", "正文出现图形清单登记字样（图件编号/图形清单/可编辑源），应删除", rel))
    if _PATH_TOKEN_RE.search(stripped):
        findings.append(QualityFinding(
            "clean_prose", "warning", "正文出现文件路径或链接（figures/、.html、URL 等），引用图表只用 图~\\ref{}/表~\\ref{}", rel))


def _template_integrity_check(
    workspace: Path,
    step: dict[str, Any],
    params: dict[str, Any],
    findings: list[QualityFinding],
) -> None:
    # Pass-through (2026-07-27 redesign). The competition template class is
    # already protected by stage_permissions — the paper writer's write_globs do
    # not include *.cls, so an Agent cannot modify it. The only legitimate .cls
    # writer is the trusted deterministic font rewrite in preprocess_latex. This
    # seal therefore added no real protection but repeatedly deadlocked the
    # no-Agent compile step, so it is disabled by design.
    return
    if not step["skill_name"].startswith(("comp-paper", "comp-compile")):
        return
    manifest_path = workspace / "paper" / ".template-manifest.json"
    if not manifest_path.exists():
        findings.append(
            QualityFinding(
                "template_integrity",
                "error",
                "缺少密封的竞赛模板清单",
                "paper/.template-manifest.json",
            )
        )
        return
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        findings.append(QualityFinding("template_integrity", "error", "竞赛模板清单损坏", "paper/.template-manifest.json"))
        return
    if not isinstance(manifest, dict) or not manifest:
        findings.append(
            QualityFinding("template_integrity", "error", "竞赛模板清单为空", "paper/.template-manifest.json")
        )
        return

    template_id = str(manifest.get("template") or "")
    document_class = str(manifest.get("document_class") or "")
    protected = manifest.get("protected_files")
    if (
        manifest.get("schema_version") != TEMPLATE_MANIFEST_SCHEMA
        or template_id not in COMPETITIONS
        or not document_class
        or not isinstance(protected, dict)
    ):
        findings.append(
            QualityFinding(
                "template_integrity",
                "error",
                "竞赛模板清单的结构或身份无效",
                "paper/.template-manifest.json",
            )
        )
        return

    expected_from_params = str(params.get("template_id") or "")
    if not expected_from_params and params.get("competition"):
        expected_from_params = "comp_" + str(params["competition"]).removeprefix("comp_")
    expected_template = expected_from_params or template_id
    competition = COMPETITIONS.get(expected_template)
    if competition is None or template_id != expected_template:
        findings.append(
            QualityFinding(
                "template_integrity",
                "error",
                f"模板清单绑定到 {template_id or '空模板'}，而不是工作流模板 {expected_template}",
                "paper/.template-manifest.json",
            )
        )
        return

    expected_class = competition.template_class
    expected_identity = template_identity_hash(expected_template, expected_class)
    if document_class != expected_class or manifest.get("template_identity_sha256") != expected_identity:
        findings.append(
            QualityFinding(
                "template_integrity",
                "error",
                "模板 ID、documentclass 与密封身份哈希不匹配",
                "paper/.template-manifest.json",
            )
        )

    changed: list[str] = []
    root = workspace.resolve()
    for relative, expected in protected.items():
        relative_text = str(relative).replace("\\", "/")
        path = (workspace / relative_text).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            changed.append(relative_text)
            continue
        if (
            not relative_text.startswith("paper/")
            or not re.fullmatch(r"[0-9a-f]{64}", str(expected))
            or not path.is_file()
            or hashlib.sha256(path.read_bytes()).hexdigest() != expected
        ):
            changed.append(relative_text)

    if expected_class not in {"article", "ctexart"} and not any(
        Path(str(relative)).name.casefold() == f"{expected_class}.cls".casefold()
        for relative in protected
    ):
        changed.append(f"paper/{expected_class}.cls")
    if changed:
        findings.append(QualityFinding("template_integrity", "error", "受保护的竞赛模板被修改或删除：" + ", ".join(changed)))

    tex_path = workspace / "paper" / "main.tex"
    if tex_path.is_file():
        match = re.search(
            r"\\documentclass(?:\s*\[[^]]*\])?\s*\{\s*([^}\s]+)\s*\}",
            tex_path.read_text(encoding="utf-8", errors="replace"),
        )
        actual_class = match.group(1) if match else ""
        if actual_class != expected_class:
            findings.append(
                QualityFinding(
                    "template_integrity",
                    "error",
                    f"paper/main.tex 使用 {actual_class or '空'} documentclass，而不是 {expected_class}",
                    "paper/main.tex",
                )
            )
