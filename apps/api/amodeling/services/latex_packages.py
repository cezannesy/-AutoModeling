from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from ..config import settings
from ..database import db, now
from .process_control import run_bounded_process


_PACKAGE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
_MISSING_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}\.(?:sty|cls)$", re.I)
_MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
_MAX_EXPANDED_BYTES = 256 * 1024 * 1024
_MAX_FILES = 20_000
_INSTALL_LOCK = asyncio.Lock()


class MissingLatexPackagesError(RuntimeError):
    def __init__(self, requests: list[dict[str, Any]]) -> None:
        self.requests = requests
        names = ", ".join(item["missing_file"] for item in requests)
        super().__init__(
            f"LaTeX dependencies are missing: {names}. "
            "Review and explicitly approve the managed package installation."
        )


def extract_missing_latex_files(log_text: str) -> list[str]:
    """Extract only TeX class/style file names from common engine diagnostics."""
    patterns = (
        r"(?:LaTeX\s+Error:\s*)?File\s+[`'\"]([^`'\"\r\n]+\.(?:sty|cls))[`'\"]\s+not\s+found",
        r"I\s+can(?:not|'t)\s+find\s+file\s+[`'\"]?([^`'\"\s]+\.(?:sty|cls))",
        r"required\s+file\s+[`'\"]?([^`'\"\s]+\.(?:sty|cls))[`'\"]?\s+is\s+missing",
    )
    found: set[str] = set()
    for pattern in patterns:
        for match in re.finditer(pattern, log_text, flags=re.I):
            raw = match.group(1).replace("\\", "/")
            if "/" in raw or ".." in raw:
                continue
            name = PurePosixPath(raw).name
            if _MISSING_FILE.fullmatch(name):
                found.add(name.lower())
    return sorted(found)


def _package_manifest_path() -> Path | None:
    return None


def _package_database_path() -> Path | None:
    return None


def _iter_manifest_sections(path: Path):
    section = ""
    values: dict[str, Any] = {}
    with path.open("r", encoding="utf-8", errors="replace") as source:
        for raw_line in source:
            line = raw_line.strip()
            if line.startswith("[") and line.endswith("]"):
                if section:
                    yield section, values
                section = line[1:-1]
                values = {"run": []}
                continue
            if not section or "=" not in line or line.startswith((";", "#")):
                continue
            key, value = line.split("=", 1)
            if key.casefold() == "run[]":
                values["run"].append(value.strip())
            else:
                values[key.casefold()] = value.strip()
    if section:
        yield section, values


def _read_ini_section(path: Path | None, wanted: str) -> dict[str, str]:
    if path is None:
        return {}
    current = ""
    values: dict[str, str] = {}
    with path.open("r", encoding="utf-8", errors="replace") as source:
        for raw_line in source:
            line = raw_line.strip()
            if line.startswith("[") and line.endswith("]"):
                if current.casefold() == wanted.casefold():
                    break
                current = line[1:-1]
                values = {}
                continue
            if current.casefold() != wanted.casefold() or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.casefold()] = value.strip()
    return values if current.casefold() == wanted.casefold() else {}


def discover_package_candidates(missing_file: str) -> list[dict[str, Any]]:
    missing_file = missing_file.lower()
    if not _MISSING_FILE.fullmatch(missing_file):
        return []
    manifest_path = _package_manifest_path()
    if manifest_path is None:
        return []
    candidates: list[dict[str, Any]] = []
    stem = Path(missing_file).stem.casefold()
    for package_id, values in _iter_manifest_sections(manifest_path):
        if not _PACKAGE_ID.fullmatch(package_id) or package_id.endswith(("__doc", "__source")):
            continue
        matching_paths = [
            path
            for path in values.get("run", [])
            if PurePosixPath(path.replace("\\", "/")).name.casefold() == missing_file
        ]
        if not matching_paths:
            continue
        mpm = _read_ini_section(_package_database_path(), package_id)
        try:
            archive_size = int(mpm.get("cabsize") or 0)
        except ValueError:
            archive_size = 0
        rank = 0 if package_id.casefold() == stem else 1 if any(f"/{stem}/" in f"/{path.casefold()}" for path in matching_paths) else 2
        candidates.append(
            {
                "package_id": package_id,
                "version": mpm.get("version") or values.get("version") or "",
                "package_type": mpm.get("type") or "",
                "expected_archive_md5": mpm.get("cabmd5") or "",
                "expected_archive_size": archive_size,
                "matched_paths": matching_paths,
                "rank": rank,
            }
        )
    return sorted(candidates, key=lambda item: (item["rank"], item["package_id"].casefold()))


def _workflow_id_for_workspace(workspace: Path) -> str | None:
    target = workspace.resolve()
    for row in db.all("SELECT id,workspace_dir FROM workflows"):
        try:
            if Path(row["workspace_dir"]).resolve() == target:
                return str(row["id"])
        except OSError:
            continue
    return None


def _request_payload(row: dict[str, Any]) -> dict[str, Any]:
    payload = dict(row)
    try:
        payload["installed_files"] = json.loads(payload.get("installed_files") or "[]")
    except json.JSONDecodeError:
        payload["installed_files"] = []
    payload["installable"] = (
        bool(payload.get("package_id"))
        and payload.get("package_type") == "TarLzma"
        and bool(payload.get("expected_archive_md5"))
        and int(payload.get("expected_archive_size") or 0) > 0
    )
    return payload


def record_missing_packages(workspace: Path, log_text: str) -> list[dict[str, Any]]:
    workflow_id = _workflow_id_for_workspace(workspace)
    if workflow_id is None:
        return []
    requests: list[dict[str, Any]] = []
    for missing_file in extract_missing_latex_files(log_text):
        existing = db.one(
            """SELECT * FROM latex_package_requests
               WHERE workflow_id=? AND missing_file=? AND status IN ('detected','installing','failed','unresolved')
               ORDER BY detected_at DESC LIMIT 1""",
            (workflow_id, missing_file),
        )
        if existing:
            requests.append(_request_payload(existing))
            continue
        candidates = discover_package_candidates(missing_file)
        candidate = next(
            (
                item
                for item in candidates
                if item["package_type"] == "TarLzma"
                and item["expected_archive_md5"]
                and item["expected_archive_size"] > 0
            ),
            next(iter(candidates), None),
        )
        request_id = f"texpkg_{uuid4().hex}"
        installable = bool(
            candidate
            and candidate["package_type"] == "TarLzma"
            and candidate["expected_archive_md5"]
            and candidate["expected_archive_size"] > 0
        )
        status = "detected" if installable else "unresolved"
        db.execute(
            """INSERT INTO latex_package_requests(
               id,workflow_id,missing_file,package_id,package_version,package_type,
               expected_archive_md5,expected_archive_size,status,detected_at,error_message)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                request_id,
                workflow_id,
                missing_file,
                candidate.get("package_id") if candidate else None,
                candidate.get("version") if candidate else None,
                candidate.get("package_type") if candidate else None,
                candidate.get("expected_archive_md5") if candidate else None,
                candidate.get("expected_archive_size") if candidate else None,
                status,
                now(),
                None
                if installable
                else (
                    "No exact package candidate exists in the locked MiKTeX package database."
                    if not candidate
                    else "The candidate lacks a complete signed archive manifest and cannot be installed safely."
                ),
            ),
        )
        row = db.one("SELECT * FROM latex_package_requests WHERE id=?", (request_id,))
        if row:
            requests.append(_request_payload(row))
    return requests


def list_package_requests(workflow_id: str) -> list[dict[str, Any]]:
    return [
        _request_payload(row)
        for row in db.all(
            "SELECT * FROM latex_package_requests WHERE workflow_id=? ORDER BY detected_at DESC",
            (workflow_id,),
        )
    ]


def recover_interrupted_package_installs() -> int:
    """A backend restart means no previous installer process can still be valid."""
    row = db.one("SELECT COUNT(*) AS count FROM latex_package_requests WHERE status='installing'")
    count = int(row["count"] if row else 0)
    db.execute(
        """UPDATE latex_package_requests SET status='failed',completed_at=?,
           error_message='Installation was interrupted by an application restart; explicit confirmation is required to retry.'
           WHERE status='installing'""",
        (now(),),
    )
    return count


def extension_search_environment() -> dict[str, str]:
    texmf = settings.miktex_extensions_dir / "texmf"
    if not texmf.is_dir():
        return {}
    separator = os.pathsep

    def search(*parts: str) -> str:
        roots = [str(texmf.joinpath(*part.split("/"))) + "//" for part in parts]
        return separator.join(roots) + separator

    return {
        "TEXINPUTS": search("tex", "tex/latex", "tex/generic"),
        "BIBINPUTS": search("bibtex/bib"),
        "BSTINPUTS": search("bibtex/bst"),
        "MFINPUTS": search("fonts/source", "metafont"),
        "TFMFONTS": search("fonts/tfm"),
        "T1FONTS": search("fonts/type1"),
        "OPENTYPEFONTS": search("fonts/opentype"),
        "TTFONTS": search("fonts/truetype"),
    }


def _miktex_binary(name: str) -> Path:
    located = shutil.which(name) or shutil.which(Path(name).stem)
    if not located:
        raise RuntimeError(f"System MiKTeX tool is unavailable: {name}")
    return Path(located)


def _validated_repository(value: str) -> str:
    candidate = value.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(candidate)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise RuntimeError("MiKTeX repository must be an HTTPS URL without embedded credentials")
    return candidate


async def _resolve_repository() -> str:
    configured = os.environ.get("MAS_MIKTEX_REPOSITORY", "").strip()
    if configured:
        return _validated_repository(configured)
    binary = _miktex_binary("mpm.exe")
    child_env = {
        **os.environ,
        "PATH": os.pathsep.join((str(binary.parent), str(Path(os.environ.get("WINDIR", "C:/Windows")) / "System32"))),
        "PYTHONUTF8": "1",
    }
    result = await run_bounded_process(
        [str(binary), "--pick-repository-url"],
        cwd=settings.miktex_extensions_dir,
        timeout=45,
        env=child_env,
        merge_stderr=True,
    )
    output = result.stdout.decode("utf-8", errors="replace")
    if result.timed_out or result.returncode != 0:
        raise RuntimeError(f"Unable to select a MiKTeX repository: {output[-1000:]}")
    urls = re.findall(r"https://[^\s\"']+", output)
    if not urls:
        raise RuntimeError("MiKTeX did not return an HTTPS package repository")
    return _validated_repository(urls[-1])


def _download_archive(url: str) -> tuple[bytes, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "AModeling/0.1 MiKTeX-extension"})
    with urllib.request.urlopen(request, timeout=90) as response:  # noqa: S310 - URL is HTTPS validated above
        final_url = _validated_repository(response.geturl())
        length = int(response.headers.get("Content-Length") or 0)
        if length > _MAX_ARCHIVE_BYTES:
            raise RuntimeError("MiKTeX package archive exceeds the 128 MB safety limit")
        data = response.read(_MAX_ARCHIVE_BYTES + 1)
    if len(data) > _MAX_ARCHIVE_BYTES:
        raise RuntimeError("MiKTeX package archive exceeds the 128 MB safety limit")
    return data, final_url


def _md5(data: bytes) -> str:
    try:
        return hashlib.md5(data, usedforsecurity=False).hexdigest()
    except TypeError:  # pragma: no cover - Python builds predating usedforsecurity
        return hashlib.md5(data).hexdigest()  # noqa: S324


def _safe_archive_files(data: bytes) -> list[tuple[PurePosixPath, bytes]]:
    files: list[tuple[PurePosixPath, bytes]] = []
    expanded = 0
    try:
        archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise RuntimeError("Downloaded MiKTeX archive is not a readable TarLzma package") from exc
    with archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            if not member.isfile() or member.issym() or member.islnk():
                raise RuntimeError("MiKTeX archive contains a disallowed link or special file")
            path = PurePosixPath(member.name.replace("\\", "/"))
            if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] != "texmf":
                raise RuntimeError("MiKTeX archive contains a path outside its texmf root")
            if member.size < 0:
                raise RuntimeError("MiKTeX archive contains an invalid file size")
            expanded += member.size
            if expanded > _MAX_EXPANDED_BYTES or len(files) >= _MAX_FILES:
                raise RuntimeError("MiKTeX archive exceeds expanded-size or file-count limits")
            stream = archive.extractfile(member)
            if stream is None:
                raise RuntimeError("MiKTeX archive member cannot be read")
            content = stream.read(member.size + 1)
            if len(content) != member.size:
                raise RuntimeError("MiKTeX archive member size does not match its header")
            files.append((path, content))
    if not files:
        raise RuntimeError("MiKTeX archive contains no installable files")
    return files


def _install_archive_files(request_id: str, files: list[tuple[PurePosixPath, bytes]]) -> list[dict[str, Any]]:
    root = settings.miktex_extensions_dir
    root.mkdir(parents=True, exist_ok=True)
    plan: list[tuple[PurePosixPath, bytes, str, Path]] = []
    for relative, content in files:
        digest = hashlib.sha256(content).hexdigest()
        target = root.joinpath(*relative.parts)
        if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise RuntimeError(f"Managed extension collision: {relative.as_posix()}")
        elif target.exists():
            disposition = "existing_extension"
        else:
            disposition = "installed_extension"
        plan.append((relative, content, disposition, target))
    with tempfile.TemporaryDirectory(prefix=f"{request_id}-", dir=root) as temporary:
        staging = Path(temporary)
        for relative, content, disposition, _target in plan:
            if disposition != "installed_extension":
                continue
            target = staging.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        installed: list[dict[str, Any]] = []
        for relative, content, disposition, target in plan:
            digest = hashlib.sha256(content).hexdigest()
            if disposition == "installed_extension" and not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(staging.joinpath(*relative.parts), target)
            installed.append(
                {
                    "path": relative.as_posix(),
                    "sha256": digest,
                    "size": len(content),
                    "disposition": disposition,
                }
            )
    return installed


def _write_audit(request_id: str, payload: dict[str, Any]) -> Path:
    audit_dir = settings.miktex_extensions_dir / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    target = audit_dir / f"{request_id}.json"
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, target)
    return target


async def install_package_requests(workflow_id: str, request_ids: list[str]) -> list[dict[str, Any]]:
    if not request_ids or len(request_ids) > 20 or len(set(request_ids)) != len(request_ids):
        raise ValueError("Select between 1 and 20 unique detected package requests")
    if any(not re.fullmatch(r"texpkg_[0-9a-f]{32}", value) for value in request_ids):
        raise ValueError("Invalid package request identifier")

    rows: list[dict[str, Any]] = []
    for request_id in request_ids:
        row = db.one(
            "SELECT * FROM latex_package_requests WHERE id=? AND workflow_id=?",
            (request_id, workflow_id),
        )
        if not row:
            raise KeyError(request_id)
        package_id = str(row.get("package_id") or "")
        if row["status"] not in {"detected", "failed"}:
            raise ValueError(f"Package request {request_id} is not awaiting confirmation")
        if not _PACKAGE_ID.fullmatch(package_id):
            raise ValueError(f"Package request {request_id} has no safe package candidate")
        if row.get("package_type") != "TarLzma":
            raise ValueError(f"Package {package_id} is not a supported TarLzma package")
        if not row.get("expected_archive_md5") or int(row.get("expected_archive_size") or 0) <= 0:
            raise ValueError(f"Package {package_id} lacks a complete trusted archive manifest")
        rows.append(row)

    async with _INSTALL_LOCK:
        repository = await _resolve_repository()
        results: list[dict[str, Any]] = []
        for row in rows:
            request_id = str(row["id"])
            package_id = str(row["package_id"])
            confirmed_at = now()
            db.execute(
                """UPDATE latex_package_requests SET status='installing',confirmed_at=?,
                   repository_url=?,error_message=NULL WHERE id=?""",
                (confirmed_at, repository, request_id),
            )
            try:
                archive_url = f"{repository}/{urllib.parse.quote(package_id, safe='')}.tar.lzma"
                data, final_url = await asyncio.to_thread(_download_archive, archive_url)
                expected_size = int(row.get("expected_archive_size") or 0)
                expected_md5 = str(row.get("expected_archive_md5") or "").lower()
                if expected_size and len(data) != expected_size:
                    raise RuntimeError(
                        f"Archive size mismatch for {package_id}: expected {expected_size}, received {len(data)}"
                    )
                if not expected_md5 or _md5(data) != expected_md5:
                    raise RuntimeError(f"Archive checksum mismatch for {package_id}")
                archive_sha256 = hashlib.sha256(data).hexdigest()
                files = _safe_archive_files(data)
                missing_file = str(row["missing_file"]).casefold()
                if not any(path.name.casefold() == missing_file for path, _content in files):
                    raise RuntimeError(
                        f"Package {package_id} does not contain the detected file {missing_file}"
                    )
                installed_files = _install_archive_files(request_id, files)
                completed_at = now()
                audit = {
                    "request_id": request_id,
                    "workflow_id": workflow_id,
                    "missing_file": row["missing_file"],
                    "package_id": package_id,
                    "package_version": row.get("package_version") or "",
                    "repository": repository,
                    "source_url": final_url,
                    "archive_sha256": archive_sha256,
                    "expected_archive_md5": expected_md5,
                    "confirmed_at": confirmed_at,
                    "completed_at": completed_at,
                    "installed_files": installed_files,
                }
                audit_path = _write_audit(request_id, audit)
                db.execute(
                    """UPDATE latex_package_requests SET status='installed',archive_sha256=?,
                       installed_files=?,audit_path=?,completed_at=?,error_message=NULL WHERE id=?""",
                    (
                        archive_sha256,
                        json.dumps(installed_files, ensure_ascii=False, separators=(",", ":")),
                        str(audit_path),
                        completed_at,
                        request_id,
                    ),
                )
            except Exception as exc:
                error = str(exc)[:4000]
                audit_path = _write_audit(
                    request_id,
                    {
                        "request_id": request_id,
                        "workflow_id": workflow_id,
                        "missing_file": row["missing_file"],
                        "package_id": package_id,
                        "repository": repository,
                        "confirmed_at": confirmed_at,
                        "failed_at": now(),
                        "error": error,
                    },
                )
                db.execute(
                    """UPDATE latex_package_requests SET status='failed',audit_path=?,
                       error_message=?,completed_at=? WHERE id=?""",
                    (str(audit_path), error, now(), request_id),
                )
                raise RuntimeError(error) from exc
            current = db.one("SELECT * FROM latex_package_requests WHERE id=?", (request_id,))
            if current:
                results.append(_request_payload(current))
        return results
