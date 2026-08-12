from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import unicodedata
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Iterable

from fastapi import UploadFile

from ..config import APP_NAME, APP_VERSION, settings
from ..database import db, now
from ..schemas import WorkflowCreate
from .workflow_engine import engine


ARCHIVE_FORMAT = "amodeling-project"
ARCHIVE_SCHEMA_VERSION = 3

# Project archives must remain bounded independently of the web server's body limit.
MAX_UPLOAD_BYTES = 2 * 1024**3
MAX_MEMBER_COUNT = 50_000
MAX_MEMBER_BYTES = 2 * 1024**3
MAX_EXPANDED_BYTES = 8 * 1024**3
MAX_COMPRESSION_RATIO = 200.0
MAX_METADATA_BYTES = 128 * 1024**2
MAX_REDACT_IN_MEMORY = 16 * 1024**2
IO_CHUNK_SIZE = 1024 * 1024

_ALLOWED_COMPRESSION = {
    zipfile.ZIP_STORED,
    zipfile.ZIP_DEFLATED,
    zipfile.ZIP_BZIP2,
    zipfile.ZIP_LZMA,
}
_INTERNAL_PREFIXES = (
    ".feedback",
    ".mas/overlays",
    ".mas/commits",
    ".mas/backups",
    ".mas/artifact_store",
    ".mas/invalidated",
)
_SECRET_FILENAMES = {
    ".env",
    "credentials.json",
    "secrets.json",
    "api-keys.json",
    "api_keys.json",
}
_SECRET_KEYS = re.compile(
    r"(?:api[_-]?key|apikey|authorization|access[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|password|passwd|cookie)",
    re.IGNORECASE,
)
_SECRET_BYTES = (
    re.compile(rb"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(rb"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{12,}=*"),
    re.compile(
        rb"(?i)((?:api[_-]?key|apikey|authorization|access[_-]?token|client[_-]?secret)"
        rb"[\x20\t\"']*[:=][\x20\t\"']*)([A-Za-z0-9._~+/-]{12,}=*)"
    ),
)
_SECRET_TEXT = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{12,}=*"),
    re.compile(
        r"(?i)((?:api[_-]?key|apikey|authorization|access[_-]?token|client[_-]?secret)"
        r"[\s\"']*[:=][\s\"']*)([A-Za-z0-9._~+/-]{12,}=*)"
    ),
)
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


class ArchiveError(ValueError):
    pass


class ArchiveLimitError(ArchiveError):
    pass


@dataclass(frozen=True)
class ValidatedArchive:
    root: Path
    workflow: dict[str, Any]
    records: dict[str, Path]

    @property
    def workspace(self) -> Path:
        return self.root / "workspace"


@dataclass(frozen=True)
class RecordSpec:
    name: str
    sql: str


RECORD_SPECS = (
    RecordSpec("workflow_runs", "SELECT * FROM workflow_runs WHERE workflow_id=? ORDER BY attempt,id"),
    RecordSpec("step_runs", "SELECT * FROM step_runs WHERE workflow_id=? ORDER BY created_at,id"),
    RecordSpec("step_attempts", "SELECT * FROM step_attempts WHERE workflow_id=? ORDER BY started_at,id"),
    RecordSpec("agent_sessions", "SELECT * FROM agent_sessions WHERE workflow_id=? ORDER BY created_at,id"),
    RecordSpec(
        "agent_session_turns",
        "SELECT t.* FROM agent_session_turns t JOIN agent_sessions s ON s.id=t.session_id "
        "WHERE s.workflow_id=? ORDER BY t.started_at,t.id",
    ),
    RecordSpec("runtime_events", "SELECT * FROM runtime_events WHERE workflow_id=? ORDER BY id"),
    RecordSpec(
        "subagent_definitions",
        "SELECT DISTINCT d.* FROM subagent_definitions d JOIN subagent_runs r ON r.definition_id=d.id "
        "WHERE r.workflow_id=? ORDER BY d.skill_name,d.role",
    ),
    RecordSpec("subagent_runs", "SELECT * FROM subagent_runs WHERE workflow_id=? ORDER BY created_at,id"),
    RecordSpec("gate_runs", "SELECT * FROM gate_runs WHERE workflow_id=? ORDER BY created_at,id"),
    RecordSpec("editor_messages", "SELECT * FROM editor_messages WHERE workflow_id=? ORDER BY id"),
    RecordSpec("memory_snapshots", "SELECT * FROM memory_snapshots WHERE workflow_id=? ORDER BY created_at,id"),
    RecordSpec("quality_issues", "SELECT * FROM quality_issues WHERE workflow_id=? ORDER BY created_at,id"),
    RecordSpec("citation_records", "SELECT * FROM citation_records WHERE workflow_id=? ORDER BY created_at,id"),
    RecordSpec("editor_proposals", "SELECT * FROM editor_proposals WHERE workflow_id=? ORDER BY created_at,id"),
    RecordSpec("file_versions", "SELECT * FROM file_versions WHERE workflow_id=? ORDER BY created_at,id"),
    RecordSpec("checkpoints", "SELECT * FROM checkpoints WHERE workflow_id=? ORDER BY id"),
    RecordSpec("step_revisions", "SELECT * FROM step_revisions WHERE workflow_id=? ORDER BY created_at,id"),
    RecordSpec(
        "checkpoint_feedback",
        "SELECT cf.* FROM checkpoint_feedback cf JOIN step_revisions sr ON sr.id=cf.revision_id "
        "WHERE sr.workflow_id=? ORDER BY cf.created_at,cf.id",
    ),
    RecordSpec("artifact_versions", "SELECT * FROM artifact_versions WHERE workflow_id=? ORDER BY file_path,version"),
    RecordSpec("tool_executions", "SELECT * FROM tool_executions WHERE workflow_id=? ORDER BY created_at,id"),
    RecordSpec("event_log", "SELECT * FROM event_log WHERE workflow_id=? ORDER BY id"),
    RecordSpec("workflow_logs", "SELECT * FROM workflow_logs WHERE workflow_id=? ORDER BY id"),
)


def _json_bytes(value: Any, *, pretty: bool = False) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        indent=2 if pretty else None,
        separators=None if pretty else (",", ":"),
    ).encode("utf-8")


def _redact_text(value: str) -> str:
    result = value
    for pattern in _SECRET_TEXT:
        if pattern.groups >= 2:
            result = pattern.sub(lambda match: match.group(1) + "<redacted>", result)
        else:
            result = pattern.sub("<redacted>", result)
    return result


def _sanitize(value: Any, key: str = "") -> Any:
    if _SECRET_KEYS.search(key):
        return "<redacted>"
    if isinstance(value, dict):
        return {str(item_key): _sanitize(item_value, str(item_key)) for item_key, item_value in value.items()}
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in {"{", "["}:
            try:
                decoded = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                pass
            else:
                return json.dumps(_sanitize(decoded), ensure_ascii=False, separators=(",", ":"))
        return _redact_text(value)
    return value


def _redact_bytes(data: bytes) -> tuple[bytes, bool]:
    changed = False
    result = data
    for pattern in _SECRET_BYTES:
        if pattern.groups >= 2:
            updated = pattern.sub(lambda match: match.group(1) + b"<redacted>", result)
        else:
            updated = pattern.sub(b"<redacted>", result)
        changed = changed or updated != result
        result = updated
    return result, changed


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(IO_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _archive_temp_path(suffix: str = ".zip") -> Path:
    settings.exports_dir.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        dir=settings.exports_dir,
        prefix="amodeling-",
        suffix=suffix,
        delete=False,
    )
    path = Path(handle.name)
    handle.close()
    return path


def remove_temp_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _is_internal(relative: str) -> bool:
    normalized = relative.replace("\\", "/").strip("/")
    return any(normalized == prefix or normalized.startswith(prefix + "/") for prefix in _INTERNAL_PREFIXES)


def _is_secret_file(relative: str) -> bool:
    path = PurePosixPath(relative)
    name = path.name.casefold()
    return name in _SECRET_FILENAMES or name.startswith(".env.") or name.endswith((".pem", ".key", ".p12", ".pfx"))


def _stream_file_to_zip(
    archive: zipfile.ZipFile,
    source: Path,
    member: str,
) -> tuple[int, str, bool]:
    before = source.stat()
    sanitized = False
    data: bytes | None = None
    if before.st_size <= MAX_REDACT_IN_MEMORY:
        raw = source.read_bytes()
        data, sanitized = _redact_bytes(raw)

    digest = hashlib.sha256()
    written = 0
    with archive.open(member, "w", force_zip64=True) as target:
        if data is not None:
            target.write(data)
            digest.update(data)
            written = len(data)
        else:
            # Scan large files before adding them; a secret-bearing member cannot be
            # removed reliably after it has been written to a ZIP central directory.
            overlap = b""
            with source.open("rb") as scanner:
                for chunk in iter(lambda: scanner.read(IO_CHUNK_SIZE), b""):
                    sample = overlap + chunk
                    if any(pattern.search(sample) for pattern in _SECRET_BYTES):
                        raise ArchiveError(f"File contains an API credential and cannot be exported: {member}")
                    overlap = sample[-512:]
            with source.open("rb") as handle:
                for chunk in iter(lambda: handle.read(IO_CHUNK_SIZE), b""):
                    target.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
    after = source.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ArchiveError(f"File changed during export: {member}")
    return written, digest.hexdigest(), sanitized


def _write_record_file(path: Path, sql: str, workflow_id: str) -> int:
    count = 0
    with db.connect() as conn, path.open("w", encoding="utf-8", newline="\n") as output:
        cursor = conn.execute(sql, (workflow_id,))
        output.write("[")
        first = True
        while True:
            rows = cursor.fetchmany(250)
            if not rows:
                break
            for row in rows:
                if not first:
                    output.write(",")
                output.write(json.dumps(_sanitize(dict(row)), ensure_ascii=False, separators=(",", ":")))
                first = False
                count += 1
        output.write("]")
    return count


def build_project_archive(workflow: dict[str, Any]) -> Path:
    archive_path = _archive_temp_path()
    workspace = Path(workflow["workspace_dir"])
    temp_records = Path(tempfile.mkdtemp(dir=settings.exports_dir, prefix="archive-records-"))
    try:
        public_workflow = _sanitize(
            {
                "template": workflow["template"],
                "title": workflow["title"],
                "params": workflow["params"],
                "enable_checkpoints": bool(workflow["enable_checkpoints"]),
                "provider_group": workflow.get("provider_group") or "openai",
                "agent_runtime": workflow.get("agent_runtime") or "codex_sdk",
                "runtime_snapshot": workflow.get("runtime_snapshot") or {},
                "skill_catalog_id": workflow.get("skill_catalog_id"),
                "source_id": workflow["id"],
                "status": workflow["status"],
                "current_step": workflow.get("current_step"),
                "created_at": workflow["created_at"],
                "updated_at": workflow["updated_at"],
                "steps": workflow.get("steps", []),
            }
        )
        inventory: list[dict[str, Any]] = []
        excluded: list[dict[str, str]] = []
        record_inventory: dict[str, dict[str, Any]] = {}
        with zipfile.ZipFile(
            archive_path,
            "w",
            compression=zipfile.ZIP_STORED,
            allowZip64=True,
        ) as archive:
            # The direct create fields keep packages consumable by the legacy importer.
            legacy = {
                key: public_workflow[key]
                for key in (
                    "template", "title", "params", "enable_checkpoints",
                    "provider_group", "agent_runtime",
                )
            }
            archive.writestr("workflow.json", _json_bytes(legacy, pretty=True))

            for spec in RECORD_SPECS:
                record_path = temp_records / f"{spec.name}.json"
                count = _write_record_file(record_path, spec.sql, str(workflow["id"]))
                member = f"records/{spec.name}.json"
                size, digest, _ = _stream_file_to_zip(archive, record_path, member)
                record_inventory[spec.name] = {"path": member, "count": count, "size": size, "sha256": digest}

            if workspace.exists():
                for source in sorted(workspace.rglob("*")):
                    if not source.is_file():
                        continue
                    relative = source.relative_to(workspace).as_posix()
                    if _is_internal(relative):
                        excluded.append({"path": relative, "reason": "execution_internal"})
                        continue
                    if _is_secret_file(relative):
                        excluded.append({"path": relative, "reason": "credential_file"})
                        continue
                    member = f"workspace/{relative}"
                    size, digest, sanitized = _stream_file_to_zip(archive, source, member)
                    inventory.append(
                        {
                            "path": member,
                            "size": size,
                            "sha256": digest,
                            "sanitized": sanitized,
                        }
                    )

            manifest = {
                "format": ARCHIVE_FORMAT,
                "schema_version": ARCHIVE_SCHEMA_VERSION,
                "created_at": now(),
                "producer": {"name": APP_NAME, "version": APP_VERSION},
                "workflow": public_workflow,
                "records": record_inventory,
                "files": inventory,
                "excluded_files": excluded,
            }
            archive.writestr("archive_manifest.json", _json_bytes(manifest, pretty=True))
        return archive_path
    except Exception:
        remove_temp_file(archive_path)
        raise
    finally:
        shutil.rmtree(temp_records, ignore_errors=True)


def build_batch_archive(workflows: Iterable[dict[str, Any]]) -> Path:
    output = _archive_temp_path()
    projects: list[Path] = []
    try:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for workflow in workflows:
                project = build_project_archive(workflow)
                projects.append(project)
                archive.write(project, f"{workflow['id']}.zip")
        return output
    except Exception:
        remove_temp_file(output)
        raise
    finally:
        for project in projects:
            remove_temp_file(project)


async def save_upload(upload: UploadFile) -> Path:
    incoming_dir = settings.workspaces_dir / ".imports"
    incoming_dir.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(dir=incoming_dir, prefix="upload-", suffix=".zip", delete=False)
    path = Path(handle.name)
    total = 0
    try:
        while chunk := await upload.read(IO_CHUNK_SIZE):
            total += len(chunk)
            if total > MAX_UPLOAD_BYTES:
                raise ArchiveLimitError(f"Archive exceeds the {MAX_UPLOAD_BYTES} byte upload limit")
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())
    except Exception:
        handle.close()
        remove_temp_file(path)
        raise
    finally:
        if not handle.closed:
            handle.close()
        await upload.close()
    if total == 0:
        remove_temp_file(path)
        raise ArchiveError("Archive is empty")
    return path


def _safe_member_name(name: str) -> str:
    if not name or "\x00" in name:
        raise ArchiveError("Archive contains an empty or NUL path")
    normalized = unicodedata.normalize("NFC", name.replace("\\", "/"))
    if normalized.startswith(("/", "//")) or re.match(r"^[A-Za-z]:", normalized):
        raise ArchiveError(f"Archive contains an absolute path: {name}")
    pure = PurePosixPath(normalized)
    if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        raise ArchiveError(f"Archive path escapes the package root: {name}")
    for part in pure.parts:
        if ":" in part or part.endswith((" ", ".")) or any(ord(char) < 32 for char in part):
            raise ArchiveError(f"Archive path is not valid on Windows: {name}")
        if part.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
            raise ArchiveError(f"Archive path uses a Windows device name: {name}")
    return pure.as_posix()


def _validate_members(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    members: dict[str, zipfile.ZipInfo] = {}
    expanded = 0
    entries = archive.infolist()
    if len(entries) > MAX_MEMBER_COUNT:
        raise ArchiveLimitError(f"Archive contains more than {MAX_MEMBER_COUNT} entries")
    for info in entries:
        name = _safe_member_name(info.filename)
        collision_key = name.casefold()
        if collision_key in members:
            raise ArchiveError(f"Archive contains a duplicate Windows path: {name}")
        members[collision_key] = info
        if info.flag_bits & 0x1:
            raise ArchiveError(f"Encrypted ZIP members are not supported: {name}")
        mode = (info.external_attr >> 16) & 0xFFFF
        if mode and stat.S_ISLNK(mode):
            raise ArchiveError(f"Symbolic links are not supported: {name}")
        if info.compress_type not in _ALLOWED_COMPRESSION:
            raise ArchiveError(f"Unsupported ZIP compression method for {name}")
        if info.file_size < 0 or info.compress_size < 0 or info.file_size > MAX_MEMBER_BYTES:
            raise ArchiveLimitError(f"Archive member is too large: {name}")
        expanded += info.file_size
        if expanded > MAX_EXPANDED_BYTES:
            raise ArchiveLimitError(f"Expanded archive exceeds {MAX_EXPANDED_BYTES} bytes")
        if info.file_size:
            if info.compress_size == 0 or info.file_size / info.compress_size > MAX_COMPRESSION_RATIO:
                raise ArchiveLimitError(f"Suspicious compression ratio for {name}")
    return members


def _extract_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    actual = 0
    with archive.open(info, "r") as source, destination.open("xb") as target:
        while chunk := source.read(IO_CHUNK_SIZE):
            actual += len(chunk)
            if actual > info.file_size or actual > MAX_MEMBER_BYTES:
                raise ArchiveLimitError(f"Archive member expanded beyond its declared size: {info.filename}")
            target.write(chunk)
    if actual != info.file_size:
        raise ArchiveError(f"Archive member size mismatch: {info.filename}")


def _load_json(path: Path, *, maximum: int = MAX_METADATA_BYTES) -> Any:
    if path.stat().st_size > maximum:
        raise ArchiveLimitError(f"Archive metadata is too large: {path.name}")
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ArchiveError(f"Invalid JSON metadata: {path.name}") from exc


def _validate_workflow(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ArchiveError("workflow.json must be a JSON object")
    if "workflow" in value and isinstance(value["workflow"], dict):
        value = value["workflow"]
    allowed = {
        "template", "title", "params", "enable_checkpoints",
        "provider_group", "agent_runtime",
    }
    create = {key: value[key] for key in allowed if key in value}
    try:
        return WorkflowCreate.model_validate(
            create, context={"preserve_document_contract": True}
        ).model_dump()
    except Exception as exc:
        raise ArchiveError(f"Invalid workflow manifest: {exc}") from exc


def _validate_manifest(root: Path, manifest: Any, members: dict[str, zipfile.ZipInfo]) -> dict[str, Path]:
    if not isinstance(manifest, dict):
        raise ArchiveError("archive_manifest.json must be a JSON object")
    if manifest.get("format") != ARCHIVE_FORMAT:
        raise ArchiveError("Unsupported project archive format")
    version = manifest.get("schema_version")
    if not isinstance(version, int) or not 1 <= version <= ARCHIVE_SCHEMA_VERSION:
        raise ArchiveError(f"Unsupported project archive schema: {version!r}")
    records = manifest.get("records", {})
    files = manifest.get("files", [])
    if not isinstance(records, dict) or not isinstance(files, list):
        raise ArchiveError("Archive manifest records/files must use the documented schema")

    referenced: set[str] = set()
    record_paths: dict[str, Path] = {}
    entries: list[tuple[str, dict[str, Any]]] = []
    for name, descriptor in records.items():
        if not isinstance(name, str) or not isinstance(descriptor, dict):
            raise ArchiveError("Invalid record inventory entry")
        if not isinstance(descriptor.get("count"), int) or descriptor["count"] < 0:
            raise ArchiveError(f"Invalid record count for {name}")
        entries.append((f"record {name}", descriptor))
    for descriptor in files:
        if not isinstance(descriptor, dict):
            raise ArchiveError("Invalid workspace file inventory entry")
        entries.append(("workspace file", descriptor))

    for label, descriptor in entries:
        path_value = descriptor.get("path")
        digest = descriptor.get("sha256")
        size = descriptor.get("size")
        if not isinstance(path_value, str) or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ArchiveError(f"Invalid {label} hash inventory")
        normalized = _safe_member_name(path_value)
        key = normalized.casefold()
        if key in referenced:
            raise ArchiveError(f"Manifest references a path more than once: {normalized}")
        referenced.add(key)
        info = members.get(key)
        if not info or info.is_dir():
            raise ArchiveError(f"Manifest references a missing member: {normalized}")
        if not isinstance(size, int) or size != info.file_size:
            raise ArchiveError(f"Manifest size mismatch: {normalized}")
        extracted = root.joinpath(*PurePosixPath(normalized).parts)
        if _sha256_file(extracted) != digest:
            raise ArchiveError(f"Manifest hash mismatch: {normalized}")

    packaged = {
        _safe_member_name(info.filename).casefold()
        for info in members.values()
        if not info.is_dir()
        and _safe_member_name(info.filename).startswith(("records/", "workspace/"))
    }
    if packaged != referenced:
        unexpected = sorted(packaged - referenced)
        missing = sorted(referenced - packaged)
        detail = (unexpected or missing or ["unknown"])[0]
        raise ArchiveError(f"Manifest does not inventory every project member: {detail}")

    for name, descriptor in records.items():
        normalized = _safe_member_name(str(descriptor["path"]))
        if not normalized.startswith("records/"):
            raise ArchiveError(f"Record inventory points outside records/: {normalized}")
        record_path = root.joinpath(*PurePosixPath(normalized).parts)
        value = _load_json(record_path)
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise ArchiveError(f"Record file {name} must contain a JSON array of objects")
        if len(value) != descriptor["count"]:
            raise ArchiveError(f"Record count mismatch: {name}")
        record_paths[name] = record_path
    return record_paths


def validate_and_extract(archive_path: Path) -> ValidatedArchive:
    import_root = settings.workspaces_dir / ".imports"
    import_root.mkdir(parents=True, exist_ok=True)
    extracted = Path(tempfile.mkdtemp(dir=import_root, prefix="validated-"))
    try:
        try:
            archive = zipfile.ZipFile(archive_path, "r")
        except zipfile.BadZipFile as exc:
            raise ArchiveError("Invalid ZIP archive") from exc
        with archive:
            members = _validate_members(archive)
            workflow_info = members.get("workflow.json")
            if not workflow_info or workflow_info.is_dir():
                raise ArchiveError("Archive is missing workflow.json")
            for info in archive.infolist():
                if info.is_dir():
                    continue
                normalized = _safe_member_name(info.filename)
                if normalized == "workflow.json" or normalized == "archive_manifest.json" or normalized.startswith(("workspace/", "records/")):
                    destination = extracted.joinpath(*PurePosixPath(normalized).parts)
                    _extract_member(archive, info, destination)

        workflow = _validate_workflow(_load_json(extracted / "workflow.json"))
        manifest_path = extracted / "archive_manifest.json"
        records: dict[str, Path] = {}
        if manifest_path.exists():
            manifest = _load_json(manifest_path)
            records = _validate_manifest(extracted, manifest, members)
            manifest_workflow = manifest.get("workflow") if isinstance(manifest, dict) else None
            if isinstance(manifest_workflow, dict):
                detailed = _validate_workflow(manifest_workflow)
                if detailed != workflow:
                    raise ArchiveError("workflow.json and archive_manifest.json disagree")
        return ValidatedArchive(extracted, workflow, records)
    except zipfile.BadZipFile as exc:
        shutil.rmtree(extracted, ignore_errors=True)
        raise ArchiveError("ZIP member failed CRC or structure validation") from exc
    except Exception:
        shutil.rmtree(extracted, ignore_errors=True)
        raise


def _record_rows(validated: ValidatedArchive, name: str) -> list[dict[str, Any]]:
    path = validated.records.get(name)
    if not path:
        return []
    value = _load_json(path)
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ArchiveError(f"Record file {name} must contain a JSON array of objects")
    expected = next((spec for spec in RECORD_SPECS if spec.name == name), None)
    del expected
    return value


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _json_value(value: Any, fallback: str) -> str:
    if isinstance(value, str):
        try:
            json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return fallback
        return value
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return fallback


def restore_records(validated: ValidatedArchive, workflow: dict[str, Any]) -> None:
    if not validated.records:
        return
    workflow_id = str(workflow["id"])
    run_map: dict[str, str] = {}
    step_run_map: dict[str, str] = {}
    session_map: dict[str, str] = {}
    turn_map: dict[str, str] = {}
    definition_map: dict[str, str] = {}
    subagent_run_map: dict[str, str] = {}
    checkpoint_map: dict[int, int] = {}
    revision_map: dict[str, str] = {}
    step_ids = {row["skill_name"]: row["id"] for row in workflow.get("steps", [])}

    workflow_runs = _record_rows(validated, "workflow_runs")
    step_runs = _record_rows(validated, "step_runs")
    sessions = _record_rows(validated, "agent_sessions")
    turns = _record_rows(validated, "agent_session_turns")
    definitions = _record_rows(validated, "subagent_definitions")
    subagent_runs = _record_rows(validated, "subagent_runs")
    checkpoints = _record_rows(validated, "checkpoints")
    revisions = _record_rows(validated, "step_revisions")

    for row in workflow_runs:
        run_map[str(row.get("id", ""))] = _new_id("wrun")
    for row in step_runs:
        step_run_map[str(row.get("id", ""))] = _new_id("srun")
    for row in sessions:
        session_map[str(row.get("id", ""))] = _new_id("session")
    for row in turns:
        turn_map[str(row.get("id", ""))] = _new_id("turn")
    for row in definitions:
        definition_map[str(row.get("id", ""))] = _new_id("subdef")
    for row in subagent_runs:
        subagent_run_map[str(row.get("id", ""))] = _new_id("subrun")
    for row in revisions:
        revision_map[str(row.get("id", ""))] = _new_id("revision")

    with db._write_lock, db.connect() as conn:  # One transaction; workflow deletion remains the outer rollback.
        for attempt, row in enumerate(workflow_runs, 1):
            old_id = str(row.get("id", ""))
            conn.execute(
                "INSERT INTO workflow_runs(id,workflow_id,attempt,trigger,status,input_hash,output_hash,resume_cursor,error_message,created_at,started_at,updated_at,completed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_map[old_id], workflow_id, attempt, str(row.get("trigger") or "import"),
                    "interrupted" if row.get("status") in {"queued", "running"} else str(row.get("status") or "imported"),
                    row.get("input_hash"), row.get("output_hash"), _json_value(row.get("resume_cursor"), "{}"),
                    row.get("error_message"), str(row.get("created_at") or now()), row.get("started_at"),
                    str(row.get("updated_at") or now()), row.get("completed_at"),
                ),
            )

        attempts: dict[tuple[str, str], int] = {}
        for row in step_runs:
            old_id = str(row.get("id", ""))
            run_id = run_map.get(str(row.get("workflow_run_id", "")))
            if not run_id:
                continue
            name = str(row.get("step_name") or "")
            key = (run_id, name)
            attempts[key] = attempts.get(key, 0) + 1
            conn.execute(
                "INSERT INTO step_runs(id,workflow_run_id,workflow_id,workflow_step_id,step_name,attempt,status,input_hash,output_hash,resume_cursor,overlay_dir,error_message,created_at,started_at,updated_at,completed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    step_run_map[old_id], run_id, workflow_id, step_ids.get(name), name, attempts[key],
                    "interrupted" if row.get("status") in {"queued", "running"} else str(row.get("status") or "imported"),
                    row.get("input_hash"), row.get("output_hash"), _json_value(row.get("resume_cursor"), "{}"),
                    None, row.get("error_message"), str(row.get("created_at") or now()), row.get("started_at"),
                    str(row.get("updated_at") or now()), row.get("completed_at"),
                ),
            )

            conn.execute(
                "UPDATE step_runs SET pause_pending=?,last_safe_event_id=?,pending_action=?,"
                "overlay_id=?,authoritative_receipt_id=?,last_productive_activity_at=?,"
                "stalled_reason=?,last_safe_point=?,resume_count=?,lease_generation=? WHERE id=?",
                (
                    int(bool(row.get("pause_pending"))), int(row.get("last_safe_event_id") or 0),
                    row.get("pending_action"), row.get("overlay_id"), row.get("authoritative_receipt_id"),
                    row.get("last_productive_activity_at"), row.get("stalled_reason"), row.get("last_safe_point"),
                    int(row.get("resume_count") or 0), int(row.get("lease_generation") or 0),
                    step_run_map[old_id],
                ),
            )

        for row in _record_rows(validated, "step_attempts"):
            step_run_id = step_run_map.get(str(row.get("step_run_id", "")))
            if not step_run_id:
                continue
            conn.execute(
                "INSERT INTO step_attempts(id,workflow_id,step_run_id,attempt_no,lease_generation,trigger,status,error_class,error_message,started_at,completed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _new_id("sattempt"), workflow_id, step_run_id, int(row.get("attempt_no") or 1),
                    int(row.get("lease_generation") or 0), str(row.get("trigger") or "import"),
                    "interrupted" if row.get("status") == "running" else str(row.get("status") or "interrupted"),
                    row.get("error_class"), row.get("error_message"), str(row.get("started_at") or now()),
                    row.get("completed_at"),
                ),
            )

        # Imported SDK sessions intentionally discard the provider-native resume ID.
        # Local turns and runtime events remain authoritative and allow deterministic
        # transcript reconstruction without trusting a remote session owned by another install.
        pending_sessions = list(sessions)
        inserted_sessions: set[str] = set()
        while pending_sessions:
            progressed = False
            for row in list(pending_sessions):
                parent = str(row.get("parent_session_id") or "")
                if parent and parent not in session_map:
                    pending_sessions.remove(row)
                    continue
                if parent and parent not in inserted_sessions:
                    continue
                parent_id = session_map.get(parent) if parent else None
                conn.execute(
                    "INSERT INTO agent_sessions(id,workflow_id,workflow_run_id,step_run_id,provider_group,runtime_type,runtime_version,sdk_session_id,role,is_root,parent_session_id,model_id,skill_name,skill_version,policy_hash,context_window,context_window_source,capability_snapshot,state,event_cursor,resume_count,created_at,updated_at,completed_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        session_map[str(row.get("id", ""))], workflow_id,
                        run_map.get(str(row.get("workflow_run_id", ""))),
                        step_run_map.get(str(row.get("step_run_id", ""))),
                        str(row.get("provider_group") or workflow.get("provider_group") or "openai"),
                        str(row.get("runtime_type") or workflow.get("agent_runtime") or "codex_sdk"),
                        str(row.get("runtime_version") or "imported"), None,
                        str(row.get("role") or "unknown"), int(bool(row.get("is_root"))), parent_id,
                        str(row.get("model_id") or "unknown"), str(row.get("skill_name") or "unknown"),
                        str(row.get("skill_version") or "imported"), str(row.get("policy_hash") or "imported"),
                        int(row.get("context_window") or 270000),
                        str(row.get("context_window_source") or "imported"),
                        _json_value(_sanitize(row.get("capability_snapshot")), "{}"),
                        "interrupted" if row.get("state") in {"created", "running", "active"} else str(row.get("state") or "interrupted"),
                        int(row.get("event_cursor") or 0), int(row.get("resume_count") or 0),
                        str(row.get("created_at") or now()), now(), row.get("completed_at"),
                    ),
                )
                pending_sessions.remove(row)
                inserted_sessions.add(str(row.get("id", "")))
                progressed = True
            if not progressed:
                raise ArchiveError("Agent session parent graph is invalid")

        for row in turns:
            session_id = session_map.get(str(row.get("session_id", "")))
            if not session_id:
                continue
            conn.execute(
                "INSERT INTO agent_session_turns(id,session_id,turn_no,status,input_hash,output_hash,usage,started_at,completed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    turn_map[str(row.get("id", ""))], session_id, int(row.get("turn_no") or 1),
                    "interrupted" if row.get("status") == "running" else str(row.get("status") or "interrupted"),
                    str(row.get("input_hash") or "imported"), row.get("output_hash"),
                    _json_value(_sanitize(row.get("usage")), "{}"), str(row.get("started_at") or now()),
                    row.get("completed_at"),
                ),
            )

        for row in definitions:
            conn.execute(
                "INSERT OR IGNORE INTO subagent_definitions(id,skill_name,skill_version,role,display_name,phase,required,read_only,allowed_tools,output_schema,definition_hash,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    definition_map[str(row.get("id", ""))], str(row.get("skill_name") or "unknown"),
                    str(row.get("skill_version") or "imported"), str(row.get("role") or "unknown"),
                    str(row.get("display_name") or row.get("role") or "unknown"), str(row.get("phase") or "post_candidate"),
                    int(bool(row.get("required", 1))), int(bool(row.get("read_only", 1))),
                    _json_value(row.get("allowed_tools"), "[]"), str(row.get("output_schema") or "mas_review_markdown_v1"),
                    str(row.get("definition_hash") or "imported"), str(row.get("created_at") or now()),
                ),
            )
            actual_definition = conn.execute(
                "SELECT id FROM subagent_definitions WHERE skill_name=? AND skill_version=? AND role=?",
                (
                    str(row.get("skill_name") or "unknown"),
                    str(row.get("skill_version") or "imported"),
                    str(row.get("role") or "unknown"),
                ),
            ).fetchone()
            if actual_definition:
                definition_map[str(row.get("id", ""))] = str(actual_definition["id"])

        for row in subagent_runs:
            definition_id = definition_map.get(str(row.get("definition_id", "")))
            if not definition_id:
                continue
            conn.execute(
                "INSERT INTO subagent_runs(id,workflow_id,step_run_id,root_session_id,session_id,definition_id,provider_group,runtime_kind,role,phase,status,input_hash,output_data,output_hash,issue_count,reused_from_run_id,created_at,started_at,completed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    subagent_run_map[str(row.get("id", ""))], workflow_id,
                    step_run_map.get(str(row.get("step_run_id", ""))),
                    session_map.get(str(row.get("root_session_id", ""))),
                    session_map.get(str(row.get("session_id", ""))), definition_id,
                    str(row.get("provider_group") or "openai"), str(row.get("runtime_kind") or "mas_runtime"),
                    str(row.get("role") or "unknown"), str(row.get("phase") or "post_candidate"),
                    "interrupted" if row.get("status") in {"queued", "running"} else str(row.get("status") or "interrupted"),
                    str(row.get("input_hash") or "imported"), row.get("output_data"), row.get("output_hash"),
                    int(row.get("issue_count") or 0), None,
                    str(row.get("created_at") or now()), row.get("started_at"), row.get("completed_at"),
                ),
            )

        for row in _record_rows(validated, "runtime_events"):
            conn.execute(
                "INSERT INTO runtime_events(workflow_id,session_id,turn_id,event_type,event_origin,payload,created_at,step_run_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    workflow_id, session_map.get(str(row.get("session_id", ""))),
                    turn_map.get(str(row.get("turn_id", ""))), str(row.get("event_type") or "imported_event"),
                    str(row.get("event_origin") or "mas_runtime"),
                    _json_value(_sanitize(row.get("payload")), "{}"), str(row.get("created_at") or now()),
                    step_run_map.get(str(row.get("step_run_id", ""))),
                ),
            )

        for row in _record_rows(validated, "gate_runs"):
            step_run_id = step_run_map.get(str(row.get("step_run_id", "")))
            conn.execute(
                "INSERT OR IGNORE INTO gate_runs(id,workflow_id,step_run_id,gate_name,registry_version,input_hash,status,severity,evidence,duration_ms,created_at,completed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _new_id("gate"), workflow_id, step_run_id, str(row.get("gate_name") or "imported"),
                    int(row.get("registry_version") or 1), str(row.get("input_hash") or "imported"),
                    str(row.get("status") or "imported"), str(row.get("severity") or "info"),
                    _json_value(_sanitize(row.get("evidence")), "{}"), float(row.get("duration_ms") or 0),
                    str(row.get("created_at") or now()), row.get("completed_at"),
                ),
            )

        for row in checkpoints:
            cursor = conn.execute(
                "INSERT INTO checkpoints(workflow_id,step_name,checkpoint_type,data,response,status,created_at,resolved_at,applied_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    workflow_id, str(row.get("step_name") or ""), str(row.get("checkpoint_type") or "imported"),
                    _json_value(row.get("data"), "{}"), row.get("response"),
                    "superseded" if row.get("status") == "pending" else str(row.get("status") or "superseded"),
                    str(row.get("created_at") or now()), row.get("resolved_at"), row.get("applied_at"),
                ),
            )
            try:
                checkpoint_map[int(row.get("id"))] = int(cursor.lastrowid)
            except (TypeError, ValueError):
                pass

        revision_counts: dict[str, int] = {}
        for row in revisions:
            old_id = str(row.get("id", ""))
            step_name = str(row.get("step_name") or "")
            revision_counts[step_name] = revision_counts.get(step_name, 0) + 1
            old_checkpoint = row.get("checkpoint_id")
            try:
                checkpoint_id = checkpoint_map.get(int(old_checkpoint)) if old_checkpoint is not None else None
            except (TypeError, ValueError):
                checkpoint_id = None
            conn.execute(
                "INSERT INTO step_revisions(id,workflow_id,step_name,checkpoint_id,revision_no,action,feedback,status,run_id,resolution,created_at,applied_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    revision_map[old_id], workflow_id, step_name, checkpoint_id, revision_counts[step_name],
                    str(row.get("action") or "revise"), str(row.get("feedback") or ""),
                    str(row.get("status") or "imported"), step_run_map.get(str(row.get("run_id", ""))),
                    _json_value(row.get("resolution"), "{}"),
                    str(row.get("created_at") or now()), row.get("applied_at"),
                ),
            )

        for row in _record_rows(validated, "checkpoint_feedback"):
            revision_id = revision_map.get(str(row.get("revision_id", "")))
            if not revision_id:
                continue
            conn.execute(
                "INSERT INTO checkpoint_feedback(id,revision_id,item_order,feedback_text,status,reason,evidence,created_at,resolved_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    _new_id("feedback"), revision_id, int(row.get("item_order") or 1), str(row.get("feedback_text") or ""),
                    str(row.get("status") or "pending"), row.get("reason"), _json_value(row.get("evidence"), "[]"),
                    str(row.get("created_at") or now()), row.get("resolved_at"),
                ),
            )

        for row in _record_rows(validated, "artifact_versions"):
            conn.execute(
                "INSERT INTO artifact_versions(id,workflow_id,workflow_run_id,step_run_id,file_path,version,content_hash,size_bytes,state,storage_path,metadata,created_at,committed_at,invalidated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _new_id("artifact"), workflow_id, run_map.get(str(row.get("workflow_run_id", ""))),
                    step_run_map.get(str(row.get("step_run_id", ""))), str(row.get("file_path") or ""),
                    int(row.get("version") or 1), str(row.get("content_hash") or ""), int(row.get("size_bytes") or 0),
                    str(row.get("state") or "imported"), None, _json_value(row.get("metadata"), "{}"),
                    str(row.get("created_at") or now()), row.get("committed_at"), row.get("invalidated_at"),
                ),
            )

        for row in _record_rows(validated, "quality_issues"):
            conn.execute(
                "INSERT INTO quality_issues(id,workflow_id,round,category,severity,status,file_path,line_number,evidence,suggestion,created_at,resolved_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _new_id("quality"), workflow_id, int(row.get("round") or 0), str(row.get("category") or "imported"),
                    str(row.get("severity") or "P2"), str(row.get("status") or "open"), row.get("file_path"),
                    row.get("line_number"), str(row.get("evidence") or ""), row.get("suggestion"),
                    str(row.get("created_at") or now()), row.get("resolved_at"),
                ),
            )

        for row in _record_rows(validated, "citation_records"):
            conn.execute(
                "INSERT INTO citation_records(id,workflow_id,citation_key,title,authors,year,doi,status,sources,evidence,user_confirmed,checked_at,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _new_id("citation"), workflow_id, str(row.get("citation_key") or _new_id("key")), row.get("title"),
                    _json_value(row.get("authors"), "[]"), row.get("year"), row.get("doi"), str(row.get("status") or "pending"),
                    _json_value(row.get("sources"), "[]"), _json_value(row.get("evidence"), "{}"),
                    int(bool(row.get("user_confirmed"))), row.get("checked_at"), str(row.get("created_at") or now()),
                ),
            )

        for row in _record_rows(validated, "editor_messages"):
            conn.execute(
                "INSERT INTO editor_messages(workflow_id,role,message_type,content,metadata,created_at) VALUES(?,?,?,?,?,?)",
                (
                    workflow_id, "editor",
                    str(row.get("message_type") or "message"), _redact_text(str(row.get("content") or "")),
                    _json_value(_sanitize(row.get("metadata")), "{}"), str(row.get("created_at") or now()),
                ),
            )

        for row in _record_rows(validated, "memory_snapshots"):
            conn.execute(
                "INSERT INTO memory_snapshots(id,workflow_id,scope,summary,source_refs,facts,token_estimate,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    _new_id("memory"), workflow_id, str(row.get("scope") or "imported"), _redact_text(str(row.get("summary") or "")),
                    _json_value(row.get("source_refs"), "[]"), _json_value(row.get("facts"), "[]"),
                    int(row.get("token_estimate") or 0), str(row.get("created_at") or now()),
                ),
            )

        for row in _record_rows(validated, "file_versions"):
            content = _redact_text(str(row.get("content") or ""))
            conn.execute(
                "INSERT INTO file_versions(id,workflow_id,file_path,content,content_hash,reason,created_at) VALUES(?,?,?,?,?,?,?)",
                (
                    _new_id("file"), workflow_id, str(row.get("file_path") or ""), content,
                    hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    str(row.get("reason") or "import"), str(row.get("created_at") or now()),
                ),
            )

        for row in _record_rows(validated, "workflow_logs"):
            conn.execute(
                "INSERT INTO workflow_logs(workflow_id,step_name,level,message,created_at) VALUES(?,?,?,?,?)",
                (
                    workflow_id, row.get("step_name"), str(row.get("level") or "info"),
                    _redact_text(str(row.get("message") or "")), str(row.get("created_at") or now()),
                ),
            )

        # Proposals, tool calls and event records are audit data. They are exported
        # in full, but deliberately not made live again after import: stale patches,
        # idempotency keys and run cursors must never become executable state.


def _copy_tree_contents(source: Path, destination: Path) -> None:
    if not source.exists():
        return
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        target = destination / relative
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


def create_imported_workflow(validated: ValidatedArchive) -> dict[str, Any]:
    workflow: dict[str, Any] | None = None
    final_root: Path | None = None
    stage_root: Path | None = None
    rollback_root: Path | None = None
    try:
        workflow = engine.create(
            WorkflowCreate.model_validate(
                validated.workflow, context={"preserve_document_contract": True}
            )
        )
        final_root = Path(workflow["workspace_dir"])
        stage_root = final_root.parent / f".{final_root.name}.import-{uuid.uuid4().hex}"
        rollback_root = final_root.parent / f".{final_root.name}.rollback-{uuid.uuid4().hex}"
        stage_root.mkdir(parents=True, exist_ok=False)
        _copy_tree_contents(final_root, stage_root)
        _copy_tree_contents(validated.workspace, stage_root)

        os.replace(final_root, rollback_root)
        try:
            os.replace(stage_root, final_root)
        except Exception:
            os.replace(rollback_root, final_root)
            raise
        shutil.rmtree(rollback_root, ignore_errors=True)
        rollback_root = None

        restore_records(validated, workflow)
        db.add_log(str(workflow["id"]), None, "info", "Imported project archive after path, size and hash validation")
        return db.workflow(str(workflow["id"])) or workflow
    except Exception:
        if workflow:
            db.execute("DELETE FROM workflows WHERE id=?", (workflow["id"],))
        for path in (stage_root, final_root, rollback_root):
            if path and path.exists():
                shutil.rmtree(path, ignore_errors=True)
        raise


async def import_project(upload: UploadFile) -> dict[str, Any]:
    upload_path: Path | None = None
    validated: ValidatedArchive | None = None
    try:
        upload_path = await save_upload(upload)
        validated = await asyncio.to_thread(validate_and_extract, upload_path)
        return await asyncio.to_thread(create_imported_workflow, validated)
    finally:
        if validated:
            shutil.rmtree(validated.root, ignore_errors=True)
        if upload_path:
            remove_temp_file(upload_path)
            try:
                upload_path.parent.rmdir()
            except OSError:
                # Another import may still be using the shared staging parent.
                pass
