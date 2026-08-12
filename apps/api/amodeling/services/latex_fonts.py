from __future__ import annotations

import os
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

FONT_EXTENSIONS = frozenset({".otf", ".ttf", ".ttc"})
FONT_MARKER = "% MAS-FONT-POLICY v2"
FONT_END_MARKER = "% MAS-FONT-POLICY-END"
LEGACY_FONT_MARKER = "% MAS-BUNDLED-CJK-FONTS v1"
FONT_FILES = frozenset(
    {
        "NotoSansCJKsc-Regular.otf",
        "NotoSansCJKsc-Bold.otf",
        "NotoSansMonoCJKsc-Regular.otf",
        "NotoSerifCJKsc-Regular.otf",
        "NotoSerifCJKsc-Bold.otf",
    }
)

_ROLE_SPECS = (
    ("chinese_body", "中文正文", "SimSun", "NotoSerifCJKsc-Regular.otf", "NotoSerifCJKsc-Bold.otf"),
    ("chinese_heading", "中文标题", "Microsoft YaHei", "NotoSansCJKsc-Regular.otf", "NotoSansCJKsc-Bold.otf"),
    ("english_body", "英文正文", "Times New Roman", "NotoSerifCJKsc-Regular.otf", "NotoSerifCJKsc-Bold.otf"),
    ("english_sans", "英文无衬线", "Arial", "NotoSansCJKsc-Regular.otf", "NotoSansCJKsc-Bold.otf"),
    ("code", "代码", "Consolas", "NotoSansMonoCJKsc-Regular.otf", None),
)


def _fontconfig_binary() -> Path | None:
    located = shutil.which("fc-list")
    return Path(located) if located else None


@lru_cache(maxsize=1)
def installed_font_families() -> frozenset[str]:
    """Return only exact font family names visible to the bundled XeLaTeX."""
    binary = _fontconfig_binary()
    if binary is None:
        return frozenset()
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        result = subprocess.run(
            [str(binary), "-f", "%{family}\n"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
            creationflags=creation_flags,
        )
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    if result.returncode != 0:
        return frozenset()
    families: set[str] = set()
    for line in result.stdout.splitlines():
        families.update(name.strip() for name in line.split(",") if name.strip())
    return frozenset(families)


def resolve_font_plan(available_families: set[str] | frozenset[str] | None = None) -> dict[str, dict[str, Any]]:
    available = installed_font_families() if available_families is None else available_families
    normalized = {family.casefold() for family in available}
    plan: dict[str, dict[str, Any]] = {}
    for role, label, preferred, fallback, fallback_bold in _ROLE_SPECS:
        if not normalized or preferred.casefold() in normalized:
            plan[role] = {
                "label": label,
                "font": preferred,
                "source": "system",
                "files": [],
            }
        else:
            files = [fallback]
            if fallback_bold:
                files.append(fallback_bold)
            plan[role] = {
                "label": label,
                "font": fallback,
                "source": "bundled_noto_fallback",
                "files": files,
                "bold": fallback_bold,
            }
    plan["math"] = {
        "label": "数学",
        "font": "MiKTeX template/default open-source math fonts",
        "source": "miktex_open_source",
        "files": [],
    }
    return plan


def stage_bundled_fonts(paper: Path, plan: dict[str, dict[str, Any]] | None = None) -> list[Path]:
    """Validate that the source build uses installed system fonts only."""
    plan = plan or resolve_font_plan()
    required = {
        filename
        for choice in plan.values()
        if choice["source"] == "bundled_noto_fallback"
        for filename in choice["files"]
    }
    if required:
        raise RuntimeError(
            "Required system fonts are unavailable. Install the documented Windows fonts "
            "or configure XeLaTeX font discovery before compiling."
        )
    return []


def font_report_markdown(plan: dict[str, dict[str, Any]]) -> str:
    lines = [
        "## 字体审计",
        "",
        "仅允许下列系统字体或经许可审计的 Noto 回退；未使用其他本机商业字体。",
        "",
        "| 用途 | 实际字体 | 来源 |",
        "| --- | --- | --- |",
    ]
    for choice in plan.values():
        lines.append(f"| {choice['label']} | {choice['font']} | `{choice['source']}` |")
    return "\n".join(lines)


def _fontset_none(options: str) -> str:
    values = [item.strip() for item in options.split(",") if item.strip()]
    values = [item for item in values if not item.lower().startswith("fontset=")]
    values.append("fontset=none")
    return ",".join(values)


def _font_arguments(choice: dict[str, Any]) -> str:
    if choice["source"] == "system":
        return "{" + choice["font"] + "}"
    options = "Path=.mas-fonts/"
    if choice.get("bold"):
        options += ",BoldFont=" + choice["bold"]
    return f"[{options}]{{{choice['font']}}}"


def _font_block(plan: dict[str, dict[str, Any]], *, class_file: bool, include_cjk: bool) -> str:
    package = r"\RequirePackage{fontspec}" if class_file else r"\usepackage{fontspec}"
    lines = [
        FONT_MARKER,
        package,
        r"\setmainfont" + _font_arguments(plan["english_body"]),
        r"\setsansfont" + _font_arguments(plan["english_sans"]),
        r"\setmonofont" + _font_arguments(plan["code"]),
    ]
    if include_cjk:
        lines.extend(
            (
                r"\RequirePackage{xeCJK}" if class_file else r"\usepackage{xeCJK}",
                r"\setCJKmainfont" + _font_arguments(plan["chinese_body"]),
                r"\setCJKsansfont" + _font_arguments(plan["chinese_heading"]),
                # Consolas is the approved Latin code font, but it has no CJK
                # glyph coverage. xeCJK uses this family for Chinese text in
                # \\ttfamily/listings, so the Chinese body family is the safe
                # system-or-audited-Noto fallback for those glyphs.
                r"\setCJKmonofont" + _font_arguments(plan["chinese_body"]),
                r"\setCJKfamilyfont{song}" + _font_arguments(plan["chinese_body"]),
                r"\setCJKfamilyfont{kai}" + _font_arguments(plan["chinese_body"]),
                r"\setCJKfamilyfont{hei}" + _font_arguments(plan["chinese_heading"]),
                r"\setCJKfamilyfont{fang}" + _font_arguments(plan["chinese_body"]),
                r"\setCJKfamilyfont{zhkai}" + _font_arguments(plan["chinese_body"]),
                r"\setCJKfamilyfont{zhsong}" + _font_arguments(plan["chinese_body"]),
                r"\setCJKfamilyfont{zhhei}" + _font_arguments(plan["chinese_heading"]),
                r"\setCJKfamilyfont{zhli}" + _font_arguments(plan["chinese_heading"]),
                r"\providecommand{\songti}{\CJKfamily{song}}",
                r"\providecommand{\heiti}{\CJKfamily{hei}}",
                r"\providecommand{\kaishu}{\CJKfamily{kai}}",
                r"\providecommand{\fangsong}{\CJKfamily{fang}}",
            )
        )
    lines.append(FONT_END_MARKER)
    return "\n".join(lines)


def _strip_managed_font_blocks(text: str) -> str:
    text = re.sub(
        rf"(?s)\n?{re.escape(FONT_MARKER)}.*?{re.escape(FONT_END_MARKER)}\s*",
        "\n",
        text,
    )
    return re.sub(
        rf"(?s)\n?{re.escape(LEGACY_FONT_MARKER)}.*?"
        r"\\providecommand\{\\fangsong\}\{\\CJKfamily\{fang\}\}\s*",
        "\n",
        text,
    )


def rewrite_offline_fonts(
    text: str,
    *,
    class_file: bool = False,
    include_cjk: bool = True,
    plan: dict[str, dict[str, Any]] | None = None,
) -> str:
    plan = plan or resolve_font_plan()
    text = _strip_managed_font_blocks(text)
    if class_file:
        text = re.sub(r"(?m)^[ \t]*UseMSWordMultipleLineSpacing[ \t]*,?[ \t]*\r?\n", "", text)

    def ctex_command(match: re.Match[str]) -> str:
        command, options, target = match.groups()
        return rf"\{command}[{_fontset_none(options or '')}]{{{target}}}"

    if include_cjk:
        text = re.sub(
            r"\\(documentclass|LoadClass|RequirePackage)(?:\[([^]]*)\])?\{(ctex(?:art|book|rep)?|ctexart|ctexbook|ctexrep)\}",
            ctex_command,
            text,
        )

    command_roles = {
        "main": "chinese_body",
        "sans": "chinese_heading",
        "mono": "code",
    }
    for family, role in command_roles.items():
        replacement = rf"\setCJK{family}font" + _font_arguments(plan[role])
        text = re.sub(
            rf"\\setCJK{family}font(?:\[[^]]*\])?\{{[^}}]+\}}(?:\[[^]]*\])?",
            lambda _: replacement,
            text,
        )

    def family_replacement(match: re.Match[str]) -> str:
        family = match.group(1)
        role = "chinese_heading" if family.lower() in {"hei", "zhhei", "zhli"} else "chinese_body"
        return rf"\setCJKfamilyfont{{{family}}}" + _font_arguments(plan[role])

    text = re.sub(
        r"\\setCJKfamilyfont\{([^}]+)\}(?:\[[^]]*\])?\{[^}]+\}(?:\[[^]]*\])?",
        family_replacement,
        text,
    )
    for command, role in (("main", "english_body"), ("sans", "english_sans"), ("mono", "code")):
        replacement = rf"\set{command}font" + _font_arguments(plan[role])
        text = re.sub(
            rf"\\set{command}font(?:\[[^]]*\])?\{{[^}}]+\}}(?:\[[^]]*\])?",
            lambda _, value=replacement: value,
            text,
        )

    def named_mono_replacement(match: re.Match[str]) -> str:
        return rf"\newfontfamily\{match.group(1)}" + _font_arguments(plan["code"])

    text = re.sub(
        r"\\newfontfamily\\(yaheiconsola|monaco)(?:\[[^]]*\])?\{[^}]+\}(?:\[[^]]*\])?",
        named_mono_replacement,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\\fontspec(?:\[[^]]*\])?\{(?:Courier New|Monaco|YaHei[^}]*)\}",
        lambda _: r"\fontspec" + _font_arguments(plan["code"]),
        text,
        flags=re.IGNORECASE,
    )

    block = _font_block(plan, class_file=class_file, include_cjk=include_cjk) + "\n"
    if class_file:
        marker = r"\endinput"
        return text.replace(marker, block + marker, 1) if marker in text else text + "\n" + block
    marker = r"\begin{document}"
    return text.replace(marker, block + marker, 1) if marker in text else text
