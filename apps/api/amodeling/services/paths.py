from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path, PurePosixPath


def safe_path(root: Path, relative: str, *, allow_root: bool = False) -> Path:
    normalized = relative.replace("\\", "/").strip("/")
    if not normalized and allow_root:
        return root.resolve()
    pure = PurePosixPath(normalized)
    if not normalized or pure.is_absolute() or ".." in pure.parts:
        raise ValueError("无效或越界的工作区路径")
    resolved_root = root.resolve()
    resolved = (resolved_root / Path(*pure.parts)).resolve()
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError("路径超出工作区") from exc
    return resolved


def workspace_glob(root: Path, pattern: str) -> Iterator[Path]:
    """Expand a workspace glob with consistent ``directory/**`` semantics.

    ``pathlib.Path.glob('user_data/**')`` yields the directory itself, not its
    descendant files.  Skills and stage policies use ``/**`` to mean all
    descendants, so normalize that case before falling back to pathlib's glob.
    """
    normalized = str(pattern or "**/*").replace("\\", "/").strip("/")
    pure = PurePosixPath(normalized)
    if (
        not normalized
        or pure.is_absolute()
        or ".." in pure.parts
        or (len(normalized) >= 2 and normalized[1] == ":")
    ):
        raise ValueError("无效或越界的工作区 glob")

    if normalized == "**":
        yield from root.rglob("*")
        return
    if normalized.endswith("/**"):
        base_pattern = normalized[:-3].rstrip("/")
        bases = root.glob(base_pattern) if any(char in base_pattern for char in "*?[") else (safe_path(root, base_pattern),)
        for base in bases:
            if base.is_file():
                yield base
            elif base.is_dir():
                yield from base.rglob("*")
        return
    yield from root.glob(normalized)


def existing_workspace_path(root: Path, relative: str) -> tuple[str, Path]:
    """Resolve an existing path and repair the common Windows UTF-8/CP936 echo.

    Some SDK/CLI combinations decode UTF-8 tool output with CP936 before they
    echo a Chinese filename into the next tool call.  Recovery is accepted only
    when the repaired path exists inside the same workspace, so it cannot widen
    path permissions or redirect a write to an arbitrary target.
    """
    original = str(relative)
    candidate = safe_path(root, original)
    if candidate.exists():
        return original.replace("\\", "/"), candidate
    try:
        repaired = original.encode("cp936").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return original.replace("\\", "/"), candidate
    repaired_path = safe_path(root, repaired)
    if repaired_path.exists():
        return repaired.replace("\\", "/"), repaired_path
    return original.replace("\\", "/"), candidate


def list_workspace_files(root: Path) -> list[dict[str, object]]:
    files: list[dict[str, object]] = []
    if not root.exists():
        return files
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if any(part.startswith(".") for part in Path(relative).parts):
            continue
        files.append(
            {
                "name": path.name,
                "path": relative,
                "dir": path.parent.relative_to(root).as_posix().replace(".", ""),
                "size": path.stat().st_size,
                "modified_at": path.stat().st_mtime,
            }
        )
    return files
