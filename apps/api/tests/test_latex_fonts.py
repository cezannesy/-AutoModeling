from __future__ import annotations

import json
from pathlib import Path

from amodeling.services.latex_fonts import (
    font_report_markdown,
    resolve_font_plan,
    rewrite_offline_fonts,
    stage_bundled_fonts,
)
from amodeling.services.template_assets import TEMPLATE_ASSET_MAP, stage_template_assets


APPROVED_SYSTEM_FAMILIES = {
    "SimSun",
    "Microsoft YaHei",
    "Times New Roman",
    "Arial",
    "Consolas",
    "Cambria Math",
}


def test_font_plan_requires_exact_approved_system_family_names():
    system = resolve_font_plan(APPROVED_SYSTEM_FAMILIES)
    assert all(choice["source"] == "system" for role, choice in system.items() if role != "math")

    substituted = resolve_font_plan({"NSimSun", "Arial Narrow", "Consolas Extra"})
    assert substituted["chinese_body"]["source"] == "bundled_noto_fallback"
    assert substituted["english_sans"]["font"] == "NotoSansCJKsc-Regular.otf"
    assert substituted["code"]["font"] == "NotoSansMonoCJKsc-Regular.otf"


def test_missing_required_system_fonts_are_reported_without_runtime_staging(tmp_path: Path):
    plan = resolve_font_plan(APPROVED_SYSTEM_FAMILIES - {"Consolas"})
    paper = tmp_path / "paper"
    paper.mkdir()
    try:
        stage_bundled_fonts(paper, plan)
    except RuntimeError as exc:
        assert "Required system fonts" in str(exc)
    else:
        raise AssertionError("missing system fonts must not be silently staged")


def test_rewrite_enforces_approved_font_chain_and_replaces_legacy_block():
    plan = resolve_font_plan(APPROVED_SYSTEM_FAMILIES)
    source = r"""
\RequirePackage[UTF8]{ctex}
\setmainfont{Unknown Commercial Font}
\setsansfont{Unknown Sans}
\setmonofont{Courier New}
\setCJKmainfont[ItalicFont={KaiTi}]{SimSun}
\setCJKfamilyfont{zhli}{LiSu}
\newfontfamily\monaco{MONACO.TTF}
\lstset{basicstyle=\fontspec{Courier New}}
% MAS-BUNDLED-CJK-FONTS v1
\providecommand{\fangsong}{\CJKfamily{fang}}
\endinput
"""
    rewritten = rewrite_offline_fonts(source, class_file=True, include_cjk=True, plan=plan)

    assert "fontset=none" in rewritten
    assert r"\setmainfont{Times New Roman}" in rewritten
    assert r"\setsansfont{Arial}" in rewritten
    assert r"\setmonofont{Consolas}" in rewritten
    assert r"\setCJKmainfont{SimSun}" in rewritten
    assert r"\setCJKmonofont{SimSun}" in rewritten
    assert r"\setCJKfamilyfont{zhli}{Microsoft YaHei}" in rewritten
    assert r"\newfontfamily\monaco{Consolas}" in rewritten
    assert "% MAS-FONT-POLICY v2" in rewritten
    assert "Unknown Commercial Font" not in rewritten
    assert "KaiTi" not in rewritten
    assert "LiSu" not in rewritten
    assert "MONACO.TTF" not in rewritten
    assert "Courier New" not in rewritten

    report = font_report_markdown(plan)
    assert "`system`" in report
    assert "MiKTeX template/default open-source math fonts" in report


def test_template_staging_skips_every_font_extension(tmp_path: Path, monkeypatch):
    template_root = tmp_path / "templates"
    fixture = template_root / "fixture"
    fixture.mkdir(parents=True)
    (fixture / "cumcmthesis.cls").write_text(r"\NeedsTeXFormat{LaTeX2e}\endinput", encoding="utf-8")
    for extension in (".ttf", ".ttc", ".otf"):
        (fixture / f"forbidden{extension}").write_bytes(b"not-a-font")
    monkeypatch.setenv("MAS_TEMPLATE_DIR", str(template_root))
    monkeypatch.setitem(TEMPLATE_ASSET_MAP, "comp_cumcm", "fixture")

    workspace = tmp_path / "workspace"
    copied = stage_template_assets("comp_cumcm", workspace)

    assert "paper/cumcmthesis.cls" in copied
    assert not list(workspace.rglob("*.ttf"))
    assert not list(workspace.rglob("*.ttc"))
    assert not list(workspace.rglob("*.otf"))
    assert not (workspace / "paper" / ".mas-fonts").exists()
    manifest = json.loads((workspace / "paper" / ".template-manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 2
    assert manifest["template"] == "comp_cumcm"
    assert manifest["document_class"] == "cumcmthesis"
    assert manifest["template_identity_sha256"]
    assert manifest["protected_files"]["paper/cumcmthesis.cls"]
