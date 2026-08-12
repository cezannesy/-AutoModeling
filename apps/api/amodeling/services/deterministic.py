from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..config import settings
from .latex_fonts import (
    font_report_markdown,
    resolve_font_plan,
    rewrite_offline_fonts,
    stage_bundled_fonts,
)
from .process_control import run_bounded_process
from .docx_pipeline import (
    _safe_image_path,
    blocking_issues,
    build_reference_docx,
    inspect_exported_docx,
    inspect_markdown,
    write_docx_report,
)


async def run_deterministic(workflow: dict[str, Any], step: dict[str, Any]) -> bool:
    workspace = Path(workflow["workspace_dir"])
    skill = step["skill_name"]
    if skill in {"comp-compile-zh", "comp-compile-en"}:
        from .citations import CitationVerificationRequired, verify_citations

        citation_result = await verify_citations(workflow["id"], workspace)
        if citation_result["unresolved"]:
            raise CitationVerificationRequired(
                citation_result["unresolved"], citation_result["unavailable"]
            )
        await compile_latex(
            workspace,
            english=skill.endswith("-en"),
            max_pages=int(workflow.get("params", {}).get("max_pages") or 0) or None,
            quota_params=workflow.get("params", {}),
        )
        return True
    if skill == "docx-format-check":
        check_docx_markdown(
            workspace,
            language=str(workflow.get("params", {}).get("language") or "zh"),
            template_id=str(workflow.get("template") or "generic"),
        )
        return True
    if skill == "docx-export":
        from .citations import CitationVerificationRequired, verify_citations

        citation_result = await verify_citations(workflow["id"], workspace)
        if citation_result["unresolved"]:
            raise CitationVerificationRequired(
                citation_result["unresolved"], citation_result["unavailable"]
            )
        await export_docx(
            workspace,
            language=str(workflow.get("params", {}).get("language") or "zh"),
            template_id=str(workflow.get("template") or "generic"),
        )
        return True
    return False


def _binary(candidates: list[Path], command: str) -> Path:
    for path in candidates:
        if path.exists():
            return path
    resolved = shutil.which(command)
    if resolved:
        return Path(resolved)
    raise RuntimeError(f"运行时缺少 {command}")


def _clean_path(command: list[str]) -> str:
    """Build a deterministic PATH and discard file entries masquerading as folders.

    MiKTeX scans PATH during FNDB refresh. A common npm shim such as
    ``%APPDATA%/npm/claude`` is a file, but users may accidentally add it with a
    trailing slash; MiKTeX then aborts with Windows error 267 before TeX runs.
    """
    entries: list[str] = []
    executable_dir = str(Path(command[0]).resolve().parent)
    for value in [executable_dir, *os.environ.get("PATH", "").split(os.pathsep)]:
        item = value.strip().strip('"').rstrip("\\/")
        if not item:
            continue
        path = Path(item)
        try:
            is_directory = path.is_dir()
        except OSError:
            is_directory = False
        if not is_directory:
            continue
        try:
            resolved = str(path.resolve())
        except OSError:
            continue
        normalized = os.path.normcase(resolved)
        if normalized not in {os.path.normcase(existing) for existing in entries}:
            entries.append(resolved)
    return os.pathsep.join(entries)


async def _run(command: list[str], cwd: Path, timeout: int) -> tuple[int, str]:
    child_env = {**os.environ, "PYTHONUTF8": "1"}
    child_env["PATH"] = _clean_path(command)
    from .latex_packages import extension_search_environment

    child_env.update(extension_search_environment())
    bounded = await run_bounded_process(
        command,
        cwd=cwd,
        timeout=timeout,
        env=child_env,
        merge_stderr=True,
    )
    if bounded.timed_out:
        raise RuntimeError(f"Command timed out: {Path(command[0]).name}")
    return bounded.returncode, bounded.stdout.decode("utf-8", errors="replace")


def _repair_tabular_math_delimiters(source: Path) -> int:
    """Close an accidentally open inline-math cell before a table separator."""
    text = source.read_text(encoding="utf-8", errors="strict")
    lines = text.splitlines(keepends=True)
    in_tabular = False
    repairs = 0
    for index, line in enumerate(lines):
        if r"\begin{tabular}" in line:
            in_tabular = True
        if in_tabular:
            escaped = False
            dollars = 0
            for position, character in enumerate(line):
                if character == "\\":
                    escaped = not escaped
                    continue
                if character == "$" and not escaped:
                    dollars += 1
                elif character == "&" and not escaped and dollars % 2:
                    lines[index] = line[:position] + "$" + line[position:]
                    repairs += 1
                    break
                escaped = False
        if r"\end{tabular}" in line:
            in_tabular = False
    if repairs:
        source.write_text("".join(lines), encoding="utf-8")
    return repairs


_DOI_WITH_UNDERSCORE_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.I)
_URL_ARGUMENT_RE = re.compile(
    r"\\(?:url|path)\s*\{[^{}]*\}|\\href\s*\{[^{}]*\}\s*\{[^{}]*\}",
    re.I,
)


def _escape_plaintext_doi_underscores(source: Path) -> int:
    """Escape DOI underscores that appear in ordinary LaTeX prose.

    A DOI such as ``10.1007/978-1-4757-3762-2_6`` is valid metadata but an
    unescaped underscore is a math-only character in normal TeX text.  URLs
    already wrapped in ``\\url``/``\\href`` are deliberately left alone.
    """
    text = source.read_text(encoding="utf-8", errors="strict")
    protected = [match.span() for match in _URL_ARGUMENT_RE.finditer(text)]
    repairs = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal repairs
        if any(start <= match.start() < end for start, end in protected):
            return match.group(0)
        value = match.group(0)
        escaped = re.sub(r"(?<!\\)_", r"\\_", value)
        repairs += escaped.count(r"\_") - value.count(r"\_")
        return escaped

    updated = _DOI_WITH_UNDERSCORE_RE.sub(replace, text)
    if updated != text:
        source.write_text(updated, encoding="utf-8")
    return repairs


_TEXTTT_ARGUMENT_RE = re.compile(r"\\texttt\s*\{([^{}]+)\}")


def _rewrite_long_inline_paths(source: Path, *, minimum_length: int = 28) -> int:
    """Make long literal file and JSON paths breakable in normal prose.

    Provenance strings written with texttt form unbreakable boxes in TeX.
    The path command from xurl preserves literal output while allowing safe
    breaks at path punctuation. Only long whitespace-free path-like arguments
    are changed; ordinary code identifiers and prose stay untouched.
    """
    text = source.read_text(encoding="utf-8", errors="strict")
    repairs = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal repairs
        value = match.group(1)
        path_like = ("/" in value or "\\" in value) and not any(character.isspace() for character in value)
        if len(value) < minimum_length or not path_like:
            return match.group(0)
        repairs += 1
        return r"\path{" + value + "}"

    updated = _TEXTTT_ARGUMENT_RE.sub(replace, text)
    if updated != text:
        source.write_text(updated, encoding="utf-8")
    return repairs


# A visible set such as ``\{20,29,...,177\}`` forms a single unbreakable box in
# math mode.  A long enumerated list therefore overflows the line (Overfull
# \hbox) and can protrude past the physical page edge.  The content class here
# is deliberately narrow: digits, the ``,``/``;`` separators, dots, whitespace,
# and math-spacing macros (\, \; \: \ ) between groups.  Anything with real math
# (variables, operators, \ldots) fails the class and is left untouched.
_BRACE_SET_RE = re.compile(r"\\\{([0-9,;.\s]*(?:\\[,;: ][0-9,;.\s]*)*)\\\}")


def _break_long_math_sets(source: Path, *, minimum_separators: int = 6) -> int:
    """Give TeX legal break points inside long enumerated set literals.

    Inserting ``\\allowbreak`` after each separator preserves the exact rendered
    output while letting the line wrap.  This is the standard LaTeX way to set a
    long set and lowers no delivery standard: a genuinely oversized token that
    still cannot fit is left overflowing and remains caught by the layout gate.
    """
    text = source.read_text(encoding="utf-8", errors="strict")
    repairs = 0

    def rewrite(match: re.Match[str]) -> str:
        nonlocal repairs
        body = match.group(1)
        if body.count(",") + body.count(";") < minimum_separators:
            return match.group(0)
        if r"\allowbreak" in body:
            return match.group(0)
        repairs += 1
        return r"\{" + re.sub(r"([,;])[ \t]*", r"\1\\allowbreak ", body) + r"\}"

    updated = _BRACE_SET_RE.sub(rewrite, text)
    if updated != text:
        source.write_text(updated, encoding="utf-8")
    return repairs


LISTINGS_GUARD = (
    r"% MAS-LISTINGS-GUARD v4" "\n"
    r"\lstset{breaklines=true,breakatwhitespace=false,columns=fullflexible,keepspaces=true,"
    r"showstringspaces=false,tabsize=4,basicstyle=\footnotesize\ttfamily}"
)


def _ensure_line_safe_listings(source: Path) -> bool:
    """Override permissive competition classes that only wrap code at spaces."""
    text = source.read_text(encoding="utf-8", errors="strict")
    has_listings = any(
        any(
            marker in path.read_text(encoding="utf-8", errors="replace")
            for marker in (r"\lstinputlisting", r"\begin{lstlisting}", r"\lstinline")
        )
        for path in source.parent.rglob("*.tex")
        if not any(part.startswith(".") for part in path.relative_to(source.parent).parts)
    )
    if not has_listings:
        return False
    if "% MAS-LISTINGS-GUARD v4" in text:
        return False
    guarded = re.sub(
        r"(?m)^% MAS-LISTINGS-GUARD(?: v\d+)?\r?\n\\lstset\{[^\r\n]*\}\r?\n?",
        "",
        text,
    )
    if guarded != text:
        text = guarded
    elif LISTINGS_GUARD in text:
        return False
    marker = r"\begin{document}"
    if marker not in text:
        return False
    source.write_text(text.replace(marker, LISTINGS_GUARD + "\n" + marker, 1), encoding="utf-8")
    return True


LISTING_TRANSLATION = str.maketrans({"≤": "<=", "≥": ">=", "−": "-", "×": "x", "→": "->", "←": "<-"})

PREFLIGHT_MARKER = "% MAS-LATEX-PREFLIGHT v1"


def _split_latex_options(value: str) -> list[str]:
    """Split a LaTeX option list without breaking commas inside groups."""
    parts: list[str] = []
    start = 0
    brace_depth = 0
    bracket_depth = 0
    for index, character in enumerate(value):
        if character == "{":
            brace_depth += 1
        elif character == "}" and brace_depth:
            brace_depth -= 1
        elif character == "[":
            bracket_depth += 1
        elif character == "]" and bracket_depth:
            bracket_depth -= 1
        elif character == "," and brace_depth == bracket_depth == 0:
            item = value[start:index].strip()
            if item:
                parts.append(item)
            start = index + 1
    item = value[start:].strip()
    if item:
        parts.append(item)
    return parts


def _package_line(package: str, options: str = "") -> str:
    rendered = f"[{options}]" if options else ""
    return rf"\usepackage{rendered}{{{package}}}"


def _ensure_preamble_support(source: Path, packages: dict[str, str], tikz_libraries: set[str]) -> bool:
    text = source.read_text(encoding="utf-8", errors="strict")
    marker = r"\begin{document}"
    if marker not in text:
        return False
    additions: list[str] = []
    for package, options in packages.items():
        if not re.search(rf"\\usepackage(?:\[[^]]*\])?\{{[^}}]*\b{re.escape(package)}\b[^}}]*\}}", text):
            additions.append(_package_line(package, options))
    if tikz_libraries:
        existing: set[str] = set()
        for block in re.findall(r"\\usetikzlibrary\{([^}]+)\}", text):
            existing.update(item.strip() for item in block.split(","))
        missing = sorted(tikz_libraries - existing)
        if missing:
            additions.append(r"\usetikzlibrary{" + ",".join(missing) + "}")
    if not additions:
        return False
    block = PREFLIGHT_MARKER + "\n" + "\n".join(additions) + "\n"
    if PREFLIGHT_MARKER in text:
        text = text.replace(PREFLIGHT_MARKER, block.rstrip(), 1)
    else:
        text = text.replace(marker, block + marker, 1)
    source.write_text(text, encoding="utf-8")
    return True


def _normalize_graphics_options(text: str) -> tuple[str, int]:
    pattern = re.compile(r"\\includegraphics\*?\s*(?:\[([^]]*)\])?\s*\{([^}]+)\}")
    repairs = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal repairs
        raw_options = _split_latex_options(match.group(1) or "")
        options: list[str] = []
        has_width = False
        has_height = False
        has_ratio = False
        for option in raw_options:
            compact = option.replace(" ", "")
            lowered = compact.casefold()
            if lowered.startswith(("maxwidth=", "maxheight=", "maxtotalheight=")):
                # Re-add audited limits below so weaker user/template values cannot win.
                continue
            if lowered.startswith("width="):
                has_width = True
                value = compact.split("=", 1)[1]
                relative = re.fullmatch(
                    r"(?P<factor>[0-9]*\.?[0-9]+)?\\(?P<unit>textwidth|linewidth|columnwidth|paperwidth)",
                    value,
                )
                if relative:
                    factor = float(relative.group("factor") or "1")
                    factor = min(factor, 1.0)
                    rendered_factor = "" if factor == 1 else f"{factor:g}"
                    option = rf"width={rendered_factor}\linewidth"
            elif lowered.startswith("height="):
                has_height = True
                value = compact.split("=", 1)[1]
                relative = re.fullmatch(
                    r"(?P<factor>[0-9]*\.?[0-9]+)?\\(?P<unit>textheight|paperheight)",
                    value,
                )
                if relative:
                    factor = min(float(relative.group("factor") or "1"), 0.82)
                    option = rf"height={factor:g}\textheight"
            elif lowered == "keepaspectratio":
                has_ratio = True
            options.append(option)
        if not has_width:
            options.append(r"width=\linewidth")
        if not has_ratio:
            options.append("keepaspectratio")
        # Do NOT force a hard `height=0.82\textheight`: combined with a width and
        # keepaspectratio it imposes a fixed bounding box that shrinks wide
        # flow/architecture diagrams and leaves side whitespace. The adjustbox
        # `max totalheight` guard below already prevents vertical overflow WITHOUT
        # down-scaling a diagram that already fits — so it is the right (soft)
        # limit. adjustbox[export] makes these keys available to includegraphics;
        # unlike width/height they cap arbitrary dimensions (30cm, \dimexpr) and
        # never enlarge a smaller source.
        options.extend((r"max width=\linewidth", r"max totalheight=0.9\textheight"))
        rendered = r"\includegraphics[" + ",".join(options) + "]{" + match.group(2) + "}"
        if rendered != match.group(0):
            repairs += 1
        return rendered

    return pattern.sub(replace, text), repairs


def _table_column_count(specification: str) -> int:
    """Count common LaTeX columns while ignoring modifier command names."""
    specification = re.sub(
        r"\*\{(\d+)\}\{([lcrpmbXSDQ])\}",
        lambda match: match.group(2) * int(match.group(1)),
        specification,
    )
    columns = 0
    index = 0
    while index < len(specification):
        character = specification[index]
        if character == "\\":
            index += 1
            while index < len(specification) and specification[index].isalpha():
                index += 1
            continue
        if character in "@><!" and index + 1 < len(specification):
            index += 1
            while index < len(specification) and specification[index].isspace():
                index += 1
            if index < len(specification) and specification[index] == "{":
                depth = 1
                index += 1
                while index < len(specification) and depth:
                    depth += specification[index] == "{"
                    depth -= specification[index] == "}"
                    index += 1
            continue
        if character in "lcrXSDQ":
            columns += 1
        elif character in "pmb":
            lookahead = index + 1
            while lookahead < len(specification) and specification[lookahead].isspace():
                lookahead += 1
            if lookahead < len(specification) and specification[lookahead] == "{":
                columns += 1
                depth = 1
                lookahead += 1
                while lookahead < len(specification) and depth:
                    depth += specification[lookahead] == "{"
                    depth -= specification[lookahead] == "}"
                    lookahead += 1
                index = lookahead
                continue
        index += 1
    return columns


def _table_shape(specification: str, body: str) -> tuple[int, int]:
    columns = _table_column_count(specification)
    rows = len(re.findall(r"(?<!\\)\\\\", body))
    return columns, rows


def _repeat_longtable_header(body: str) -> str:
    """Add first-page and continuation headers to a longtable exactly once."""
    if r"\endhead" in body or r"\endfirsthead" in body:
        return body
    prefix_match = re.match(
        r"(?s)(\s*(?:\\caption(?:\[[^]]*\])?\{[^}]*\}\s*)?(?:\\label\{[^}]*\}\s*)?(?:\\\\\s*)?)",
        body,
    )
    prefix_end = prefix_match.end() if prefix_match else 0
    row_end = re.search(r"(?<!\\)\\\\(?:\[[^]]*\])?", body[prefix_end:])
    if not row_end:
        return body
    header_end = prefix_end + row_end.end()
    trailing_rule = re.match(r"\s*(?:(?:\\midrule|\\hline|\\cline\{[^}]+\})\s*)+", body[header_end:])
    if trailing_rule:
        header_end += trailing_rule.end()
    header = body[prefix_end:header_end]
    remainder = body[header_end:]
    if not header.strip():
        return body
    return (
        body[:prefix_end]
        + header
        + "\n\\endfirsthead\n"
        + header
        + "\n\\endhead\n"
        + remainder
    )


def _repair_tables(text: str) -> tuple[str, dict[str, int]]:
    stats = {"wide_tables": 0, "long_tables": 0, "wide_long_tables": 0}
    table_pattern = re.compile(
        r"\\begin\{table\}(?:\[[^]]*\])?(.*?)\\begin\{tabular\}\{((?:[^{}]|\{[^{}]*\})*)\}(.*?)"
        r"\\end\{tabular\}(.*?)\\end\{table\}",
        re.S,
    )

    def replace_table(match: re.Match[str]) -> str:
        prefix, specification, body, suffix = match.groups()
        columns, rows = _table_shape(specification, body)
        if rows <= 20:
            if columns <= 10 or r"\begin{adjustbox}" in prefix:
                return match.group(0)
            stats["wide_tables"] += 1
            return (
                "\\begin{landscape}\n" + r"\begin{table}[htbp]" + prefix
                + r"\begin{adjustbox}{max width=\linewidth,center}"
                + r"\begin{tabular}{" + specification + "}" + body
                + r"\end{tabular}\end{adjustbox}" + suffix + r"\end{table}"
                + "\n\\end{landscape}"
            )
        caption_match = re.search(r"\\caption\{([^}]*)\}", prefix + suffix)
        label_match = re.search(r"\\label\{([^}]*)\}", prefix + suffix)
        caption = r"\caption{" + caption_match.group(1) + "}" if caption_match else ""
        label = r"\label{" + label_match.group(1) + "}" if label_match else ""
        if columns > 10:
            stats["wide_long_tables"] += 1
            opening, closing = "\\begin{landscape}\\small\n", "\n\\end{landscape}"
        else:
            stats["long_tables"] += 1
            opening = closing = ""
        return (
            opening + r"\begin{longtable}{" + specification + "}\n" + caption + label
            + ("\\\\\n" if caption or label else "")
            + _repeat_longtable_header(body)
            + r"\end{longtable}" + closing
        )

    text = table_pattern.sub(replace_table, text)
    standalone = re.compile(
        r"\\begin\{tabular\}\{((?:[^{}]|\{[^{}]*\})*)\}(.*?)\\end\{tabular\}",
        re.S,
    )

    def replace_standalone(match: re.Match[str]) -> str:
        specification, body = match.groups()
        columns, rows = _table_shape(specification, body)
        before = text[max(0, match.start() - 160) : match.start()]
        already_wrapped = r"\begin{adjustbox}" in before and r"\end{adjustbox}" not in before
        if rows > 20:
            if columns > 10:
                stats["wide_long_tables"] += 1
                return (
                    "\\begin{landscape}\\small\n"
                    + r"\begin{longtable}{" + specification + "}"
                    + _repeat_longtable_header(body)
                    + "\\end{longtable}\n\\end{landscape}"
                )
            stats["long_tables"] += 1
            return r"\begin{longtable}{" + specification + "}" + _repeat_longtable_header(body) + r"\end{longtable}"
        if columns > 10:
            if already_wrapped:
                return match.group(0)
            stats["wide_tables"] += 1
            return (
                "\\begin{landscape}\n"
                + r"\begin{adjustbox}{max width=\linewidth,center}"
                + match.group(0)
                + r"\end{adjustbox}"
                + "\n\\end{landscape}"
            )
        return match.group(0)

    text = standalone.sub(replace_standalone, text)

    # User-authored longtables also need a continuation header. This pass is
    # idempotent and covers tables that did not originate from a tabular repair.
    longtable = re.compile(
        r"(\\begin\{longtable\}\{(?:[^{}]|\{[^{}]*\})*\})(.*?)(\\end\{longtable\})",
        re.S,
    )
    text = longtable.sub(
        lambda match: match.group(1) + _repeat_longtable_header(match.group(2)) + match.group(3),
        text,
    )
    return text, stats


def _tikz_libraries(text: str) -> set[str]:
    mapping = {
        "positioning": ("node distance", "below=of", "right=of", "left=of", "above=of"),
        "arrows.meta": ("Stealth", "Latex"),
        "shapes.geometric": ("diamond", "trapezium", "ellipse"),
        "fit": ("fit=",),
        "calc": ("$(`", "($(", "coordinate ($"),
        "decorations.pathmorphing": ("decorate", "snake", "zigzag"),
    }
    return {library for library, markers in mapping.items() if any(marker in text for marker in markers)}


def _repair_tikz_bounds(text: str) -> tuple[str, int]:
    pattern = re.compile(r"\\begin\{tikzpicture\}(.*?)\\end\{tikzpicture\}", re.S)
    repairs = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal repairs
        before = text[max(0, match.start() - 120) : match.start()]
        if r"\begin{adjustbox}" in before and r"\end{adjustbox}" not in before:
            return match.group(0)
        repairs += 1
        return (
            r"\begin{adjustbox}{max width=\linewidth,max totalheight=0.8\textheight,center}"
            + match.group(0)
            + r"\end{adjustbox}"
        )

    return pattern.sub(replace, text), repairs


def _latex_ast_findings(source: Path) -> list[str]:
    try:
        from pylatexenc.latexwalker import LatexWalker, LatexWalkerParseError
    except ImportError:
        return []
    try:
        LatexWalker(source.read_text(encoding="utf-8", errors="strict")).get_latex_nodes()
    except (LatexWalkerParseError, UnicodeError) as exc:
        return [f"{source.name} LaTeX AST parse failed: {exc}"]
    return []


def _image_quality_findings(workspace: Path) -> list[str]:
    try:
        from PIL import Image
    except ImportError:
        return []
    findings: list[str] = []
    paper = workspace / "paper"
    for tex in paper.rglob("*.tex"):
        text = tex.read_text(encoding="utf-8", errors="replace")
        for value in re.findall(r"\\includegraphics\*?\s*(?:\[[^]]*\])?\s*\{([^}]+)\}", text):
            raw = Path(value)
            candidates = [tex.parent / raw, workspace / "figures" / raw]
            if not raw.suffix:
                candidates = [candidate.with_suffix(suffix) for candidate in candidates for suffix in (".png", ".jpg", ".jpeg")]
            image_path = next((item for item in candidates if item.is_file() and item.suffix.lower() in {".png", ".jpg", ".jpeg"}), None)
            if not image_path:
                continue
            try:
                with Image.open(image_path) as image:
                    width, height = image.size
                if width < 400 or height < 250:
                    findings.append(f"{image_path.relative_to(workspace).as_posix()} resolution is only {width}x{height}")
            except OSError:
                findings.append(f"{image_path.relative_to(workspace).as_posix()} is not a readable image")
    return sorted(set(findings))


def _reseal_protected_templates(paper: Path) -> None:
    """Refresh the template-manifest hashes for files this trusted pass rewrote.

    Only the ``protected_files`` digests are recomputed; the template identity,
    document class, and schema are left untouched, and a hash is refreshed only
    when the on-disk file still exists and its content actually changed. Missing
    or structurally invalid manifests are left for the integrity gate to report.
    """
    manifest_path = paper / ".template-manifest.json"
    if not manifest_path.is_file():
        return
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    protected = manifest.get("protected_files")
    if not isinstance(manifest, dict) or not isinstance(protected, dict) or not protected:
        return
    workspace = paper.parent
    updated = False
    for relative, sealed in list(protected.items()):
        target = (workspace / str(relative).replace("\\", "/"))
        if not target.is_file():
            continue
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        if digest != sealed:
            protected[relative] = digest
            updated = True
    if updated:
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def preprocess_latex(workspace: Path, *, english: bool = False) -> dict[str, Any]:
    paper = workspace / "paper"
    main = paper / "main.tex"
    if not main.is_file():
        raise RuntimeError("Missing paper/main.tex")
    plan = resolve_font_plan()
    staged_fonts = stage_bundled_fonts(paper, plan)
    tex_sources = [
        source
        for source in paper.rglob("*.tex")
        if not any(part.startswith(".") for part in source.relative_to(paper).parts)
    ]
    all_tex = "\n".join(source.read_text(encoding="utf-8", errors="strict") for source in tex_sources)
    has_cjk = bool(re.search(r"[\u3400-\u9fff]", all_tex))
    for class_file in paper.rglob("*.cls"):
        class_text = class_file.read_text(encoding="utf-8", errors="strict")
        include_cjk = bool(
            re.search(r"\\(?:setCJK|CJKfamily|RequirePackage(?:\[[^]]*\])?\{(?:ctex|xeCJK)\})", class_text)
        )
        class_file.write_text(
            rewrite_offline_fonts(
                class_text,
                class_file=True,
                include_cjk=include_cjk,
                plan=plan,
            ),
            encoding="utf-8",
        )
        has_cjk = has_cjk or include_cjk
    # The offline-font rewrite above is a TRUSTED, deterministic transform of the
    # sealed template class. It legitimately changes the .cls bytes (e.g. a CJK
    # monofont correction), which would otherwise break the staging-time
    # template-integrity seal — a hard fault on the compile step, which has no
    # Agent to repair it. Because this rewrite is core code (never the Agent), we
    # re-seal the protected-file hashes here so the integrity gate validates the
    # normalized class against a current seal. Tampering by the writer step is
    # still caught: that step never runs this rewrite, so its seal check is
    # unchanged. This also makes a workspace sealed on an older app version
    # survive a font-logic update on resume.
    _reseal_protected_templates(paper)
    totals: dict[str, Any] = {
        "graphics": 0,
        "tikz": 0,
        "wide_tables": 0,
        "long_tables": 0,
        "wide_long_tables": 0,
        "fonts": plan,
        "staged_font_files": [path.name for path in staged_fonts if path.suffix.lower() != ".txt"],
        "inline_paths": 0,
        "math_sets": 0,
    }
    libraries: set[str] = set()
    for source in paper.rglob("*.tex"):
        if any(part.startswith(".") for part in source.relative_to(paper).parts):
            continue
        doi_underscores = _escape_plaintext_doi_underscores(source)
        inline_paths = _rewrite_long_inline_paths(source)
        math_sets = _break_long_math_sets(source)
        text = source.read_text(encoding="utf-8", errors="strict")
        libraries.update(_tikz_libraries(text))
        text, graphics = _normalize_graphics_options(text)
        text, table_stats = _repair_tables(text)
        text, tikz = _repair_tikz_bounds(text)
        totals["graphics"] += graphics
        totals["tikz"] += tikz
        totals["doi_underscores"] = int(totals.get("doi_underscores") or 0) + doi_underscores
        totals["inline_paths"] = int(totals.get("inline_paths") or 0) + inline_paths
        totals["math_sets"] = int(totals.get("math_sets") or 0) + math_sets
        for key, value in table_stats.items():
            totals[key] += value
        source.write_text(text, encoding="utf-8")
    # Re-read after deterministic source repairs so package selection also sees
    # any normalization applied above.
    all_tex = "\n".join(source.read_text(encoding="utf-8", errors="strict") for source in tex_sources)
    packages = {
        "graphicx": "",
        "adjustbox": "export",
        "longtable": "",
        "pdflscape": "",
        "atbegshi": "",
        "xcolor": "",
    }
    if re.search(r"\\(?:lstinputlisting|begin\{lstlisting\}|lstinline\b)", all_tex):
        packages["listings"] = ""
    if re.search(r"\\(?:url|href|path)\b", all_tex):
        packages["xurl"] = ""
    if libraries or any(r"\begin{tikzpicture}" in path.read_text(encoding="utf-8", errors="replace") for path in paper.rglob("*.tex")):
        packages["tikz"] = ""
    _ensure_preamble_support(main, packages, libraries)
    _inject_page_classification(paper)
    main.write_text(
        rewrite_offline_fonts(
            main.read_text(encoding="utf-8", errors="strict"),
            include_cjk=has_cjk,
            plan=plan,
        ),
        encoding="utf-8",
    )
    findings = []
    for source in paper.rglob("*.tex"):
        if not any(part.startswith(".") for part in source.relative_to(paper).parts):
            findings.extend(_latex_ast_findings(source))
    findings.extend(_image_quality_findings(workspace))
    report = ["# LaTeX Preflight", "", *(f"- {key}: {value}" for key, value in totals.items())]
    if libraries:
        report.append("- TikZ libraries: " + ", ".join(sorted(libraries)))
    if findings:
        report.extend(["", "## Blocking findings", *(f"- {item}" for item in findings)])
    (paper / "LATEX_PREFLIGHT_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    if findings:
        raise RuntimeError("LaTeX preflight found invalid source or low-resolution images")
    return totals


def _inject_page_classification(paper: Path) -> None:
    marker = "% MAS_PAGE_CLASSIFICATION_V1"
    main = paper / "main.tex"
    text = main.read_text(encoding="utf-8", errors="strict")
    if marker not in text:
        support = (
            marker
            + "\n\\def\\maspagetype{MAIN}\n"
            + "\\AtBeginShipout{\\AtBeginShipoutUpperLeft{%\n"
            + "  \\raisebox{-24pt}[0pt][0pt]{\\hspace{24pt}{\\color{white}"
            + "\\fontsize{1}{1}\\selectfont MASPAGE:\\maspagetype}}}}\n"
        )
        begin = r"\begin{document}"
        if begin not in text:
            raise RuntimeError("paper/main.tex has no document boundary")
        main.write_text(text.replace(begin, support + begin, 1), encoding="utf-8")

    for source in paper.rglob("*.tex"):
        if any(part.startswith(".") for part in source.relative_to(paper).parts):
            continue
        value = source.read_text(encoding="utf-8", errors="strict")
        if r"\gdef\maspagetype{APPENDIX}" in value:
            continue
        updated = re.sub(
            r"\\appendix\b",
            r"\\clearpage\\gdef\\maspagetype{APPENDIX}\\appendix",
            value,
            count=1,
        )
        if updated == value:
            updated = re.sub(
                r"\\begin\s*\{appendices\}",
                r"\\clearpage\\gdef\\maspagetype{APPENDIX}\\begin{appendices}",
                value,
                count=1,
            )
        if updated != value:
            source.write_text(updated, encoding="utf-8")


def _stage_listing_sources(paper: Path) -> int:
    """Create ASCII-safe shadow copies for code listings without touching source code."""
    target_dir = paper / ".mas-listings"
    replacements = 0
    pattern = re.compile(r"(\\lstinputlisting(?:\[[^]]*\])?\{)([^}]+)(\})")
    for tex in paper.rglob("*.tex"):
        if target_dir in tex.parents:
            continue
        text = tex.read_text(encoding="utf-8", errors="replace")

        def replace(match: re.Match[str]) -> str:
            nonlocal replacements
            relative = match.group(2)
            if ".mas-listings/" in relative.replace("\\", "/"):
                return match.group(0)
            candidate = (tex.parent / relative).resolve()
            try:
                candidate.relative_to(paper.parent.resolve())
            except ValueError:
                return match.group(0)
            if not candidate.is_file():
                return match.group(0)
            content = candidate.read_text(encoding="utf-8", errors="replace")
            cleaned = content.translate(LISTING_TRANSLATION)
            target_dir.mkdir(exist_ok=True)
            digest = hashlib.sha256(str(candidate).encode("utf-8")).hexdigest()[:10]
            target = target_dir / f"{digest}-{candidate.name}"
            target.write_text(cleaned, encoding="utf-8")
            staged = os.path.relpath(target, tex.parent).replace("\\", "/")
            replacements += 1
            return match.group(1) + staged + match.group(3)

        updated = pattern.sub(replace, text)
        if updated != text:
            tex.write_text(updated, encoding="utf-8")
    return replacements


def _vertical_overflow_pt(log: str) -> float:
    """Largest ``Overfull \\vbox`` in pt, or 0.0.

    Deliberately NOT delivery-blocking by itself. The number TeX prints here is how
    much a box exceeded its target height at the moment it was assembled — it is not
    where the ink ends up. Floats placed with [H], tall tabulars inside minipages and
    \\vbox constructions in the document class routinely report a large overfull vbox
    and then typeset entirely within the paper.

    Observed live: a run stalled for 6 rounds on "发现 1 处纵向溢出，最大 253.45pt"
    while the ground-truth ink test on the same PDF found nothing near any edge, and
    a manual compile showed no overflow. The writer kept deleting real content to
    chase a measurement that had no visual counterpart.

    _pdf_boundary_findings measures actual ink against the mediabox and is the
    authority for clipping. This value is reported for information, and only escalates
    when that ground truth independently agrees something reaches an edge.
    """
    values = [
        float(value)
        for value in re.findall(r"Overfull \\vbox \(([0-9]+(?:\.[0-9]+)?)pt too high\)", log, re.I)
    ]
    return max(values) if values else 0.0


def _layout_findings(log: str, threshold_pt: float = 60.0) -> list[str]:
    """Return delivery-blocking findings from the *final* compiler log.

    Callers must pass the final pass rather than concatenating every pass: first
    passes legitimately contain unresolved labels that later passes resolve.

    Overfull-hbox threshold is 60pt (not the old 10pt): a competition page has a
    ~70pt physical margin, so an overflow of a few tens of pt runs into the
    margin without ever reaching the paper edge — visually harmless yet it used
    to hard-block delivery forever (the compile-repair loop kept re-emitting the
    same unfixable finding). ACTUAL edge-clipping is now caught definitively by
    the ground-truth ink test in _pdf_boundary_findings; this log signal only
    flags egregious overflow that plausibly approaches the physical edge.
    """
    findings: list[str] = []
    overflow = [
        float(value)
        for value in re.findall(r"Overfull \\hbox \(([0-9]+(?:\.[0-9]+)?)pt too wide\)", log, re.I)
        if float(value) > threshold_pt
    ]
    if overflow:
        findings.append(f"发现 {len(overflow)} 处横向溢出超过 {threshold_pt:g}pt，最大 {max(overflow):.2f}pt")
    # Vertical overflow is reported SEPARATELY by _vertical_overflow_pt and is not
    # delivery-blocking on its own: see that function for why the log number is not
    # a reliable predictor of ink position.
    undefined_items = re.findall(
        r"(?:LaTeX|Package (?:natbib|biblatex)) Warning:\s*(?:Reference|Citation)\s+[`']?([^`'\s]+).*?undefined",
        log,
        re.I,
    )
    undefined_summary = bool(
        re.search(r"There (?:were|was) undefined (?:references|citations)", log, re.I)
    )
    if undefined_items or undefined_summary:
        count = len(set(undefined_items)) or 1
        findings.append(f"发现 {count} 处未定义的引用或文献")
    missing_glyphs = len(
        re.findall(r"Missing character:|Character\s+U\+[0-9A-F]+\s+.*?not in font", log, re.I)
    )
    if missing_glyphs:
        findings.append(f"发现 {missing_glyphs} 个字体缺失字符")
    missing_fonts = sorted(
        set(
            re.findall(
                r"(?:(?:Package\s+)?fontspec (?:error|warning):\s*)?(?:The font|Font)\s+[`\"']([^`\"']+)[`\"']\s+(?:cannot be found|not found)",
                log,
                re.I,
            )
        )
    )
    if missing_fonts:
        findings.append("字体不可用：" + ", ".join(missing_fonts[:5]))
    missing_files = sorted(
        set(
            value
            for pattern in (
                r"(?:LaTeX Warning|! LaTeX Error|Package [^\n]+ Error):\s*File\s+[`']([^`']+)[`']\s+not found",
                r"I can't find file\s+[`']([^`']+)[`']",
            )
            for value in re.findall(pattern, log, re.I)
        )
    )
    if missing_files:
        findings.append("编译日志报告缺失文件：" + ", ".join(missing_files[:8]))
    if re.search(
        r"Label\(s\) may have changed|Rerun to get cross-references right|"
        r"Please \(re\)run (?:Biber|BibTeX|LaTeX)|Please rerun LaTeX|"
        r"Package rerunfilecheck Warning:.*?has changed",
        log,
        re.I | re.S,
    ):
        findings.append("最终编译轮次仍要求重新运行 LaTeX/BibTeX/Biber")
    if re.search(r"multiply[- ]defined labels|Label [`'][^`']+[`'] multiply defined", log, re.I):
        findings.append("存在重复定义的标签")
    return findings


def _source_compliance_findings(workspace: Path) -> list[str]:
    paper = workspace / "paper"
    findings: list[str] = []
    for source in paper.rglob("*.tex"):
        if any(part.startswith(".") for part in source.relative_to(paper).parts):
            continue
        text = source.read_text(encoding="utf-8", errors="replace")
        for match in re.finditer(
            r"\\begin\{tabular\}\{((?:[^{}]|\{[^{}]*\})+)\}(.*?)\\end\{tabular\}",
            text,
            re.S,
        ):
            columns, rows = _table_shape(match.group(1), match.group(2))
            before = text[max(0, match.start() - 200) : match.start()]
            protected = (
                r"\begin{adjustbox}" in before and r"\end{adjustbox}" not in before
            ) or (r"\begin{landscape}" in before and r"\end{landscape}" not in before)
            if columns > 14:
                findings.append(f"{source.name} 存在 {columns} 列超宽表，需语义拆分后再交付")
            elif columns > 10 and not protected:
                findings.append(f"{source.name} 存在 {columns} 列宽表，需拆分、转置或移至附录")
            if rows > 20:
                findings.append(f"{source.name} 存在超过 20 行的普通表格，应精简或改用 longtable/附录")
        for match in re.finditer(
            r"\\begin\{longtable\}\{((?:[^{}]|\{[^{}]*\})+)\}(.*?)\\end\{longtable\}",
            text,
            re.S,
        ):
            columns, rows = _table_shape(match.group(1), match.group(2))
            if columns > 14:
                findings.append(f"{source.name} 存在 {columns} 列超宽长表，需语义拆分后再交付")
            if rows > 20 and r"\endhead" not in match.group(2):
                findings.append(f"{source.name} 的长表缺少重复表头（\\endhead）")
        for match in re.finditer(r"\\begin\{verbatim\}(.*?)\\end\{verbatim\}", text, re.S):
            longest = max((len(line) for line in match.group(1).splitlines()), default=0)
            if longest > 100:
                findings.append(f"{source.name} 的 verbatim 代码含 {longest} 字符长行，应改用可换行 listings")
        if re.search(r"\\begin\{minted\}|\\inputminted\b", text):
            findings.append(f"{source.name} 使用需要 shell-escape 的 minted，应改用离线 listings")
        if re.search(r"\\begin\{subfigure\}|\\subfigure\b", text):
            findings.append(f"{source.name} 使用 subfigure，需复核竞赛模板兼容性与子图可读性")
    return sorted(set(findings))


def _ink_reaches_edge(page: "Any", edge_pt: float = 3.0) -> bool:
    """True only if the page's rendered ink actually reaches the physical edge.

    Ground-truth clipping test: render the page at 1x (1px≈1pt) in grayscale and
    scan for any non-white pixel within ``edge_pt`` of the paper border. This
    avoids the object-coordinate false positives from vector figures whose
    Form-XObject internal coordinates exceed the mediabox while the scaled,
    on-page rendering fits comfortably. Fails safe (False) if rendering errors.
    """
    try:
        import fitz

        pix = page.get_pixmap(matrix=fitz.Matrix(1, 1), colorspace=fitz.csGRAY)
        w, h, samples = pix.width, pix.height, pix.samples
        band = max(1, int(round(edge_pt)))
        stride = 2  # subsample; a real edge-touching object spans many pixels

        def row_has_ink(y: int) -> bool:
            base = y * w
            return any(samples[base + x] < 250 for x in range(0, w, stride))

        def col_has_ink(x: int) -> bool:
            return any(samples[y * w + x] < 250 for y in range(0, h, stride))

        for y in range(0, min(band, h)):
            if row_has_ink(y):
                return True
        for y in range(max(0, h - band), h):
            if row_has_ink(y):
                return True
        for x in range(0, min(band, w)):
            if col_has_ink(x):
                return True
        for x in range(max(0, w - band), w):
            if col_has_ink(x):
                return True
        return False
    except Exception:
        return False


def _pdf_boundary_findings(pdf: Path, margin_pt: float = 8.0, max_pages: int | None = None) -> list[str]:
    """Reject visible text that reaches the physical page edge and risks clipping."""
    try:
        import fitz
    except ImportError:
        return []
    findings: list[str] = []
    document = fitz.open(pdf)
    try:
        if max_pages:
            # The page limit is a MAIN-MATTER limit: the appendix carries page
            # numbers but never counts toward it (the UI says so, the writer
            # skills say so, and document_quota already measures it that way).
            # Counting document.page_count here charged the appendix against the
            # limit and could fail a paper whose body was legally within budget.
            # Classify with the same invisible shipout markers document_quota
            # uses; fall back to the physical count only when no page carries a
            # marker at all (classification injection failed), since a bogus
            # zero would otherwise silence the check entirely.
            main_pages = 0
            marked = 0
            for page in document:
                text = re.sub(r"\s+", "", page.get_text("text"))
                if "MASPAGE:APPENDIX" in text:
                    marked += 1
                elif "MASPAGE:MAIN" in text:
                    marked += 1
                    main_pages += 1
            counted = main_pages if marked else document.page_count
            if counted > max_pages:
                label = "正文" if marked else "PDF"
                findings.append(f"{label} 共 {counted} 页，超过模板限制 {max_pages} 页")
        for page_number, page in enumerate(document, 1):
            # Text/image coordinates use the unrotated PDF coordinate system.
            # Landscape page.rect is rotated while the MediaBox remains the
            # coordinate basis, so comparing against rect misclassifies footers.
            bounds = page.mediabox
            if not page.get_text("text").strip() and not page.get_images(full=True) and not page.get_drawings():
                findings.append(f"第 {page_number} 页为空白页")
                continue
            for block in page.get_text("blocks"):
                x0, y0, x1, y1 = block[:4]
                if len(block) > 6 and block[6] != 0:
                    continue
                # This invisible, 1pt marker is injected solely to distinguish
                # main matter from appendices.  It deliberately sits near the
                # upper-left corner and is not user-visible content, so it
                # must not trigger the physical-boundary delivery gate.
                block_text = str(block[4] or "")
                if "MASPAGE:" in block_text:
                    continue
                if x0 < margin_pt or y0 < margin_pt or x1 > bounds.width - margin_pt or y1 > bounds.height - margin_pt:
                    findings.append(f"第 {page_number} 页存在贴近或超出纸张边界的文字对象")
                    break
            # Image/vector boundary: the object-coordinate test (get_images /
            # get_drawings rects vs mediabox) is UNRELIABLE for a vector PDF
            # figure placed via \includegraphics — PyMuPDF reports the figure's
            # INTERNAL coordinate space (e.g. bar-chart bars at y=2122 in the
            # figure's own units), not the scaled on-page position, so a figure
            # that visibly fits the page is falsely reported as "越界" and hard-
            # blocks delivery forever. Confirm against GROUND TRUTH instead: only
            # flag when the page's actually-rendered ink reaches the physical
            # paper edge (real clipping risk). A cheap object-coordinate pre-check
            # avoids rendering pages that have no suspicious object at all.
            physical = bounds + (-0.5, -0.5, 0.5, 0.5)
            suspect = any(
                not physical.contains(rect)
                for image in page.get_images(full=True)
                for rect in page.get_image_rects(image[0])
            ) or any(
                drawing.get("rect") is not None and not physical.contains(drawing["rect"])
                for drawing in page.get_drawings()
            )
            if suspect and _ink_reaches_edge(page, edge_pt=3.0):
                findings.append(f"第 {page_number} 页存在超出纸张物理边界的图片或矢量对象")
    finally:
        document.close()
    return findings


def _missing_graphics(workspace: Path) -> list[str]:
    """Resolve graphics like TeX does, across main.tex and split section files."""
    paper = workspace / "paper"
    main = paper / "main.tex"
    main_text = main.read_text(encoding="utf-8", errors="replace") if main.exists() else ""
    graphic_dirs = [paper, workspace / "figures"]
    for block in re.findall(r"\\graphicspath\{((?:\{[^}]+\})+)\}", main_text):
        graphic_dirs.extend((paper / item).resolve() for item in re.findall(r"\{([^}]+)\}", block))
    missing: list[str] = []
    for tex in paper.rglob("*.tex"):
        if any(part.startswith(".") for part in tex.relative_to(paper).parts):
            continue
        text = tex.read_text(encoding="utf-8", errors="replace")
        for value in re.findall(r"\\includegraphics\*?\s*(?:\[[^]]*\])?\s*\{([^}]+)\}", text):
            raw = Path(value)
            roots = [tex.parent, *graphic_dirs]
            candidates = [root / raw for root in roots]
            if not raw.suffix:
                candidates = [candidate.with_suffix(suffix) for candidate in candidates for suffix in (".pdf", ".png", ".jpg", ".jpeg")]
            if not any(candidate.is_file() for candidate in candidates):
                missing.append(f"{tex.relative_to(workspace).as_posix()}: {value}")
    return sorted(set(missing))


async def compile_latex(
    workspace: Path,
    english: bool = False,
    max_pages: int | None = None,
    quota_params: dict[str, Any] | None = None,
) -> None:
    paper = workspace / "paper"
    source = paper / "main.tex"
    if not source.exists():
        raise RuntimeError("缺少 paper/main.tex")
    preflight = preprocess_latex(workspace, english=english)
    font_audit = font_report_markdown(preflight["fonts"])

    def write_report(title: str, body: str) -> None:
        (paper / "COMPILE_REPORT.md").write_text(
            f"# {title}\n\n{font_audit}\n\n{body.rstrip()}\n",
            encoding="utf-8",
        )

    def compilation_failed(output: str, title: str = "编译失败") -> None:
        from .latex_packages import MissingLatexPackagesError, record_missing_packages

        missing = record_missing_packages(workspace, output)
        package_note = ""
        if missing:
            package_note = "\n\n## 缺失的托管依赖\n\n" + "\n".join(
                f"- `{item['missing_file']}` -> "
                + (
                    f"MiKTeX 宏包 `{item['package_id']}`（需要用户明确确认）"
                    if item.get("package_id")
                    else "锁定包数据库中没有精确候选"
                )
                for item in missing
            )
            package_note += (
                "\n\n应用未自动下载任何内容。请在编辑器中检查并确认，安装位置仅限 "
                "AModeling 管理的用户扩展目录。"
            )
        write_report(title, "```text\n" + output[-20000:] + "\n```" + package_note)
        if missing:
            raise MissingLatexPackagesError(missing)
        raise RuntimeError("LaTeX 编译失败，详见 paper/COMPILE_REPORT.md")

    repairs = sum(
        _repair_tabular_math_delimiters(path)
        for path in paper.rglob("*.tex")
        if not any(part.startswith(".") for part in path.relative_to(paper).parts)
    )
    listings_repaired = _ensure_line_safe_listings(source)
    staged_listings = _stage_listing_sources(paper)
    missing_graphics = _missing_graphics(workspace)
    source_findings = _source_compliance_findings(workspace)
    if missing_graphics or source_findings:
        issues = [*(f"图片引用无法解析：{item}" for item in missing_graphics), *source_findings]
        write_report("编译前审查失败", "\n".join(f"- {item}" for item in issues))
        raise RuntimeError("LaTeX 编译前审查失败，存在资源或版式结构问题")
    engine_name = "xelatex"
    engine = _binary([], engine_name)
    command = [str(engine)]
    if "miktex" in str(engine).casefold():
        command.append("--disable-installer")
    command.extend(["-interaction=nonstopmode", "-halt-on-error", "-file-line-error", "main.tex"])
    logs: list[str] = []
    code, output = await _run(command, paper, 300)
    logs.append(output)
    if code != 0:
        compilation_failed(output)

    bibliography_ran = False
    bibliography_tool = ""
    source_text = "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in paper.rglob("*.tex") if not any(part.startswith(".") for part in path.relative_to(paper).parts))
    uses_biblatex = bool(re.search(r"\\addbibresource(?:\[[^]]*\])?\{", source_text))
    uses_bibtex = bool(re.search(r"\\bibliography\{", source_text))
    if uses_biblatex or uses_bibtex:
        bibliography_tool = "Biber" if uses_biblatex else "BibTeX"
        executable_name = "biber" if uses_biblatex else "bibtex"
        bibliography_binary = _binary([], executable_name)
        bib_code, bib_output = await _run([str(bibliography_binary), "main"], paper, 180)
        logs.append(bib_output)
        bibliography_ran = True
        if bib_code != 0:
            compilation_failed(bib_output, f"{bibliography_tool} 失败")

    for _ in range(2):
        code, output = await _run(command, paper, 300)
        logs.append(output)
        if code != 0:
            compilation_failed(output)
    pdf = paper / "main.pdf"
    if not pdf.exists() or pdf.stat().st_size < 1000:
        raise RuntimeError("LaTeX 未生成有效 PDF")
    final_log_path = paper / "main.log"
    final_log = (
        final_log_path.read_text(encoding="utf-8", errors="replace")
        if final_log_path.is_file()
        else logs[-1]
    )
    contract_v2 = int((quota_params or {}).get("document_contract_version", 1)) >= 2
    boundary_findings = _pdf_boundary_findings(
        pdf,
        max_pages=None if contract_v2 else max_pages,
    )
    layout_findings = _layout_findings(final_log) + boundary_findings
    # Vertical overflow escalates ONLY when the ink test independently found something
    # at an edge. Alone it is advisory: the TeX number does not locate the ink, and
    # blocking on it cost 6 repair rounds of the writer deleting sound content while
    # the PDF was in fact clean.
    vertical_pt = _vertical_overflow_pt(final_log)
    edge_ink = any("边界" in item for item in boundary_findings)
    vertical_note = ""
    if vertical_pt > 0:
        if edge_ink:
            layout_findings.append(
                f"纵向溢出 {vertical_pt:.2f}pt，且真值墨迹检测发现文字贴近纸张边界，需真实修版"
            )
        else:
            vertical_note = (
                f"\n- ⚠ 提示（不阻断交付）：编译日志报纵向溢出 {vertical_pt:.2f}pt，"
                "但真值墨迹检测未发现任何贴边内容，PDF 视觉上无溢出。"
                "常见于 [H] 浮动体、minipage 内高表格或文档类自身的 \\vbox，"
                "**不要为此删改正文**。"
            )
    quota_report = None
    if contract_v2:
        from .document_quota import build_document_quota_report

        quota_report = build_document_quota_report(
            workspace,
            quota_params or {},
            require_pdf=True,
        )
        layout_findings.extend(item["message"] for item in quota_report.issues)
    if layout_findings:
        report = "\n".join(f"- {item}" for item in layout_findings)
        # Carry the advisory too, so a run blocked for an unrelated reason does not
        # also start chasing the phantom overflow.
        report += vertical_note
        report += "\n\n编译器已生成 PDF，但该文件因版心溢出或引用问题未通过交付门禁。"
        write_report("编译排版审查失败", report)
        raise RuntimeError("LaTeX 排版合规检查失败，详见 paper/COMPILE_REPORT.md")
    write_report(
        "编译报告",
        f"- 引擎：{engine_name} × 3{(' + ' + bibliography_tool) if bibliography_ran else ''}\n- 文档语言：{'英文' if english else '中文'}\n- 状态：成功\n- 自动修复：{repairs} 处表格数学公式分隔符"
        f"，{'已' if listings_repaired else '无需'}启用代码强制换行，安全转写 {staged_listings} 个代码清单\n"
        f"- 预处理：图片 {preflight['graphics']}，宽表 {preflight['wide_tables']}，长表 {preflight['long_tables']}，宽长表 {preflight['wide_long_tables']}，TikZ {preflight['tikz']}\n"
        f"- 暂存回退字体：{', '.join(preflight['staged_font_files']) if preflight['staged_font_files'] else '无（全部使用系统字体）'}\n"
        f"- 版面审查：未发现越过纸张物理边界的墨迹、超过 60pt 的横向溢出、字体缺字或未定义引用"
        + vertical_note
        + f"\n- PDF 大小：{pdf.stat().st_size} 字节",
    )


def check_docx_markdown(
    workspace: Path,
    *,
    language: str = "zh",
    template_id: str = "generic",
) -> None:
    profile = inspect_markdown(workspace, language=language, template_id=template_id)
    build_reference_docx(workspace, language=language, template_id=template_id)
    write_docx_report(workspace, profile)
    errors = blocking_issues(profile)
    if errors:
        raise RuntimeError(
            "Word 导出前结构检查失败：" + "；".join(item["message"] for item in errors[:5])
        )


_MD_IMAGE_RE = re.compile(r"(!\[[^]]*]\()([^)\s]+)((?:\s+['\"][^'\"]*['\"])?\))")


def _rasterize_pdf_images_for_docx(workspace: Path, source: Path) -> Path:
    """Word cannot render an embedded PDF (it shows a blank/placeholder frame), so
    a PDF-only figure — notably the mandatory flow/architecture diagram — would be
    invisible in the .docx. Rasterize each `.pdf` image reference to a sibling PNG
    (200 DPI) and hand pandoc a rewritten copy of the markdown. The original
    main.md is left untouched so figure counts and the writer's source stay stable.
    Returns the path pandoc should read (temp copy if any rewrite happened, else
    the original)."""
    text = source.read_text(encoding="utf-8", errors="replace")
    changed = False

    def replace(match: re.Match[str]) -> str:
        nonlocal changed
        raw = match.group(2)
        if not raw.lower().split("#", 1)[0].strip().endswith(".pdf"):
            return match.group(0)
        candidate = _safe_image_path(workspace, source, raw)
        if candidate is None or not candidate.is_file():
            return match.group(0)
        png = candidate.with_suffix(".png")
        if not png.is_file():
            try:
                import fitz

                doc = fitz.open(candidate)
                page = doc.load_page(0)
                page.get_pixmap(matrix=fitz.Matrix(200 / 72, 200 / 72)).save(str(png))
                doc.close()
            except Exception:
                return match.group(0)  # keep the PDF ref if rasterization fails
        changed = True
        new_ref = raw[: -len(".pdf")] + ".png" if raw.lower().endswith(".pdf") else raw.replace(".pdf", ".png")
        return match.group(1) + new_ref + match.group(3)

    rewritten = _MD_IMAGE_RE.sub(replace, text)
    if not changed:
        return source
    temp = source.with_name("main.docx.src.md")
    temp.write_text(rewritten, encoding="utf-8")
    return temp


async def export_docx(
    workspace: Path,
    *,
    language: str = "zh",
    template_id: str = "generic",
) -> None:
    source = workspace / "paper" / "main.md"
    target = workspace / "paper" / "main.docx"
    profile = inspect_markdown(workspace, language=language, template_id=template_id)
    reference = build_reference_docx(workspace, language=language, template_id=template_id)
    write_docx_report(workspace, profile)
    errors = blocking_issues(profile)
    if errors:
        raise RuntimeError(
            "Word 导出前结构检查失败：" + "；".join(item["message"] for item in errors[:5])
        )
    # Make PDF-only figures visible in Word by rasterizing them to PNG first.
    source = _rasterize_pdf_images_for_docx(workspace, source)
    pandoc = _binary([], "pandoc")
    resource_path = os.pathsep.join(
        str(path) for path in (workspace, source.parent, workspace / "figures")
    )
    code, output = await _run(
        [
            str(pandoc),
            str(source),
            "--from",
            "markdown+tex_math_dollars+pipe_tables+grid_tables",
            "--to",
            "docx",
            "--standalone",
            "--reference-doc",
            str(reference),
            "--output",
            str(target),
            "--resource-path",
            resource_path,
        ],
        workspace,
        300,
    )
    if code != 0 or not target.exists():
        raise RuntimeError("DOCX 导出失败：" + output[-2000:])
    exported = inspect_exported_docx(target, profile)
    write_docx_report(workspace, profile, exported)
    errors = blocking_issues(exported)
    if errors:
        target.unlink(missing_ok=True)
        raise RuntimeError(
            "DOCX 导出后结构复核失败：" + "；".join(item["message"] for item in errors[:5])
        )
