from __future__ import annotations

import os
import shutil
import hashlib
import json
import re
from pathlib import Path

from ..config import settings
from ..templates import COMPETITIONS
from .latex_fonts import FONT_EXTENSIONS, resolve_font_plan, rewrite_offline_fonts


TEMPLATE_ASSET_MAP = {
    "comp_apmcm": "apmcm",
    "comp_apmcm_zh": "apmcm_zh",
    "comp_yangtze": "changsanjiao",
    "comp_cumcm": "cumcm",
    "comp_diangong": "diangongbei",
    "comp_liaoning": "dongsansheng",
    "comp_huashu": "huashubei",
    "comp_huawei": "huawei",
    "comp_huazhong": "huazhong",
    "comp_mathorcup": "mathorcup",
    "comp_mcm": "mcm",
    "comp_shuwei": "shuweibei",
    "comp_stats": "stats",
    "comp_wuyi": "wuyi",
}

TEMPLATE_MANIFEST_SCHEMA = 2


def _skill_library_source() -> Path:
    """Locate the bundled read-only skill reference library.

    Lives at ``amodeling/skill_library`` next to the package, both in source and in
    the packaged core (``resources/api/amodeling/skill_library``). An env override
    aids tests and relocation.
    """
    configured = os.environ.get("MAS_SKILL_LIBRARY_DIR")
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parent.parent / "skill_library"


def stage_skill_library(workspace: Path) -> int:
    """Copy the text-only skill reference library into ``<workspace>/skill-library``.

    These are read-only PLAYBOOKS (MIT ARIS + audit-reference mirror), not
    executable MAS skills. An Agent reads them on demand via the normal
    workspace-sandboxed read tools when a capability directive points at one, so
    the deep guidance never has to sit in every prompt. Idempotent: the target is
    replaced so a re-stage always matches the current bundle. Best-effort — a
    missing library must never block workflow creation.
    """
    source = _skill_library_source()
    if not source.is_dir():
        return 0
    target = workspace / ".skill-library"
    copied = 0
    try:
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        for item in source.rglob("*"):
            if not item.is_file() or item.suffix.lower() not in {".md", ".txt"}:
                continue
            rel = item.relative_to(source)
            dst = target / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dst)
            copied += 1
    except OSError:
        return copied
    return copied


def template_identity_hash(template_id: str, document_class: str) -> str:
    payload = json.dumps(
        {"document_class": document_class, "template": template_id},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _uses_cjk_packages(text: str) -> bool:
    return bool(re.search(r"\\(?:setCJK|CJKfamily|RequirePackage(?:\[[^]]*\])?\{(?:ctex|xeCJK)\})", text))


def stage_template_assets(template_id: str, workspace: Path) -> list[str]:
    """复制模板代码和图像；模板附带的字体文件永不进入项目。"""
    competition = COMPETITIONS.get(template_id)
    if competition is None:
        return []
    paper = workspace / "paper"
    paper.mkdir(parents=True, exist_ok=True)
    folder = TEMPLATE_ASSET_MAP.get(template_id)
    source = settings.template_dir / folder if folder else None
    if folder and (source is None or not source.is_dir()):
        raise FileNotFoundError(f"Template asset directory is missing: {folder}")
    copied: list[str] = []
    for path in source.rglob("*") if source is not None else ():
        if not path.is_file() or path.suffix.lower() in FONT_EXTENSIONS | {".enc"}:
            continue
        relative = path.relative_to(source)
        target = paper / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        copied.append(target.relative_to(workspace).as_posix())
    plan = resolve_font_plan()
    for class_file in paper.rglob("*.cls"):
        original = class_file.read_text(encoding="utf-8", errors="strict")
        rewritten = rewrite_offline_fonts(
            original,
            class_file=True,
            include_cjk=_uses_cjk_packages(original),
            plan=plan,
        )
        class_file.write_text(rewritten, encoding="utf-8")
    manifest = {
        relative: hashlib.sha256((workspace / relative).read_bytes()).hexdigest()
        for relative in copied
        if (workspace / relative).suffix.lower() in {".cls", ".sty", ".cfg", ".def"}
    }
    class_asset = f"{competition.template_class}.cls".casefold()
    if competition.template_class not in {"article", "ctexart"} and not any(
        Path(relative).name.casefold() == class_asset for relative in manifest
    ):
        raise RuntimeError(
            f"Template {template_id} is missing its required document class {competition.template_class}.cls"
        )
    (paper / ".template-manifest.json").write_text(
        json.dumps(
            {
                "schema_version": TEMPLATE_MANIFEST_SCHEMA,
                "template": template_id,
                "document_class": competition.template_class,
                "template_identity_sha256": template_identity_hash(
                    template_id, competition.template_class
                ),
                "protected_files": manifest,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return copied
