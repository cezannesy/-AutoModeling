from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps" / "api"))

from amodeling.services.deterministic import compile_latex


async def main() -> None:
    workspace = ROOT / "build-cache" / "font-report-smoke"
    if workspace.exists():
        shutil.rmtree(workspace)
    paper = workspace / "paper"
    paper.mkdir(parents=True)
    (paper / "main.tex").write_text(
        "\n".join(
            (
                r"\documentclass{ctexart}",
                r"\begin{document}",
                r"\section{字体策略验证}",
                "中文正文、English body、$x^2+y^2=1$。",
                "",
                r"\textsf{中文标题 English sans}\quad\texttt{print('font audit')}",
                r"\end{document}",
                "",
            )
        ),
        encoding="utf-8",
    )
    await compile_latex(workspace, english=False)
    report = (paper / "COMPILE_REPORT.md").read_text(encoding="utf-8")
    required = ("中文正文", "中文标题", "英文正文", "英文无衬线", "代码", "数学", "system", "miktex_open_source")
    missing = [value for value in required if value not in report]
    if missing:
        raise SystemExit("Font report is incomplete: " + ", ".join(missing))
    print(report, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
