from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


SKILL_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class SubagentDefinition:
    id: str
    display_name: str
    phase: str
    required: bool = True
    read_only: bool = True
    allowed_tools: tuple[str, ...] = ()
    output_format: str = "mas_review_markdown_v1"
    instructions: str = ""
    # "core" reviewers run in every mode; "enhanced" reviewers run only in strict
    # mode. Fast mode keeps hard-defect reviewers (citation, layout, code,
    # numerical, model) and drops the polish reviewers (scientific, competition,
    # assumption). Default core so an unlabeled reviewer always runs.
    tier: str = "core"


@dataclass(frozen=True)
class SkillManifest:
    id: str
    version: str
    role: str
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    required_tools: tuple[str, ...] = ()
    failure_conditions: tuple[str, ...] = ()
    read_globs: tuple[str, ...] = ()
    write_globs: tuple[str, ...] = ()
    execute_globs: tuple[str, ...] = ()
    subagents: tuple[SubagentDefinition, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict, compare=False)


def _skill_document(name: str) -> tuple[dict[str, Any], str]:
    path = SKILL_DIR / f"{name}.md"
    if not path.exists():
        raise KeyError(f"未知 Skill：{name}")
    document = path.read_text(encoding="utf-8")
    if not document.startswith("---\n"):
        return {}, document
    end = document.find("\n---\n", 4)
    if end < 0:
        raise ValueError(f"Skill {name} 的 frontmatter 未闭合")
    metadata = yaml.safe_load(document[4:end]) or {}
    if not isinstance(metadata, dict):
        raise ValueError(f"Skill {name} 的 frontmatter 必须是对象")
    return metadata, document[end + 5 :].lstrip()


def load_skill_manifest(name: str) -> SkillManifest:
    metadata, _ = _skill_document(name)

    def values(key: str) -> tuple[str, ...]:
        raw = metadata.get(key) or []
        if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
            raise ValueError(f"Skill {name} 的 {key} 必须是字符串列表")
        return tuple(item.strip().replace("\\", "/") for item in raw if item.strip())

    manifest_id = str(metadata.get("id") or name)
    if manifest_id != name:
        raise ValueError(f"Skill 文件名 {name} 与 id {manifest_id} 不一致")
    raw_subagents = metadata.get("subagents") or []
    if not isinstance(raw_subagents, list):
        raise ValueError(f"Skill {name} subagents must be a list")
    subagents: list[SubagentDefinition] = []
    seen_roles: set[str] = set()
    for raw in raw_subagents:
        if not isinstance(raw, dict):
            raise ValueError(f"Skill {name} subagent entries must be objects")
        role = str(raw.get("id") or "").strip()
        if not role or role in seen_roles:
            raise ValueError(f"Skill {name} has a missing or duplicate subagent id: {role}")
        seen_roles.add(role)
        tools = raw.get("allowed_tools") or []
        if not isinstance(tools, list) or any(not isinstance(tool, str) for tool in tools):
            raise ValueError(f"Skill {name} subagent {role} allowed_tools must be strings")
        subagents.append(
            SubagentDefinition(
                id=role,
                display_name=str(raw.get("display_name") or role),
                phase=str(raw.get("phase") or "post_candidate"),
                required=bool(raw.get("required", True)),
                read_only=bool(raw.get("read_only", True)),
                allowed_tools=tuple(str(tool) for tool in tools),
                # ``output_schema`` is accepted only for older installed
                # catalogs. It names a local format and is never forwarded to
                # an SDK/API Structured Outputs option.
                output_format=str(
                    raw.get("output_format")
                    or raw.get("output_schema")
                    or "mas_review_markdown_v1"
                ),
                instructions=str(raw.get("instructions") or ""),
                tier="enhanced" if str(raw.get("tier") or "core").strip().lower() == "enhanced" else "core",
            )
        )
    return SkillManifest(
        id=manifest_id,
        version=str(metadata.get("version") or "1.0.0"),
        role=str(metadata.get("role") or "specialist"),
        inputs=values("inputs"),
        outputs=values("outputs"),
        required_tools=values("required_tools"),
        failure_conditions=values("failure_conditions"),
        read_globs=values("read_globs"),
        write_globs=values("write_globs"),
        execute_globs=values("execute_globs"),
        subagents=tuple(subagents),
        metadata=dict(metadata),
    )


def load_skill(name: str) -> str:
    _, body = _skill_document(name)
    return body
