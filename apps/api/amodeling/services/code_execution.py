from __future__ import annotations

import ast
import hashlib
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable

from ..config import settings
from .paths import safe_path
from .policy import StepPolicy
from .process_control import run_bounded_process


_INTERNAL_PREFIXES = (
    ".mas/overlays",
    ".mas/commits",
    ".mas/backups",
    ".mas/artifact_store",
    ".mas/invalidated",
)
_WINDOWS_ABSOLUTE_RE = re.compile(r"^[a-zA-Z]:[/\\]")
_MODELING_PATH_RE = re.compile(r"(?:^|/)(?:\.\./)*modeling(?:/|$)", re.I)
# ``subprocess`` is deliberately NOT forbidden: the coding stage is allowed to
# spawn worker processes and invoke external solvers/tools for large parallel
# computations (a product decision — parallelism via multiprocessing already
# worked, and subprocess broadens it at an accepted isolation cost). Direct
# in-code networking stays blocked (socket/requests/httpx/urllib/ftplib) so
# network access remains routed through the controlled MCP tools; reflection and
# path-escape vectors (ctypes/importlib/runpy/winreg/webbrowser) stay blocked.
_FORBIDDEN_IMPORT_ROOTS = {
    "ctypes",
    "ftplib",
    "httpx",
    "importlib",
    "requests",
    "runpy",
    "socket",
    "urllib",
    "webbrowser",
    "winreg",
}


class CodeIsolationError(RuntimeError):
    pass


@dataclass(frozen=True)
class CleanPythonResult:
    returncode: int
    stdout: str
    stderr: str
    changed_paths: tuple[str, ...]
    output_hashes: tuple[tuple[str, str], ...]


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _runtime_python() -> Path:
    candidates: list[Path] = []
    configured = os.environ.get("MAS_PYTHON")
    if configured:
        candidates.append(Path(configured))
    candidates.append(Path(sys.executable))
    command = shutil.which("python") or shutil.which("py")
    if command:
        candidates.append(Path(command))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise RuntimeError("Python runtime is unavailable")


def _is_internal(relative: str) -> bool:
    return any(relative == prefix or relative.startswith(prefix + "/") for prefix in _INTERNAL_PREFIXES)


def _is_forbidden_source(relative: str) -> bool:
    lowered = relative.lower()
    parts = PurePosixPath(lowered).parts
    return (
        bool(parts and parts[0] == "modeling")
        or "legacy_unowned" in parts
        or lowered.endswith(".legacy_unowned")
        or _is_internal(relative)
        or "__pycache__" in parts
        or ".git" in parts
    )


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


class _IsolationVisitor(ast.NodeVisitor):
    def __init__(self, relative: str) -> None:
        self.relative = relative
        self.issues: list[str] = []
        self.sys_aliases = {"sys"}

    def _add(self, node: ast.AST, message: str) -> None:
        self.issues.append(f"{self.relative}:{getattr(node, 'lineno', 1)}: {message}")

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            module = alias.name.lower()
            if module == "modeling" or module.startswith("modeling."):
                self._add(node, "imports from modeling/** are forbidden")
            if module.split(".", 1)[0] in _FORBIDDEN_IMPORT_ROOTS:
                self._add(node, f"{module} is forbidden in the independent implementation stage")
            if module == "sys":
                self.sys_aliases.add(alias.asname or alias.name)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = (node.module or "").lower()
        if module == "modeling" or module.startswith("modeling.") or node.level >= 2:
            self._add(node, "imports outside code/** or from modeling/** are forbidden")
        if module.split(".", 1)[0] in _FORBIDDEN_IMPORT_ROOTS:
            self._add(node, f"{module} is forbidden in the independent implementation stage")
        if module == "importlib" and any(alias.name == "import_module" for alias in node.names):
            self._add(node, "dynamic importlib.import_module calls are forbidden")
        if module == "sys" and any(alias.name == "path" for alias in node.names):
            self._add(node, "access to sys.path is forbidden")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        dotted = _dotted_name(node)
        if dotted in {f"{alias}.path" for alias in self.sys_aliases}:
            self._add(node, "access to sys.path is forbidden")
        if dotted.endswith(".pardir") and dotted.split(".", 1)[0] == "os":
            self._add(node, "parent-directory traversal is forbidden")
        if dotted in {"os.environ", "pathlib.Path.home", "Path.home"}:
            self._add(node, f"{dotted} can expose files outside the clean workspace")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = _dotted_name(node.func)
        lowered = name.lower()
        if lowered in {
            "runpy.run_path",
            "runpy.run_module",
            "importlib.import_module",
            "__import__",
            "os.chdir",
            "os.getenv",
            "eval",
            "exec",
            "compile",
            "pathlib.path.home",
            "path.home",
        }:
            self._add(node, f"{name} can bypass the clean execution boundary")
        if lowered.endswith(".cwd"):
            parent = getattr(node, "parent", None)
            if isinstance(parent, ast.Attribute) and parent.attr == "parent":
                self._add(parent, "leaving the clean workspace through Path.cwd().parent is forbidden")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if not isinstance(node.value, str):
            return
        raw = node.value.strip()
        normalized = raw.replace("\\", "/")
        lowered = normalized.lower()
        if "legacy_unowned" in lowered:
            self._add(node, "legacy_unowned artifacts are forbidden")
        if _MODELING_PATH_RE.search(lowered) and ("/" in normalized or lowered.endswith(".py")):
            self._add(node, "literal paths into modeling/** are forbidden")
        if "../" in normalized or normalized.startswith(".."):
            self._add(node, "parent-directory path traversal is forbidden")
        if _WINDOWS_ABSOLUTE_RE.match(raw) or raw.startswith(("\\\\", "//")):
            self._add(node, "absolute filesystem paths are forbidden; use clean-workspace relative paths")


def _attach_parents(tree: ast.AST) -> None:
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            child.parent = parent  # type: ignore[attr-defined]


def audit_code_independence(workspace: Path) -> list[str]:
    """Return deterministic violations that could reconnect code to modeling artifacts."""

    code_root = workspace / "code"
    issues: list[str] = []
    if not code_root.is_dir():
        return ["code/: implementation directory is missing"]
    for path in sorted(code_root.rglob("*.py")):
        relative = path.relative_to(workspace).as_posix()
        if path.is_symlink():
            issues.append(f"{relative}: symbolic links are forbidden")
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=relative)
        except (OSError, UnicodeError, SyntaxError) as exc:
            issues.append(f"{relative}: Python source is not parseable: {exc}")
            continue
        _attach_parents(tree)
        visitor = _IsolationVisitor(relative)
        visitor.visit(tree)
        issues.extend(visitor.issues)
    return issues


def require_code_independence(workspace: Path) -> None:
    issues = audit_code_independence(workspace)
    if issues:
        raise CodeIsolationError("Code independence audit failed: " + "; ".join(issues[:12]))


def _iter_policy_files(workspace: Path, policy: StepPolicy) -> Iterable[tuple[Path, str]]:
    for path in sorted(workspace.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(workspace).as_posix()
        if _is_forbidden_source(relative) or not policy.can_read(relative):
            continue
        if path.is_symlink():
            raise CodeIsolationError(f"Readable symbolic link is forbidden: {relative}")
        yield path, relative


def _copy_inputs(workspace: Path, clean_root: Path, policy: StepPolicy) -> None:
    for source, relative in _iter_policy_files(workspace, policy):
        # Generated artifacts are deliberately absent. Every clean run must recreate
        # them instead of silently succeeding because a previous result was copied in.
        if policy.skill_name == "comp-code" and policy.can_write(relative):
            if not relative.startswith("code/"):
                continue
        target = clean_root.joinpath(*PurePosixPath(relative).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def _writable_manifest(root: Path, policy: StepPolicy) -> dict[str, str]:
    manifest: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if _is_forbidden_source(relative) or not policy.can_write(relative):
            continue
        if path.is_symlink():
            raise CodeIsolationError(f"Generated symbolic link is forbidden: {relative}")
        manifest[relative] = _digest(path)
    return manifest


def _atomic_copy_outputs(
    clean_root: Path,
    workspace: Path,
    changed: Iterable[str],
) -> None:
    for relative in changed:
        source = clean_root.joinpath(*PurePosixPath(relative).parts)
        target = safe_path(workspace, relative)
        if target.is_symlink():
            raise CodeIsolationError(f"Refusing to replace symbolic-link output: {relative}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".clean-run",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
        try:
            shutil.copy2(source, temporary)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


_IMPORT_LAUNCHER_NAME = "_mas_launch.py"
# The bundled interpreter is the Windows EMBEDDABLE distribution, which ships a
# ``python311._pth`` next to python.exe. When that file exists CPython builds
# sys.path solely from it and IGNORES PYTHONPATH entirely — so the PYTHONPATH we
# set in _clean_environment never reached the child, the script's own directory
# was not prepended either (PYTHONSAFEPATH=1), and `code/` ended up on no path at
# all. Every sibling import the skills document (`from common import ...`,
# `import q1`) therefore failed with ModuleNotFoundError, the per-problem
# solve() functions never ran, and the step shipped an all_results.json full of
# empty objects. This launcher restores the documented import surface without
# touching the shared runtime bundle (runtime/ is not shipped from the repo) and
# without putting sys.path manipulation inside code/** (which
# audit_code_independence forbids): it lives under .mas-clean-runtime/, prepends
# the clean root and its code/ directory, then hands off through runpy so the
# target still executes as __main__ and cwd stays at the clean root.
_IMPORT_LAUNCHER_SOURCE = '''\
import os
import runpy
import sys

_root = os.environ.get("MAS_CLEAN_WORKSPACE") or os.getcwd()
_paths = [_root, os.path.join(_root, "code")]
sys.path[:0] = [p for p in _paths if p not in sys.path]
_target = sys.argv[1]
del sys.argv[0]
runpy.run_path(_target, run_name="__main__")
'''


def _write_import_launcher(cache_root: Path) -> Path:
    """Materialize the sys.path bootstrap used to launch clean executions."""
    launcher = cache_root / _IMPORT_LAUNCHER_NAME
    launcher.write_text(_IMPORT_LAUNCHER_SOURCE, encoding="utf-8")
    return launcher


def _clean_environment(clean_root: Path) -> dict[str, str]:
    """Build a deterministic environment without project or user-data pointers."""

    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    runtime_python = _runtime_python().parent
    path_entries = [runtime_python, runtime_python / "Scripts", Path(system_root) / "System32"]
    environment = {
        "SystemRoot": system_root,
        "WINDIR": system_root,
        "COMSPEC": os.environ.get("COMSPEC", str(Path(system_root) / "System32" / "cmd.exe")),
        "PATH": os.pathsep.join(str(path) for path in path_entries if path.exists()),
        "PATHEXT": os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD"),
        "PROCESSOR_ARCHITECTURE": os.environ.get("PROCESSOR_ARCHITECTURE", "AMD64"),
        "NUMBER_OF_PROCESSORS": os.environ.get("NUMBER_OF_PROCESSORS", "1"),
        "PYTHONUTF8": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONSAFEPATH": "1",
        "PYTHONPATH": os.pathsep.join((str(clean_root), str(clean_root / "code"))),
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": str(clean_root / ".mas-clean-runtime" / "matplotlib"),
        "TMP": str(clean_root / ".mas-clean-runtime" / "tmp"),
        "TEMP": str(clean_root / ".mas-clean-runtime" / "tmp"),
        "HOME": str(clean_root / ".mas-clean-runtime" / "home"),
        "USERPROFILE": str(clean_root / ".mas-clean-runtime" / "home"),
        "APPDATA": str(clean_root / ".mas-clean-runtime" / "appdata"),
        "LOCALAPPDATA": str(clean_root / ".mas-clean-runtime" / "localappdata"),
        "MAS_CLEAN_WORKSPACE": str(clean_root),
    }
    return environment


async def run_clean_python(
    workspace: Path,
    script_path: str,
    policy: StepPolicy,
    *,
    args: Iterable[str] = (),
    timeout: int = 300,
    copy_outputs: bool = True,
) -> CleanPythonResult:
    """Run comp-code outside its overlay using only policy-approved inputs."""

    workspace = workspace.resolve()
    policy.require_execute(script_path)
    if policy.skill_name != "comp-code":
        raise CodeIsolationError("Clean implementation execution is restricted to comp-code")
    if Path(script_path).suffix.lower() != ".py":
        raise CodeIsolationError("Only Python entry points can use the clean implementation runner")
    require_code_independence(workspace)

    with tempfile.TemporaryDirectory(prefix="amodeling-code-") as temporary_dir:
        clean_root = Path(temporary_dir).resolve()
        try:
            clean_root.relative_to(workspace)
        except ValueError:
            pass
        else:
            raise CodeIsolationError("Clean execution directory must be outside the project workspace")

        _copy_inputs(workspace, clean_root, policy)
        script = safe_path(clean_root, script_path)
        if not script.is_file():
            raise CodeIsolationError(f"Clean execution entry point is missing: {script_path}")
        before = _writable_manifest(clean_root, policy)
        cache_root = clean_root / ".mas-clean-runtime"
        (cache_root / "tmp").mkdir(parents=True, exist_ok=True)
        (cache_root / "matplotlib").mkdir(parents=True, exist_ok=True)
        (cache_root / "home").mkdir(parents=True, exist_ok=True)
        (cache_root / "appdata").mkdir(parents=True, exist_ok=True)
        (cache_root / "localappdata").mkdir(parents=True, exist_ok=True)
        env = _clean_environment(clean_root)
        launcher = _write_import_launcher(cache_root)
        result = await run_bounded_process(
            [
                _runtime_python().as_posix(),
                launcher.as_posix(),
                script.as_posix(),
                *[str(value) for value in args],
            ],
            cwd=clean_root,
            timeout=max(1, min(600, int(timeout))),
            env=env,
        )
        stdout = result.stdout.decode("utf-8", errors="replace")[-20000:]
        stderr = result.stderr.decode("utf-8", errors="replace")[-20000:]
        if result.timed_out:
            raise CodeIsolationError("Clean Python execution timed out")
        if result.returncode != 0:
            detail = stderr.strip() or stdout.strip() or "no process output"
            raise CodeIsolationError(
                f"Clean Python execution failed with exit code {result.returncode}: {detail[-4000:]}"
            )
        after = _writable_manifest(clean_root, policy)
        changed = tuple(
            sorted(relative for relative, digest in after.items() if before.get(relative) != digest)
        )
        if copy_outputs:
            _atomic_copy_outputs(clean_root, workspace, changed)
        return CleanPythonResult(
            result.returncode,
            stdout,
            stderr,
            changed,
            tuple(sorted(after.items())),
        )
