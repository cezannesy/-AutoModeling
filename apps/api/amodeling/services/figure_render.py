"""Vector figure rendering for the paper-figure-html / paper-figure-drawio steps.

Two engines, both producing vector PDF that LaTeX ``\\includegraphics`` embeds
directly (no SVG package / inkscape needed):

* HTML  -> the Electron app in ``--mas-capture`` mode (Chromium ``printToPDF``,
  page sized to the content in px/96 with zero margins => one figure, one page,
  no whitespace, true vector). System fonts (Windows 雅黑) render CJK.
* .drawio -> the bundled ``draw.io.exe`` CLI (``--export --crop``).

Executables are located from environment set by the desktop launcher
(``MAS_ELECTRON_EXE`` / ``MAS_DRAWIO_EXE``); a source/dev checkout can override
them. Both run under ``run_bounded_process`` so a workflow pause/stop cancels an
in-flight render and its process is tracked.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

from .paths import existing_workspace_path, safe_path
from .process_control import ProcessOwner, run_bounded_process

RENDER_TIMEOUT_SECONDS = 180

# Bundled, self-contained MathJax v3 SVG build (Apache-2.0). SVG output needs no
# web fonts, so an inlined copy renders LaTeX fully offline inside the figure
# HTML before printToPDF. Lives beside the package (hot-patchable), mirroring
# the skill_library placement.
_MATHJAX_ASSET = Path(__file__).resolve().parent.parent / "figure_assets" / "mathjax-tex-svg.js"


def _has_math(html: str) -> bool:
    """Cheap check for TeX delimiters so non-math figures skip the 2MB payload."""
    if "\\(" in html or "\\[" in html or "$$" in html:
        return True
    # A lone '$' in CSS/JS is not math; require a plausible closing '$' on a line.
    import re as _re
    return bool(_re.search(r"(?<!\\)\$[^$\n]{1,400}?(?<!\\)\$", html))


def _inject_mathjax(html: str) -> str | None:
    """Return the HTML with an inline MathJax-SVG bundle + ready marker, or None.

    None means no LaTeX was found (render the original untouched). The injected
    config typesets $...$, \\(...\\), $$...$$ and \\[...\\], caches glyph paths
    locally, and on completion stamps a `.mas-mathjax-ready` marker element the
    capture step waits for before measuring/printing.
    """
    if not _has_math(html):
        return None
    try:
        mathjax_js = _MATHJAX_ASSET.read_text(encoding="utf-8")
    except OSError:
        return None  # asset missing → render raw rather than fail the figure
    config = (
        "<script>window.MathJax={"
        "tex:{inlineMath:[['$','$'],['\\\\(','\\\\)']],displayMath:[['$$','$$'],['\\\\[','\\\\]']]},"
        "svg:{fontCache:'local'},"
        "startup:{pageReady:function(){return MathJax.startup.defaultPageReady().then(function(){"
        "var m=document.createElement('div');m.className='mas-mathjax-ready';"
        "m.style.cssText='position:absolute;width:0;height:0;overflow:hidden';"
        "document.body.appendChild(m);});}}};</script>\n"
    )
    payload = config + "<script>" + mathjax_js + "</script>\n"
    # Inject just before </head> if present, else </body>, else prepend.
    for anchor in ("</head>", "</body>", "</html>"):
        idx = html.lower().rfind(anchor)
        if idx != -1:
            return html[:idx] + payload + html[idx:]
    return payload + html


def _electron_exe() -> str:
    configured = os.environ.get("MAS_ELECTRON_EXE", "").strip()
    if configured and Path(configured).is_file():
        return configured
    located = shutil.which("electron")
    if located:
        return located
    # Dev fallback: the workspace-local Electron binary.
    candidate = Path(__file__).resolve().parents[4] / "node_modules" / ".bin" / (
        "electron.cmd" if os.name == "nt" else "electron"
    )
    if candidate.is_file():
        return str(candidate)
    raise RuntimeError("HTML 渲染引擎不可用：未配置 MAS_ELECTRON_EXE")


def _drawio_exe() -> str:
    configured = os.environ.get("MAS_DRAWIO_EXE", "").strip()
    if configured and Path(configured).is_file():
        return configured
    located = shutil.which("draw.io") or shutil.which("drawio")
    if located:
        return located
    candidate = Path("__missing_drawio_executable__")
    if candidate.is_file():
        return str(candidate)
    raise RuntimeError("Draw.io 渲染引擎不可用：未找到 draw.io.exe")


def _fonts_env() -> dict[str, str]:
    return dict(os.environ)

    # Make bundled CJK fonts discoverable too, without disabling system 雅黑.


async def render_html(
    workspace: Path, html_relpath: str, out_relpath: str, *,
    workflow_id: str = "", width: int = 1280, wait_ms: int = 1200,
) -> dict[str, object]:
    """Render a workspace HTML file to a vector PDF (or PNG) in the workspace."""
    _, html_path = existing_workspace_path(workspace, html_relpath)
    out_path = safe_path(workspace, out_relpath)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fmt = "png" if out_path.suffix.lower() == ".png" else "pdf"
    # Offline math: if the figure HTML contains LaTeX, render a MathJax-injected
    # sibling instead of the raw file, and wait for the typeset-complete marker
    # so printToPDF measures the final (formula-laid-out) content. The sibling
    # lives in the same directory so any relative asset the HTML references still
    # resolves. Non-math HTML is rendered unchanged (no 2MB payload, no wait).
    render_file = html_path
    wait_selector: str | None = None
    injected_temp: Path | None = None
    try:
        source_html = html_path.read_text(encoding="utf-8", errors="replace")
        injected = _inject_mathjax(source_html)
    except OSError:
        injected = None
    if injected is not None:
        injected_temp = html_path.with_suffix(html_path.suffix + ".mas-mathjax.html")
        try:
            injected_temp.write_text(injected, encoding="utf-8")
            render_file = injected_temp
            wait_selector = ".mas-mathjax-ready"
        except OSError:
            injected_temp = None
            render_file = html_path
    try:
        with tempfile.TemporaryDirectory(prefix="mas-capture-") as tmp:
            result_path = Path(tmp) / "result.json"
            config_path = Path(tmp) / "config.json"
            target: dict[str, object] = {
                "file": str(render_file),
                "out": str(out_path),
                "format": fmt,
                "waitMs": int(wait_ms),
            }
            if wait_selector:
                target["waitForSelector"] = wait_selector
            config = {
                "viewport": {"width": int(width), "height": 800},
                "resultPath": str(result_path),
                "targets": [target],
            }
            config_path.write_text(json.dumps(config), encoding="utf-8")
            proc = await run_bounded_process(
                [_electron_exe(), "--mas-capture", str(config_path)],
                cwd=workspace,
                timeout=RENDER_TIMEOUT_SECONDS,
                env=_fonts_env(),
                owner=ProcessOwner(workflow_id=workflow_id) if workflow_id else None,
            )
            detail = ""
            try:
                detail = result_path.read_text(encoding="utf-8") if result_path.is_file() else ""
            except OSError:
                detail = ""
    finally:
        if injected_temp is not None:
            injected_temp.unlink(missing_ok=True)
    ok = proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0
    return {
        "ok": ok,
        "path": out_path.relative_to(workspace).as_posix(),
        "format": fmt,
        "bytes": out_path.stat().st_size if out_path.is_file() else 0,
        "engine": "electron_printToPDF",
        "error": None if ok else (proc.stderr.decode("utf-8", "replace")[-800:] or detail[-800:] or "render failed"),
    }


async def render_drawio(
    workspace: Path, drawio_relpath: str, out_relpath: str, *, workflow_id: str = "",
) -> dict[str, object]:
    """Export a workspace .drawio file to a cropped vector PDF in the workspace."""
    _, src_path = existing_workspace_path(workspace, drawio_relpath)
    out_path = safe_path(workspace, out_relpath)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    env = _fonts_env()
    # draw.io desktop CLI runs headless in export mode.
    proc = await run_bounded_process(
        [
            _drawio_exe(), "--export", "--crop", "--format", "pdf",
            "--output", str(out_path), str(src_path),
        ],
        cwd=workspace,
        timeout=RENDER_TIMEOUT_SECONDS,
        env=env,
        owner=ProcessOwner(workflow_id=workflow_id) if workflow_id else None,
    )
    ok = out_path.is_file() and out_path.stat().st_size > 0
    return {
        "ok": ok,
        "path": out_path.relative_to(workspace).as_posix(),
        "format": "pdf",
        "bytes": out_path.stat().st_size if out_path.is_file() else 0,
        "engine": "drawio_cli",
        "error": None if ok else (proc.stderr.decode("utf-8", "replace")[-800:] or "drawio export failed"),
    }
