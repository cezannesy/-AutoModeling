from __future__ import annotations

import sys
from pathlib import Path

from amodeling.services.dependency_discovery import dependency_report


def test_dependency_report_detects_the_running_user_python() -> None:
    report = dependency_report()

    assert report["python"]["available"] is True
    assert Path(str(report["python"]["path"])).resolve() == Path(sys.executable).resolve()
    assert {item["id"] for item in report["commands"]} >= {"powershell", "cmd", "bash", "xelatex", "pandoc"}
    assert {item["module"] for item in report["python_packages"]} >= {"fastapi", "uvicorn", "pandas"}
