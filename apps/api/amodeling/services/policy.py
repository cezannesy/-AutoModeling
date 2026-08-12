from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Iterable

from ..skills import SkillManifest, load_skill_manifest


SYSTEM_GATE_READ_PATHS = (
    "CITATION_VERIFICATION_REPORT.md",
    "FIGURE_MANIFEST.md",
    "figures/FIGURE_MANIFEST.md",
    "paper/DOCUMENT_QUOTA_REPORT.json",
    "paper/DOCUMENT_QUOTA_REPORT.md",
)

# Every workflow root agent may use the local command tool. Review subagents
# still receive the intersection of this policy and their read-only tool list.
ROOT_TERMINAL_TOOL = "run_command"


class PolicyViolation(PermissionError):
    def __init__(self, skill_name: str, operation: str, target: str) -> None:
        self.skill_name = skill_name
        self.operation = operation
        self.target = target
        super().__init__(f"policy_denied: {skill_name} cannot {operation} {target}")


def _normalize(value: str) -> str:
    normalized = PurePosixPath(value.replace("\\", "/")).as_posix().lstrip("./")
    return "" if normalized == "." else normalized


def _matches(path: str, patterns: Iterable[str]) -> bool:
    relative = _normalize(path)
    for raw_pattern in patterns:
        pattern = _normalize(raw_pattern)
        if not pattern:
            continue
        if pattern.endswith("/") and (relative == pattern[:-1] or relative.startswith(pattern)):
            return True
        if pattern.endswith("/**"):
            root = pattern[:-3].rstrip("/")
            if relative == root or relative.startswith(root + "/"):
                return True
        if fnmatch.fnmatchcase(relative, pattern):
            return True
    return False


@dataclass(frozen=True)
class StepPolicy:
    skill_name: str
    allowed_tools: frozenset[str]
    read_globs: tuple[str, ...]
    write_globs: tuple[str, ...]
    execute_globs: tuple[str, ...]
    required_outputs: tuple[str, ...]
    failure_conditions: tuple[str, ...] = ()

    def can_use_tool(self, name: str) -> bool:
        return name in self.allowed_tools

    def can_read(self, path: str) -> bool:
        return self.can_write(path) or _matches(path, self.read_globs)

    def can_write(self, path: str) -> bool:
        return _matches(path, self.write_globs)

    def can_execute(self, path: str) -> bool:
        return _matches(path, self.execute_globs)

    def require_tool(self, name: str) -> None:
        if not self.can_use_tool(name):
            raise PolicyViolation(self.skill_name, "use tool", name)

    def require_read(self, path: str) -> None:
        if not self.can_read(path):
            raise PolicyViolation(self.skill_name, "read", _normalize(path))

    def require_write(self, path: str) -> None:
        if not self.can_write(path):
            raise PolicyViolation(self.skill_name, "write", _normalize(path))

    def require_execute(self, path: str) -> None:
        if not self.can_execute(path):
            raise PolicyViolation(self.skill_name, "execute", _normalize(path))


SYSTEM_POLICIES: dict[str, dict[str, tuple[str, ...]]] = {
    "comp-compile-zh": {
        "read": ("**",),
        "write": ("paper/**", "CITATION_VERIFICATION_REPORT.md"),
        "execute": (),
        "tools": (),
        "outputs": ("paper/main.pdf", "paper/COMPILE_REPORT.md", "CITATION_VERIFICATION_REPORT.md"),
    },
    "comp-compile-en": {
        "read": ("**",),
        "write": ("paper/**", "CITATION_VERIFICATION_REPORT.md"),
        "execute": (),
        "tools": (),
        "outputs": ("paper/main.pdf", "paper/COMPILE_REPORT.md", "CITATION_VERIFICATION_REPORT.md"),
    },
    "docx-format-check": {
        "read": ("paper/**", "figures/**", "RESULTS.md"),
        "write": ("DOCX_FORMAT_CHECK_REPORT.md", "paper/DOCX_FORMAT_PROFILE.json", "paper/.mas/reference.docx"),
        "execute": (),
        "tools": (),
        "outputs": ("DOCX_FORMAT_CHECK_REPORT.md", "paper/DOCX_FORMAT_PROFILE.json"),
    },
    "docx-export": {
        "read": ("paper/**", "figures/**", "DOCX_FORMAT_CHECK_REPORT.md"),
        "write": ("paper/main.docx", "paper/DOCX_FORMAT_PROFILE.json", "paper/.mas/reference.docx", "DOCX_FORMAT_CHECK_REPORT.md", "CITATION_VERIFICATION_REPORT.md"),
        "execute": (),
        "tools": (),
        "outputs": ("paper/main.docx", "paper/DOCX_FORMAT_PROFILE.json", "DOCX_FORMAT_CHECK_REPORT.md", "CITATION_VERIFICATION_REPORT.md"),
    },
}


def _policy_from_manifest(manifest: SkillManifest) -> StepPolicy:
    if not manifest.read_globs or not manifest.write_globs:
        raise ValueError(
            f"Skill {manifest.id} 必须声明 read_globs 和 write_globs，不能依赖提示词推断权限"
        )
    return StepPolicy(
        skill_name=manifest.id,
        allowed_tools=frozenset((*manifest.required_tools, ROOT_TERMINAL_TOOL)),
        read_globs=(*manifest.read_globs, *SYSTEM_GATE_READ_PATHS, ".mas/revisions/**", ".skill-library/**"),
        write_globs=(*manifest.write_globs, ".mas/revisions/**"),
        execute_globs=manifest.execute_globs,
        required_outputs=manifest.outputs,
        failure_conditions=manifest.failure_conditions,
    )


def policy_for_step(skill_name: str, declared_outputs: Iterable[str] = ()) -> StepPolicy:
    system = SYSTEM_POLICIES.get(skill_name)
    if system is not None:
        return StepPolicy(
            skill_name=skill_name,
            allowed_tools=frozenset((*system["tools"], ROOT_TERMINAL_TOOL)),
            read_globs=(*system["read"], *SYSTEM_GATE_READ_PATHS, ".skill-library/**"),
            write_globs=system["write"],
            execute_globs=system["execute"],
            required_outputs=system["outputs"],
        )
    try:
        return _policy_from_manifest(load_skill_manifest(skill_name))
    except KeyError:
        outputs = tuple(str(item) for item in declared_outputs)
        write_globs = tuple(
            item.rstrip("/") + "/**" if item.endswith("/") else item for item in outputs
        )
        return StepPolicy(
            skill_name=skill_name,
            allowed_tools=frozenset({ROOT_TERMINAL_TOOL}),
            read_globs=("**",),
            write_globs=write_globs,
            execute_globs=(),
            required_outputs=outputs,
        )
