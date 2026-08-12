from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ..skills import SKILL_DIR, load_skill, load_skill_manifest


CATALOG_POLICY_PATH = SKILL_DIR / "catalog.yaml"
PROVENANCE_PATH = SKILL_DIR / "provenance.json"
LICENSE_PATH = SKILL_DIR / "LICENSE"


QUALITY_ISSUE_LIST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "issues"],
    "properties": {
        "summary": {"type": "string"},
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["severity", "category", "evidence", "suggestion"],
                "properties": {
                    "severity": {"enum": ["P0", "P1", "P2", "P3"]},
                    "category": {"type": "string"},
                    "file_path": {"type": ["string", "null"]},
                    "evidence": {"type": "string"},
                    "suggestion": {"type": "string"},
                },
            },
        },
    },
}


def compiled_skill(name: str, provider_group: str) -> dict[str, Any]:
    manifest = load_skill_manifest(name)
    body = load_skill(name)
    subagents = []
    for definition in manifest.subagents:
        value = asdict(definition)
        value["declared_phase"] = value["phase"]
        value["phase"] = (
            "pre_candidate" if value["phase"] == "pre_candidate" else "post_gate"
        )
        value["runtime_kind"] = (
            "claude_native_subagent" if provider_group == "claude" else "codex_declared_thread"
        )
        value["event_origin"] = "sdk_native" if provider_group == "claude" else "mas_runtime"
        value["output_format"] = definition.output_format
        subagents.append(value)
    payload = {
        "schema_version": 1,
        "provider_group": provider_group,
        "id": manifest.id,
        "version": manifest.version,
        "root_role": manifest.role,
        "instructions": body,
        "inputs": list(manifest.inputs),
        "outputs": list(manifest.outputs),
        "required_tools": list(manifest.required_tools),
        "read_globs": list(manifest.read_globs),
        "write_globs": list(manifest.write_globs),
        "execute_globs": list(manifest.execute_globs),
        "failure_conditions": list(manifest.failure_conditions),
        "subagents": subagents,
        "provenance": {
            "origin": "mas_clean_room",
            "license": "LicenseRef-AModeling-MAS-Skills",
            "encrypted_payload_imported": False,
            "external_assets": [],
        },
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    payload["catalog_hash"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return payload


def compile_catalog(output_dir: Path) -> dict[str, Any]:
    # Documentation files live beside Skills but are not executable policy.
    # Only Markdown documents with a real Skill frontmatter id enter a catalog.
    skills: list[str] = []
    for path in sorted(SKILL_DIR.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---\n"):
            continue
        manifest = load_skill_manifest(path.stem)
        if manifest.id == path.stem:
            skills.append(path.stem)
    import yaml

    policy = yaml.safe_load(CATALOG_POLICY_PATH.read_text(encoding="utf-8"))
    provenance = json.loads(PROVENANCE_PATH.read_text(encoding="utf-8"))
    if not LICENSE_PATH.is_file():
        raise ValueError("The MAS Skill catalog requires an explicit license file")
    if any(
        provenance.get(key)
        for key in (
            "encrypted_payloads_included", "unlicensed_mirror_content_included",
            "third_party_fonts_included", "unaudited_executables_included",
        )
    ):
        raise ValueError("Unsafe or unlicensed assets cannot enter the production Skill catalog")
    catalog: dict[str, Any] = {
        "schema_version": 2,
        "providers": {},
        "capability_policy": policy,
        "provenance": provenance,
        "license_sha256": hashlib.sha256(LICENSE_PATH.read_bytes()).hexdigest(),
    }
    for provider in ("openai", "claude"):
        provider_dir = output_dir / provider
        provider_dir.mkdir(parents=True, exist_ok=True)
        entries = []
        for name in skills:
            entry = compiled_skill(name, provider)
            (provider_dir / f"{name}.json").write_text(
                json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            entries.append({"id": name, "version": entry["version"], "hash": entry["catalog_hash"]})
        catalog["providers"][provider] = entries
    encoded = json.dumps(catalog, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    catalog["catalog_id"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    (output_dir / "catalog.json").write_text(
        json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return catalog
