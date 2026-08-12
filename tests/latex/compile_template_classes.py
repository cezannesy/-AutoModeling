from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps" / "api"))

from amodeling.config import settings
from amodeling.services.deterministic import _run, preprocess_latex
from amodeling.services.template_assets import stage_template_assets


CASES = (
    ("comp_apmcm", "apmcmthesis", True),
    ("comp_apmcm_zh", "MathorCupmodeling", False),
    ("comp_yangtze", "yrdmcm", False),
    ("comp_cumcm", "cumcmthesis", False),
    ("comp_diangong", "neepumcm", False),
    ("comp_liaoning", "nemcmthesis", False),
    ("comp_huashu", "JXUSTmodeling", False),
    ("comp_huawei", "gmcmthesis", False),
    ("comp_huazhong", "cumcmthesis", False),
    ("comp_mathorcup", "MathorCupmodeling", False),
    ("comp_mcm", "mcmthesis", True),
    ("comp_shuwei", "nmmcm", False),
    ("comp_stats", "ctexart", False),
    ("comp_wuyi", "cumcmthesis", False),
)


async def main() -> None:
    root = ROOT / "build-cache" / "template-class-smoke"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    binary_root = settings.runtime_dir / "texlive" / "texmfs" / "install" / "miktex" / "bin" / "x64"
    results: list[dict[str, object]] = []
    failures: list[str] = []

    for template_id, class_name, english in CASES:
        workspace = root / template_id
        paper = workspace / "paper"
        paper.mkdir(parents=True)
        (workspace / "figures").mkdir()
        stage_template_assets(template_id, workspace)
        title = "Offline template verification" if english else "离线模板验证"
        paragraph = (
            "This page verifies that every class dependency resolves from the bundled portable runtime."
            if english
            else "本页验证模板类文件的全部依赖均从应用内置便携运行时解析。"
        )
        (paper / "main.tex").write_text(
            "\n".join(
                (
                    rf"\documentclass{{{class_name}}}",
                    r"\begin{document}",
                    rf"\section{{{title}}}",
                    paragraph,
                    r"\end{document}",
                    "",
                )
            ),
            encoding="utf-8",
        )
        try:
            preprocess_latex(workspace, english=english)
            engine = binary_root / "xelatex.exe"
            code, output = await _run(
                [str(engine), "-interaction=nonstopmode", "-halt-on-error", "-file-line-error", "main.tex"],
                paper,
                180,
            )
            pdf = paper / "main.pdf"
            if code != 0 or not pdf.is_file() or pdf.stat().st_size < 1000:
                missing = ""
                marker = "not found"
                matching = [line.strip() for line in output.splitlines() if marker in line.lower()]
                if matching:
                    missing = " | " + " | ".join(matching[-3:])
                raise RuntimeError(f"exit={code}{missing}")
            results.append({"template": template_id, "class": class_name, "bytes": pdf.stat().st_size, "ok": True})
            print(f"PASS {template_id}: {class_name} ({pdf.stat().st_size} bytes)", flush=True)
        except Exception as exc:  # report all templates in one run
            failures.append(f"{template_id}: {exc}")
            results.append({"template": template_id, "class": class_name, "ok": False, "error": str(exc)})
            print(f"FAIL {template_id}: {exc}", flush=True)

    (root / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    if failures:
        raise SystemExit("Template compile failures:\n" + "\n".join(failures))


if __name__ == "__main__":
    asyncio.run(main())
