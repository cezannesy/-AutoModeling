from __future__ import annotations

from pathlib import Path

from amodeling.services.paths import existing_workspace_path
from amodeling.services.policy import policy_for_step
from amodeling.services.skill_triggers import (
    SKILL_LIBRARY_DIR,
    _library_capabilities,
    capability_brief,
)
from amodeling.services.template_assets import stage_skill_library


def test_library_bundled_with_expected_capabilities():
    caps = _library_capabilities()
    # High-value MODA-relevant playbooks the workflow previously lacked.
    for name in ("proof-writer", "research-lit", "paper-plan", "novelty-check", "result-to-claim"):
        assert name in caps, f"missing bundled playbook: {name}"


def test_stage_copies_text_only_into_hidden_dir(tmp_path: Path):
    n = stage_skill_library(tmp_path)
    assert n > 0
    lib = tmp_path / ".skill-library"
    assert (lib / "proof-writer" / "SKILL.md").is_file()
    # Text-only: no fonts/pdf leaked in from the 153MB mirror.
    assert not any(p.suffix.lower() in {".ttf", ".ttc", ".pdf", ".cls"} for p in lib.rglob("*"))
    # Provenance/license header is present on a playbook.
    head = (lib / "proof-writer" / "SKILL.md").read_text(encoding="utf-8")[:400]
    assert "MAS SKILL REFERENCE" in head and "License" in head
    # Idempotent: staging again yields the same count and content.
    assert stage_skill_library(tmp_path) == n


def test_every_step_policy_can_read_the_library(tmp_path: Path):
    stage_skill_library(tmp_path)
    rel = f"{SKILL_LIBRARY_DIR}/proof-writer/SKILL.md"
    for skill in ("comp-modeling", "comp-code", "comp-paper-zh", "comp-compile-zh"):
        policy = policy_for_step(skill)
        assert policy.can_read(rel), f"{skill} cannot read {rel}"


def test_sandboxed_read_resolves_hidden_library_path(tmp_path: Path):
    # The read tools must resolve a dot-prefixed library path (precedent: .mas/**).
    stage_skill_library(tmp_path)
    rel, resolved = existing_workspace_path(tmp_path, f"{SKILL_LIBRARY_DIR}/proof-writer/SKILL.md")
    assert resolved.is_file()
    assert resolved.read_text(encoding="utf-8", errors="replace").strip()


def test_capability_brief_points_at_playbook_for_paper_writer(tmp_path: Path):
    # comp-paper-zh integrates paper-plan/result-to-claim/research-lit — all have
    # playbooks, so once the library is staged the brief must tell the agent where
    # to read them on demand.
    stage_skill_library(tmp_path)
    workflow = {"id": "wf", "params": {}, "template": "comp_cumcm", "steps": [], "workspace_dir": str(tmp_path)}
    step = {"skill_name": "comp-paper-zh", "output_files": ["paper/main.tex"]}
    brief = capability_brief(workflow, step)
    assert SKILL_LIBRARY_DIR in brief
    assert "paper-plan/SKILL.md" in brief or "research-lit/SKILL.md" in brief
    assert "read_file" in brief


def test_capability_brief_omits_pointer_when_library_not_staged(tmp_path: Path):
    # Regression (old workflows): with no workspace/.skill-library staged, the brief
    # must NOT emit a dangling pointer (which made read_file raise FileNotFoundError).
    # The capability is still named; only the on-demand pointer is suppressed.
    workflow = {"id": "wf", "params": {}, "template": "comp_cumcm", "steps": [], "workspace_dir": str(tmp_path)}
    step = {"skill_name": "comp-paper-zh", "output_files": ["paper/main.tex"]}
    brief = capability_brief(workflow, step)
    assert f"{SKILL_LIBRARY_DIR}/paper-plan/SKILL.md" not in brief
    assert "paper-plan" in brief  # capability still surfaced by name
