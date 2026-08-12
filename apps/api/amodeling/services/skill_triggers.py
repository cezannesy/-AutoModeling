from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
from typing import Any

from ..database import db


# Workspace-relative root where stage_skill_library() copies the read-only
# playbooks. Dot-prefixed so it stays OUT of the workspace catalog / official
# artifacts view / version hash (like .mas/**), while remaining readable by the
# sandboxed read tools on an exact path (precedent: .mas/revisions/**).
SKILL_LIBRARY_DIR = ".skill-library"


@lru_cache(maxsize=1)
def _library_capabilities() -> frozenset[str]:
    """Capability names that have a bundled reference playbook (SKILL.md).

    Read once from the packaged library next to this module. Names here get a
    "detailed playbook available" pointer appended to their capability brief so
    the Agent can pull the deep guidance on demand instead of it living in every
    prompt.
    """
    root = Path(__file__).resolve().parent.parent / "skill_library"
    if not root.is_dir():
        return frozenset()
    names = {
        entry.name
        for entry in root.iterdir()
        if entry.is_dir() and not entry.name.startswith("_") and (entry / "SKILL.md").is_file()
    }
    return frozenset(names)


@dataclass(frozen=True)
class SkillTriggerContext:
    template: str
    params: dict[str, Any]
    stage_handoff: dict[str, Any]
    artifact_schema: dict[str, Any]
    gate_results: tuple[dict[str, Any], ...]
    citations: tuple[dict[str, Any], ...]
    processes: tuple[dict[str, Any], ...]
    domain_tags: frozenset[str]


def triggered_skills(context: SkillTriggerContext) -> tuple[str, ...]:
    """Resolve optional capabilities from deterministic evidence only."""
    result: set[str] = set()
    params = context.params
    handoff = context.stage_handoff
    schema = context.artifact_schema
    tags = {tag.lower() for tag in context.domain_tags}
    output_format = str(params.get("output_format") or "pdf").lower()

    if "stats" in context.template or bool(params.get("statistical_modeling")):
        result.add("comp-stats-topic")
    if output_format == "docx":
        result.update(("docx-format-check", "paper-write-docx"))
        if bool(params.get("reference_template")):
            result.add("docx-template-map")
    unresolved = [row for row in context.citations if row.get("status") != "verified"]
    if unresolved or int(params.get("minimum_references") or 0) > len(context.citations):
        result.add("literature-review")
    if tags.intersection({"communication", "wireless", "network", "satellite"}):
        result.add("comm-lit-review")
    if bool(params.get("autonomous_topic")) or bool(handoff.get("novelty_claims")):
        result.add("novelty-check")
    if handoff.get("proof_obligations"):
        result.add("proof-writer")
    if handoff.get("ablation_claims"):
        result.add("ablation-planner")
    if handoff.get("experiment_matrix"):
        result.add("experiment-plan")
        if handoff.get("experiment_approved"):
            result.add("run-experiment")
    if any(row.get("status") == "running" for row in context.processes):
        result.add("monitor-experiment")
    if schema.get("training_metrics"):
        result.add("training-check")
    if handoff.get("design_space") and handoff.get("tuning_set"):
        result.add("dse-loop")
    if schema.get("method_illustration_required"):
        result.add("paper-illustration")
    if str(params.get("diagram_format") or "html").lower() == "mermaid":
        result.add("mermaid-diagram")
    if any(row.get("severity") in {"P0", "P1"} for row in context.gate_results):
        result.add("auto-review-loop")
        result.add("rebuttal")
    if not bool(params.get("skip_improvement_loop", False)):
        result.add("auto-paper-improvement-loop")
    return tuple(sorted(result))


STEP_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "comp-prob-analysis": ("assets-inventory", "research-lit", "arxiv"),
    "comp-stats-topic": ("assets-inventory", "research-lit", "arxiv", "research-refine"),
    "comp-modeling": ("result-to-claim", "research-refine"),
    "comp-code": ("analyze-results", "result-to-claim"),
    "paper-figure": ("analyze-results", "paper-plan", "humanize-ai-text"),
    "paper-figure-html": ("paper-plan", "humanize-ai-text"),
    "paper-figure-drawio": ("paper-plan", "humanize-ai-text"),
    "comp-paper-zh": ("paper-plan", "paper-write", "result-to-claim", "research-lit", "humanize-ai-text"),
    "comp-paper-en": ("paper-plan", "paper-write", "result-to-claim", "research-lit", "humanize-ai-text"),
    "comp-paper-zh-docx": ("paper-plan", "paper-write", "result-to-claim", "research-lit", "humanize-ai-text"),
    "comp-paper-en-docx": ("paper-plan", "paper-write", "result-to-claim", "research-lit", "humanize-ai-text"),
}


# Conditional evidence may be workflow-wide, but capabilities are injected only
# into the step that can act on them.  This prevents every root turn from carrying
# unrelated DOCX, experiment, diagram, and paper-improvement instructions.
CONDITIONAL_STEP_SCOPE: dict[str, frozenset[str]] = {
    "comp-stats-topic": frozenset({"comp-stats-topic"}),
    "docx-template-map": frozenset({"comp-paper-zh-docx", "comp-paper-en-docx", "docx-format-check"}),
    "docx-format-check": frozenset({"docx-format-check", "docx-export"}),
    "paper-write-docx": frozenset({"comp-paper-zh-docx", "comp-paper-en-docx"}),
    "literature-review": frozenset({"comp-prob-analysis", "comp-stats-topic", "comp-paper-zh", "comp-paper-en", "comp-paper-zh-docx", "comp-paper-en-docx"}),
    "comm-lit-review": frozenset({"comp-prob-analysis", "comp-stats-topic", "comp-paper-zh", "comp-paper-en", "comp-paper-zh-docx", "comp-paper-en-docx"}),
    "novelty-check": frozenset({"comp-stats-topic", "comp-paper-zh", "comp-paper-en", "comp-paper-zh-docx", "comp-paper-en-docx"}),
    "proof-writer": frozenset({"comp-modeling", "comp-paper-zh", "comp-paper-en", "comp-paper-zh-docx", "comp-paper-en-docx"}),
    "ablation-planner": frozenset({"comp-modeling", "comp-code"}),
    "experiment-plan": frozenset({"comp-modeling", "comp-code"}),
    "run-experiment": frozenset({"comp-code"}),
    "monitor-experiment": frozenset({"comp-code"}),
    "training-check": frozenset({"comp-code"}),
    "dse-loop": frozenset({"comp-modeling", "comp-code"}),
    "paper-illustration": frozenset({"paper-figure-html", "paper-figure-drawio"}),
    "mermaid-diagram": frozenset({"paper-figure-html"}),
    "auto-review-loop": frozenset({"auto-paper-improvement-loop"}),
    "auto-paper-improvement-loop": frozenset({"auto-paper-improvement-loop"}),
    "rebuttal": frozenset({"auto-paper-improvement-loop"}),
}


CAPABILITY_DIRECTIVES: dict[str, str] = {
    "assets-inventory": "Inventory user inputs by schema, type, unit and provenance before drawing conclusions.",
    "analyze-results": "Use structured result fields and audits; never recover authoritative numbers from prose.",
    "result-to-claim": "Every quantitative claim must cite its JSON path or artifact version and preserve uncertainty qualifiers.",
    "paper-plan": "Maintain an explicit chapter-to-claim-to-figure/table/source map while writing.",
    "paper-write": "Write the competition paper from verified facts, structured results and cited sources only.",
    "research-lit": "Use the controlled academic search tools and add only records returned by them.",
    "arxiv": "Treat preprints as preprints and preserve identifier, title, author and year metadata.",
    "literature-review": "Repair citation coverage with verified, non-duplicated academic sources.",
    "comm-lit-review": "Apply communications-domain terminology and evidence checks only where domain tags require them.",
    "novelty-check": "Separate verified novelty evidence from an unverified novelty claim.",
    "proof-writer": "Discharge every declared proof obligation or mark it unresolved with evidence.",
    "ablation-planner": "Do not claim component contribution without the declared ablation evidence.",
    "experiment-plan": "Use the approved experiment matrix, metrics, seeds and stopping criteria.",
    "run-experiment": "Execute only the approved local experiment plan through authorized tools.",
    "monitor-experiment": "Resume from durable process state; do not duplicate an active experiment.",
    "training-check": "Validate training metrics, splits, seeds and leakage evidence before interpreting results.",
    "dse-loop": "Use only the declared design space and tuning set and preserve trial provenance.",
    "paper-illustration": "Create a method illustration only when data plots cannot express the required concept.",
    "mermaid-diagram": "Keep an editable Mermaid source whose nodes agree with the model and code.",
    "auto-review-loop": "Repair only P0/P1 issues backed by deterministic evidence.",
    "auto-paper-improvement-loop": "Apply incremental paper repairs and re-run only affected gates.",
    "humanize-ai-text": "All authored prose and figure/flowchart text must read as human-written academic work: purge AI tells (inflated significance, filler phrases, AI-vocabulary like delve/凸显/画卷, copula avoidance, forced triplets, figures as sentence subjects) and never expose AI/automation/workflow/agent wording or internal filenames.",
    "research-refine": "Turn a fuzzy modeling approach into a problem-anchored, minimal, elegant method plan: freeze the problem, pick the smallest adequate mechanism, keep one dominant contribution; do not overbuild or lose the original problem.",
    "rebuttal": "When responding to review findings, cover every raised issue, ground each response in verified results/artifacts, and never fabricate or overpromise; concede unresolved points explicitly instead of hand-waving.",
    "comp-stats-topic": "Use the statistical-topic contract instead of inserting the ordinary modeling chain.",
    "docx-template-map": "Map the verified reference template structure without copying unaudited fonts or executables.",
    "docx-format-check": "Validate the generated OOXML structure, styles, page estimate, figures and tables.",
    "paper-write-docx": "Write the paper as structured Markdown for the deterministic DOCX export step.",
}


def _json_object(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def workflow_capabilities(
    workflow: dict[str, Any], step: dict[str, Any]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return mandatory and deterministic conditional capability names.

    This is evidence routing, not a nested workflow and not another model call.
    """
    workspace = Path(workflow["workspace_dir"])
    handoff = _json_object(workspace / ".mas" / "handoffs" / "modeling.json")
    if not handoff:
        handoff = _json_object(workspace / "STAGE_HANDOFF.json")
    artifact_schema = _json_object(workspace / "figures" / "all_results.json")
    citations = tuple(
        db.all(
            "SELECT status,title,year,doi FROM citation_records WHERE workflow_id=?",
            (workflow["id"],),
        )
    )
    gates = tuple(
        db.all(
            "SELECT severity,status,evidence FROM gate_runs WHERE workflow_id=? ORDER BY created_at DESC LIMIT 100",
            (workflow["id"],),
        )
    )
    params = workflow.get("params") or {}
    processes = tuple(params.get("experiment_processes") or ())
    tags = frozenset(str(item) for item in (params.get("domain_tags") or ()))
    triggered = triggered_skills(
        SkillTriggerContext(
            template=str(workflow.get("template") or ""), params=params,
            stage_handoff=handoff, artifact_schema=artifact_schema,
            gate_results=gates, citations=citations, processes=processes,
            domain_tags=tags,
        )
    )
    step_name = str(step.get("skill_name") or "")
    conditional = tuple(
        name for name in triggered
        if step_name in CONDITIONAL_STEP_SCOPE.get(name, frozenset())
    )
    mandatory = STEP_CAPABILITIES.get(str(step.get("skill_name") or ""), ())
    return mandatory, conditional


def capability_brief(workflow: dict[str, Any], step: dict[str, Any]) -> str:
    mandatory, conditional = workflow_capabilities(workflow, step)
    active = tuple(dict.fromkeys((*mandatory, *conditional)))
    if not active:
        return "No additional conditional capability was triggered by deterministic evidence."
    library = _library_capabilities()
    # Only point at a playbook that is actually staged in THIS workspace. Old
    # workflows created before the library feature have no workspace/.skill-library
    # dir; emitting the pointer anyway made read_file raise FileNotFoundError and the
    # agent lost the guidance. (start()/resume() now re-stage, but guard here too so
    # a missing file degrades to "no pointer" instead of a hard read error.)
    workspace_dir = str(workflow.get("workspace_dir") or "")
    workspace = Path(workspace_dir) if workspace_dir else None
    lines = ["Active MAS capabilities (do not start nested workflows):"]
    has_playbook = False
    for name in active:
        directive = CAPABILITY_DIRECTIVES.get(name, "Apply this capability within the current step contract only.")
        source = "conditional" if name in conditional else "integrated"
        pointer = ""
        if name in library and workspace is not None and (workspace / SKILL_LIBRARY_DIR / name / "SKILL.md").is_file():
            has_playbook = True
            pointer = f"  ➜ 详细可操作手册见 `{SKILL_LIBRARY_DIR}/{name}/SKILL.md`，需要时用 read_file 自行调取。"
        lines.append(f"- {name} [{source}]: {directive}{pointer}")
    if has_playbook:
        lines.append(
            f"（`{SKILL_LIBRARY_DIR}/` 是只读参考手册，按需读取以获取该能力的深入做法；"
            "不要照抄其工具名/路径，转换为 MAS 的 MCP 工具与工作区路径执行。）"
        )
    return "\n".join(lines)
