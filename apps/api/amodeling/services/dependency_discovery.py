"""Discover user-installed runtimes without downloading or modifying them."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from pathlib import Path
from typing import Iterable


_PYTHON_PACKAGES = (
    ("fastapi", "fastapi"), ("uvicorn", "uvicorn"), ("pydantic", "pydantic"),
    ("httpx", "httpx"), ("bs4", "beautifulsoup4"), ("PIL", "pillow"),
    ("fitz", "PyMuPDF"), ("docx", "python-docx"), ("openpyxl", "openpyxl"),
    ("pandas", "pandas"), ("numpy", "numpy"), ("matplotlib", "matplotlib"),
    ("duckdb", "duckdb"),
)


def _first_existing(candidates: Iterable[str | None]) -> tuple[str | None, str]:
    for candidate in candidates:
        if not candidate:
            continue
        resolved = shutil.which(candidate)
        if resolved:
            return str(Path(resolved).resolve()), "PATH"
        path = Path(candidate)
        if path.is_file():
            return str(path.resolve()), "environment"
    return None, "missing"


def _command(identifier: str, name: str, candidates: Iterable[str | None]) -> dict[str, object]:
    path, source = _first_existing(candidates)
    return {"id": identifier, "name": name, "available": path is not None, "path": path, "source": source}


def dependency_report() -> dict[str, object]:
    """Return a current, read-only view of dependencies visible to the backend."""
    python_path, python_source = _first_existing((os.environ.get("MAS_PYTHON"), sys.executable, "python.exe", "python"))
    commands = (
        _command("powershell", "PowerShell", ("pwsh.exe", "pwsh", "powershell.exe", "powershell")),
        _command("cmd", "Command Prompt", (os.environ.get("COMSPEC"), "cmd.exe")),
        _command("bash", "Bash", ("bash.exe", "bash")),
        _command("xelatex", "XeLaTeX", ("xelatex.exe", "xelatex")),
        _command("pdflatex", "PDFLaTeX", ("pdflatex.exe", "pdflatex")),
        _command("pandoc", "Pandoc", ("pandoc.exe", "pandoc")),
        _command("ghostscript", "Ghostscript", ("gswin64c.exe", "gswin32c.exe", "gs")),
        _command("drawio", "Draw.io", (os.environ.get("MAS_DRAWIO_EXE"), "draw.io.exe", "drawio.exe", "draw.io", "drawio")),
        _command("pdftotext", "Poppler pdftotext", ("pdftotext.exe", "pdftotext")),
        _command("tesseract", "Tesseract OCR", ("tesseract.exe", "tesseract")),
    )
    packages = tuple({"module": module, "package": package, "available": importlib.util.find_spec(module) is not None} for module, package in _PYTHON_PACKAGES)
    return {
        "python": {"available": python_path is not None, "path": python_path, "source": python_source, "version": sys.version.split()[0]},
        "commands": commands,
        "python_packages": packages,
        "path_entries": len([entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]),
    }
