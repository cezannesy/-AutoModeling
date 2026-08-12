from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, NoReturn


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONTRACT = ROOT / "tests" / "golden" / "golden-case.json"
DEFAULT_INPUT = ROOT / "build-cache" / "golden" / "2024-c" / "input"
DEFAULT_ARCHIVE = ROOT / "build-cache" / "golden" / "2024-c" / "CUMCM2024Problems.zip"
MAX_ARCHIVE_BYTES = 200_000_000
MAX_ARCHIVE_ENTRIES = 1_000
MAX_EXPANDED_BYTES = 1_000_000_000
MAX_MEMBER_BYTES = 600_000_000
PREREQUISITE_EXIT = 2


class GoldenError(RuntimeError):
    """A real golden run failed a contract or execution gate."""


class PrerequisiteError(GoldenError):
    """The environment cannot start a real golden run yet."""


class CitationCheckpointError(GoldenError):
    """A citation checkpoint needs an explicit human decision."""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def load_contract(path: Path = DEFAULT_CONTRACT) -> dict[str, Any]:
    try:
        contract = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GoldenError(f"Cannot load golden contract {path}: {exc}") from exc
    if not isinstance(contract, dict):
        raise GoldenError("Golden contract root must be an object")
    required = {
        "schema_version",
        "case_id",
        "template",
        "title",
        "source",
        "params",
        "expected_steps",
        "required_outputs",
        "minimum_output_bytes",
    }
    missing = sorted(required - contract.keys())
    if missing:
        raise GoldenError("Golden contract misses fields: " + ", ".join(missing))
    params = contract.get("params") or {}
    if contract.get("template") != "comp_cumcm" or params.get("problem_id") != "C":
        raise GoldenError("Golden contract must target the 2024 CUMCM C problem")
    if params.get("validation_mode") != "strict":
        raise GoldenError("Golden contract must use validation_mode=strict")
    if params.get("skip_improvement_loop") is not False:
        raise GoldenError("Golden contract must enable the paper improvement loop")
    rounds = params.get("improvement_rounds")
    if not isinstance(rounds, int) or not 1 <= rounds <= 2:
        raise GoldenError("Golden contract improvement_rounds must be 1 or 2")
    if params.get("checkpoint_timeout_seconds") != 600:
        raise GoldenError("Golden contract ordinary checkpoint timeout must remain 600 seconds")
    expected_steps = contract.get("expected_steps")
    if not isinstance(expected_steps, list) or expected_steps[-1:] != [
        "auto-paper-improvement-loop"
    ]:
        raise GoldenError("Golden contract must end with auto-paper-improvement-loop")
    source = contract.get("source") or {}
    for key in (
        "landing_page",
        "archive_url",
        "archive_sha256",
        "archive_prefix",
        "required_members",
    ):
        if not source.get(key):
            raise GoldenError(f"Golden source misses {key}")
    digest = str(source["archive_sha256"]).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise GoldenError("Golden archive SHA-256 is invalid")
    output_names = contract.get("required_outputs") or []
    if len(output_names) != len(set(output_names)):
        raise GoldenError("Golden required_outputs contains duplicates")
    minimums = contract.get("minimum_output_bytes") or {}
    if set(output_names) != set(minimums):
        raise GoldenError("Every required output must have exactly one minimum byte threshold")
    return contract


def _safe_member_name(raw_name: str) -> str:
    normalized = raw_name.replace("\\", "/")
    path = PurePosixPath(normalized)
    if (
        not normalized
        or normalized.startswith("/")
        or path.is_absolute()
        or ".." in path.parts
        or (path.parts and ":" in path.parts[0])
    ):
        raise GoldenError(f"Unsafe ZIP member path: {raw_name!r}")
    return path.as_posix()


def _remove_generated_tree(path: Path, parent: Path) -> None:
    resolved_path = path.resolve()
    resolved_parent = parent.resolve()
    try:
        relative = resolved_path.relative_to(resolved_parent)
    except ValueError as exc:
        raise GoldenError(f"Refusing to remove path outside {resolved_parent}: {resolved_path}") from exc
    if not relative.parts:
        raise GoldenError(f"Refusing to remove the generated parent directory: {resolved_path}")
    if resolved_path.is_dir():
        shutil.rmtree(resolved_path)
    elif resolved_path.exists():
        resolved_path.unlink()


def _input_manifest_valid(
    contract: dict[str, Any], destination: Path
) -> tuple[bool, str]:
    manifest_path = destination / "SOURCE.json"
    if not manifest_path.is_file():
        return False, "SOURCE.json is missing"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"SOURCE.json cannot be read: {exc}"
    source = contract["source"]
    if manifest.get("archive_sha256") != str(source["archive_sha256"]).lower():
        return False, "official archive hash differs"
    if manifest.get("archive_url") != source["archive_url"]:
        return False, "official archive URL differs"
    files = manifest.get("files")
    if not isinstance(files, list):
        return False, "file manifest is absent"
    indexed = {item.get("path"): item for item in files if isinstance(item, dict)}
    for relative in source["required_members"]:
        item = indexed.get(relative)
        target = destination.joinpath(*PurePosixPath(relative).parts)
        if not item or not target.is_file():
            return False, f"required input is missing: {relative}"
        if target.stat().st_size != item.get("size"):
            return False, f"input size differs: {relative}"
        if _sha256_file(target) != item.get("sha256"):
            return False, f"input hash differs: {relative}"
    return True, "verified"


def _download_archive(url: str, archive: Path) -> None:
    archive.parent.mkdir(parents=True, exist_ok=True)
    temporary = archive.with_name(f".{archive.name}.{uuid.uuid4().hex}.part")
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "AModeling-Golden-Harness/1.0",
            "Accept": "application/zip,application/octet-stream;q=0.9,*/*;q=0.1",
        },
    )
    total = 0
    try:
        with urllib.request.urlopen(request, timeout=120) as response, temporary.open("wb") as output:
            declared = response.headers.get("Content-Length")
            if declared and int(declared) > MAX_ARCHIVE_BYTES:
                raise GoldenError(
                    f"Official archive exceeds the {MAX_ARCHIVE_BYTES} byte download limit"
                )
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_ARCHIVE_BYTES:
                    raise GoldenError(
                        f"Official archive exceeds the {MAX_ARCHIVE_BYTES} byte download limit"
                    )
                output.write(chunk)
        temporary.replace(archive)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def prepare_official_input(
    contract: dict[str, Any],
    destination: Path,
    archive: Path,
    *,
    force: bool = False,
) -> dict[str, Any]:
    valid, reason = _input_manifest_valid(contract, destination)
    if valid and not force:
        return json.loads((destination / "SOURCE.json").read_text(encoding="utf-8"))

    source = contract["source"]
    expected_digest = str(source["archive_sha256"]).lower()
    if archive.exists() and _sha256_file(archive) != expected_digest:
        if not force:
            raise GoldenError(
                f"Cached official archive hash mismatch: {archive}. Rerun fetch with -Force."
            )
        archive.unlink()
    if not archive.exists():
        print(f"Downloading official CUMCM archive to {archive}", flush=True)
        _download_archive(str(source["archive_url"]), archive)
    actual_digest = _sha256_file(archive)
    if actual_digest != expected_digest:
        raise GoldenError(
            "Official archive SHA-256 mismatch. The publisher may have replaced the file; "
            "review the official landing page before updating the frozen contract."
        )

    prefix = str(source["archive_prefix"])
    required_members = list(source["required_members"])
    selected: dict[str, zipfile.ZipInfo] = {}
    expanded = 0
    with zipfile.ZipFile(archive) as bundle:
        entries = bundle.infolist()
        if len(entries) > MAX_ARCHIVE_ENTRIES:
            raise GoldenError("Official ZIP contains too many entries")
        for entry in entries:
            normalized = _safe_member_name(entry.filename)
            mode = (entry.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise GoldenError(f"Official ZIP contains a symbolic link: {normalized}")
            if entry.file_size > MAX_MEMBER_BYTES:
                raise GoldenError(f"Official ZIP member is too large: {normalized}")
            expanded += entry.file_size
            if expanded > MAX_EXPANDED_BYTES:
                raise GoldenError("Official ZIP expanded size exceeds the safety limit")
            if normalized.startswith(prefix) and not entry.is_dir():
                relative = normalized[len(prefix) :]
                if relative in required_members:
                    selected[relative] = entry
        missing = [name for name in required_members if name not in selected]
        if missing:
            raise GoldenError("Official ZIP misses C-problem inputs: " + ", ".join(missing))

        destination = destination.resolve()
        parent = destination.parent
        parent.mkdir(parents=True, exist_ok=True)
        staging = parent / f".{destination.name}.staging-{uuid.uuid4().hex}"
        backup = parent / f".{destination.name}.backup-{uuid.uuid4().hex}"
        staging.mkdir()
        try:
            records: list[dict[str, Any]] = []
            for relative in required_members:
                target = staging.joinpath(*PurePosixPath(relative).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(selected[relative]) as source_file, target.open("wb") as output:
                    shutil.copyfileobj(source_file, output, length=1024 * 1024)
                records.append(
                    {
                        "path": relative,
                        "size": target.stat().st_size,
                        "sha256": _sha256_file(target),
                    }
                )
            manifest = {
                "schema_version": 1,
                "case_id": contract["case_id"],
                "landing_page": source["landing_page"],
                "archive_url": source["archive_url"],
                "archive_sha256": actual_digest,
                "archive_bytes": archive.stat().st_size,
                "fetched_at": _utc_now(),
                "files": records,
            }
            _write_json(staging / "SOURCE.json", manifest)
            if destination.exists():
                destination.replace(backup)
            staging.replace(destination)
            if backup.exists():
                _remove_generated_tree(backup, parent)
        except Exception:
            if staging.exists():
                _remove_generated_tree(staging, parent)
            if backup.exists() and not destination.exists():
                backup.replace(destination)
            raise

    valid, reason = _input_manifest_valid(contract, destination)
    if not valid:
        raise GoldenError(f"Prepared official input failed verification: {reason}")
    return json.loads((destination / "SOURCE.json").read_text(encoding="utf-8"))


def require_prepared_input(contract: dict[str, Any], destination: Path) -> dict[str, Any]:
    valid, reason = _input_manifest_valid(contract, destination)
    if not valid:
        raise PrerequisiteError(
            f"Official golden input is not prepared at {destination}: {reason}. "
            "Run scripts/fetch-golden-input.ps1 first."
        )
    return json.loads((destination / "SOURCE.json").read_text(encoding="utf-8"))


def _redact(text: str, secrets: list[str]) -> str:
    result = text
    for secret in secrets:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    result = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;]+", r"\1[REDACTED]", result)
    result = re.sub(r"(?i)(api[_-]?key\s*[:=]\s*)[^\s,;]+", r"\1[REDACTED]", result)
    return result


class ApiClient:
    def __init__(self, base_url: str, *, secrets: list[str] | None = None) -> None:
        parsed = urllib.parse.urlparse(base_url.rstrip("/"))
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise PrerequisiteError("MAS_GOLDEN_APP_URL must be an HTTP(S) URL")
        self.base_url = base_url.rstrip("/")
        self.secrets = secrets or []

    def _url(self, path: str) -> str:
        return self.base_url + (path if path.startswith("/") else "/" + path)

    def request_bytes(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 360,
    ) -> bytes:
        request = urllib.request.Request(
            self._url(path), data=body, headers=headers or {}, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            response_body = exc.read(16_384).decode("utf-8", errors="replace")
            raise GoldenError(
                _redact(
                    f"AModeling API {method} {path} returned HTTP {exc.code}: {response_body}",
                    self.secrets,
                )
            ) from exc
        except urllib.error.URLError as exc:
            raise GoldenError(f"Cannot reach AModeling API at {self.base_url}: {exc.reason}") from exc

    def request_json(
        self,
        method: str,
        path: str,
        payload: Any | None = None,
        *,
        timeout: int = 360,
    ) -> dict[str, Any]:
        body = None
        headers: dict[str, str] = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        raw = self.request_bytes(method, path, body=body, headers=headers, timeout=timeout)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GoldenError(f"AModeling API {path} returned invalid JSON") from exc
        if not isinstance(value, dict):
            raise GoldenError(f"AModeling API {path} returned a non-object response")
        return value

    def upload_files(self, workflow_id: str, paths: list[Path]) -> dict[str, Any]:
        boundary = f"----AModelingGolden{uuid.uuid4().hex}"
        chunks: list[bytes] = []
        for path in paths:
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            escaped_name = path.name.replace('"', "_").replace("\r", "_").replace("\n", "_")
            chunks.extend(
                [
                    f"--{boundary}\r\n".encode("ascii"),
                    (
                        'Content-Disposition: form-data; name="files"; '
                        f'filename="{escaped_name}"\r\n'
                    ).encode("utf-8"),
                    f"Content-Type: {content_type}\r\n\r\n".encode("ascii"),
                    path.read_bytes(),
                    b"\r\n",
                ]
            )
        chunks.extend(
            [
                f"--{boundary}\r\n".encode("ascii"),
                b'Content-Disposition: form-data; name="target_dir"\r\n\r\n',
                b"user_data\r\n",
                f"--{boundary}--\r\n".encode("ascii"),
            ]
        )
        raw = self.request_bytes(
            "POST",
            f"/api/workflows/{workflow_id}/artifacts/upload",
            body=b"".join(chunks),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            timeout=600,
        )
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise GoldenError("Artifact upload returned an invalid response")
        return value

    def artifact_bytes(self, workflow_id: str, path: str) -> bytes:
        quoted = "/".join(urllib.parse.quote(part, safe="") for part in PurePosixPath(path).parts)
        return self.request_bytes("GET", f"/api/workflows/{workflow_id}/artifacts/{quoted}")


@dataclass
class BackendProcess:
    process: subprocess.Popen[bytes]
    url: str
    log_handle: Any
    log_path: Path

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        self.log_handle.close()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _wait_for_health(client: ApiClient, process: subprocess.Popen[bytes] | None = None) -> None:
    deadline = time.monotonic() + 60
    last_error = ""
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise PrerequisiteError(
                f"Isolated AModeling backend exited before health check (code {process.returncode})"
            )
        try:
            result = client.request_json("GET", "/api/health", timeout=3)
            if result.get("ok"):
                return
        except GoldenError as exc:
            last_error = str(exc)
        time.sleep(0.5)
    raise PrerequisiteError(f"AModeling backend health check timed out: {last_error}")


@contextlib.contextmanager
def isolated_backend(
    run_dir: Path, *, secrets: list[str] | None = None
) -> Iterator[BackendProcess]:
    templates = ROOT / "resources" / "templates"
    api_dir = ROOT / "apps" / "api"
    if not templates.is_dir():
        raise PrerequisiteError("The competition template directory is missing")
    port = _free_port()
    log_path = run_dir / "backend.log"
    log_handle = log_path.open("wb")
    environment = os.environ.copy()
    for name in (
        "MAS_GOLDEN_API_KEY",
        "MAS_GOLDEN_BASE_URL",
        "MAS_GOLDEN_MODEL",
        "MAS_GOLDEN_CUSTOM_HEADERS",
        "MAS_GOLDEN_APP_URL",
        "MAS_GOLDEN_CONNECTION_ID",
    ):
        environment.pop(name, None)
    environment.update(
        {
            "MAS_DATA_DIR": str(run_dir / "data"),
            "MAS_TEMPLATE_DIR": str(templates),
            "MAS_PYTHON": sys.executable,
            "PYTHONPATH": str(api_dir),
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "amodeling.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--app-dir",
            str(api_dir),
            "--log-level",
            "warning",
        ],
        cwd=ROOT,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        creationflags=creation_flags,
    )
    backend = BackendProcess(process, f"http://127.0.0.1:{port}", log_handle, log_path)
    try:
        _wait_for_health(ApiClient(backend.url, secrets=secrets or []), process)
        yield backend
    finally:
        backend.stop()


def _readonly_database(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def _initialize_isolated_database(path: Path) -> None:
    api_dir = ROOT / "apps" / "api"
    inserted = False
    if str(api_dir) not in sys.path:
        sys.path.insert(0, str(api_dir))
        inserted = True
    try:
        from amodeling.database import Database

        Database(path).initialize()
    finally:
        if inserted:
            sys.path.remove(str(api_dir))


def _capability_key(connection: dict[str, Any]) -> str:
    api_dir = ROOT / "apps" / "api"
    inserted = False
    if str(api_dir) not in sys.path:
        sys.path.insert(0, str(api_dir))
        inserted = True
    try:
        from amodeling.services.llm import normalize_api_url
        from amodeling.services.llm_protocol import capability_storage_key

        protocol = str(connection.get("protocol_mode") or "auto")
        endpoint = normalize_api_url(str(connection["base_url"]), protocol)
        return capability_storage_key(
            str(connection["id"]), str(connection["default_model"]), endpoint
        )
    finally:
        if inserted:
            sys.path.remove(str(api_dir))


def stage_saved_connection(
    source_data_dir: Path,
    target_data_dir: Path,
    *,
    connection_id: str = "",
) -> dict[str, Any]:
    """Copy one AModeling profile as opaque DPAPI ciphertext into a clean DB."""

    if os.name != "nt":
        raise PrerequisiteError("Saved DPAPI connections can only be reused on Windows")
    source_data_dir = source_data_dir.expanduser().resolve()
    target_data_dir = target_data_dir.expanduser().resolve()
    if target_data_dir == source_data_dir or target_data_dir.is_relative_to(source_data_dir):
        raise PrerequisiteError(
            "The isolated golden data directory must be outside the saved application data directory"
        )
    source_db = source_data_dir / "db" / "studio.db"
    target_db = target_data_dir / "db" / "studio.db"
    if not source_db.is_file():
        raise PrerequisiteError(
            "The selected AModeling data directory does not contain db/studio.db"
        )
    if target_db.exists():
        raise PrerequisiteError("The isolated golden database already exists")

    try:
        with contextlib.closing(_readonly_database(source_db)) as source:
            table = source.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='connection_profiles'"
            ).fetchone()
            if not table:
                raise PrerequisiteError(
                    "The selected database is not an AModeling connection database"
                )
            if connection_id:
                rows = source.execute(
                    "SELECT * FROM connection_profiles WHERE id=?", (connection_id,)
                ).fetchall()
            else:
                rows = source.execute(
                    "SELECT * FROM connection_profiles ORDER BY created_at,id"
                ).fetchall()
            if not rows:
                raise PrerequisiteError("No matching saved AModeling connection was found")
            if not connection_id and len(rows) != 1:
                raise PrerequisiteError(
                    "Multiple saved connections exist; specify the intended connection ID explicitly"
                )
            selected = dict(rows[0])
            encrypted_key = str(selected.get("api_key_encrypted") or "")
            if not encrypted_key.startswith("dpapi:"):
                raise PrerequisiteError(
                    "The saved connection is not protected by Windows DPAPI and cannot be cloned"
                )
            try:
                custom_headers = json.loads(selected.get("custom_headers") or "{}")
            except (TypeError, json.JSONDecodeError) as exc:
                raise PrerequisiteError("The saved connection headers are malformed") from exc
            if not isinstance(custom_headers, dict) or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in custom_headers.items()
            ):
                raise PrerequisiteError("The saved connection headers are malformed")
            capability_key = _capability_key(selected)
            capability = source.execute(
                "SELECT key,value,updated_at FROM settings WHERE key=?", (capability_key,)
            ).fetchone()

        _initialize_isolated_database(target_db)
        with contextlib.closing(sqlite3.connect(target_db, timeout=30)) as target:
            source_columns = set(selected)
            target_columns = [
                str(row[1]) for row in target.execute("PRAGMA table_info(connection_profiles)")
            ]
            columns = [
                name
                for name in target_columns
                if name in source_columns
            ]
            required = {
                "id",
                "name",
                "base_url",
                "api_key_encrypted",
                "default_model",
                "custom_headers",
                "created_at",
                "updated_at",
            }
            if not required.issubset(columns):
                raise PrerequisiteError("The saved connection schema is incompatible")
            placeholders = ",".join("?" for _ in columns)
            target.execute(
                f"INSERT INTO connection_profiles({','.join(columns)}) VALUES({placeholders})",
                tuple(selected[name] for name in columns),
            )
            if capability:
                target.execute(
                    "INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                    tuple(capability),
                )
            target.commit()

        return {
            "id": str(selected["id"]),
            "model": str(selected["default_model"]),
            "capability_cache_copied": bool(capability),
        }
    except PrerequisiteError:
        raise
    except sqlite3.DatabaseError as exc:
        raise PrerequisiteError("The saved AModeling database could not be read safely") from exc


def scrub_staged_connection(target_data_dir: Path) -> None:
    """Remove copied credentials after a probe-only run, including stale WAL pages."""

    target_db = target_data_dir.resolve() / "db" / "studio.db"
    if not target_db.is_file():
        return
    with contextlib.closing(sqlite3.connect(target_db, timeout=30)) as connection:
        connection.execute("PRAGMA secure_delete=ON")
        connection.execute(
            "UPDATE connection_profiles SET api_key_encrypted='',custom_headers='{}'"
        )
        connection.execute("DELETE FROM settings WHERE key LIKE 'llm_capability:%'")
        connection.commit()
        connection.execute("VACUUM")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        connection.execute("PRAGMA journal_mode=DELETE").fetchone()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(target_db) + suffix)
        for attempt in range(10):
            try:
                sidecar.unlink(missing_ok=True)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05)


def staged_connection_is_scrubbed(target_data_dir: Path) -> bool:
    target_db = target_data_dir.resolve() / "db" / "studio.db"
    if not target_db.is_file():
        return True
    with contextlib.closing(sqlite3.connect(target_db, timeout=30)) as connection:
        secret_rows = int(
            connection.execute(
                "SELECT COUNT(1) FROM connection_profiles "
                "WHERE length(api_key_encrypted) != 0 OR custom_headers != '{}'"
            ).fetchone()[0]
        )
        capability_rows = int(
            connection.execute(
                "SELECT COUNT(1) FROM settings WHERE key LIKE 'llm_capability:%'"
            ).fetchone()[0]
        )
    return secret_rows == 0 and capability_rows == 0 and b"dpapi:" not in target_db.read_bytes()


def _parse_custom_headers() -> dict[str, str]:
    raw = os.environ.get("MAS_GOLDEN_CUSTOM_HEADERS", "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PrerequisiteError("MAS_GOLDEN_CUSTOM_HEADERS must be a JSON object") from exc
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    ):
        raise PrerequisiteError("MAS_GOLDEN_CUSTOM_HEADERS must map strings to strings")
    return value


def _configure_isolated_connection(client: ApiClient) -> dict[str, Any]:
    base_url = os.environ.get("MAS_GOLDEN_BASE_URL", "").strip()
    api_key = os.environ.get("MAS_GOLDEN_API_KEY", "")
    model = os.environ.get("MAS_GOLDEN_MODEL", "").strip()
    provided = [bool(base_url), bool(api_key), bool(model)]
    if not all(provided):
        raise PrerequisiteError(
            "Set MAS_GOLDEN_BASE_URL, MAS_GOLDEN_API_KEY and MAS_GOLDEN_MODEL together "
            "for an isolated real run, or set MAS_GOLDEN_APP_URL to a running AModeling API."
        )
    protocol = os.environ.get("MAS_GOLDEN_PROTOCOL_MODE", "auto").strip() or "auto"
    created = client.request_json(
        "POST",
        "/api/connections",
        {
            "name": "Strict Golden Sample",
            "base_url": base_url,
            "api_key": api_key,
            "default_model": model,
            "custom_headers": _parse_custom_headers(),
            "timeout": int(os.environ.get("MAS_GOLDEN_REQUEST_TIMEOUT", "300")),
            "context_window": int(os.environ.get("MAS_GOLDEN_CONTEXT_WINDOW", "65536")),
            "max_concurrency": int(os.environ.get("MAS_GOLDEN_MAX_CONCURRENCY", "4")),
            "protocol_mode": protocol,
        },
    )
    result = client.request_json(
        "POST",
        f"/api/connections/{created['id']}/test",
        {"model_id": model},
        timeout=900,
    )
    if not result.get("ok"):
        raise PrerequisiteError(
            "The configured model did not pass the mandatory tool-call roundtrip: "
            + str(result.get("message") or "unknown error")
        )
    return {"id": created["id"], "model": model, "protocol": result.get("protocol")}


def _select_external_connection(
    client: ApiClient,
    expected_steps: list[str],
    *,
    connection_id: str = "",
) -> dict[str, Any]:
    rows = client.request_json("GET", "/api/connections").get("connections") or []
    if not rows:
        raise PrerequisiteError("The running AModeling instance has no connection profile")
    requested = connection_id or os.environ.get("MAS_GOLDEN_CONNECTION_ID", "").strip()
    selected = next((row for row in rows if row.get("id") == requested), None) if requested else rows[0]
    if not selected:
        raise PrerequisiteError("MAS_GOLDEN_CONNECTION_ID does not exist in AModeling")
    selected_id = str(selected["id"])
    step_bindings = client.request_json("GET", "/api/connections/bindings/all").get(
        "bindings"
    ) or []
    role_bindings = client.request_json(
        "GET", "/api/connections/role-bindings/all"
    ).get("bindings") or []
    fallback_id = str(rows[0]["id"])
    for skill in expected_steps:
        skill_steps = [row for row in step_bindings if row.get("skill_name") == skill]
        skill_roles = [row for row in role_bindings if row.get("skill_name") == skill]
        conflicts = [
            row
            for row in [*skill_steps, *skill_roles]
            if str(row.get("connection_id")) != selected_id
        ]
        if conflicts:
            raise PrerequisiteError(
                f"Golden step {skill} is bound to another connection. Use an isolated run or "
                "align the step/role bindings before testing."
            )
        has_selected_default = any(
            str(row.get("connection_id")) == selected_id for row in skill_steps
        ) or any(
            str(row.get("connection_id")) == selected_id and row.get("role") == "default"
            for row in skill_roles
        )
        if not has_selected_default and fallback_id != selected_id:
            raise PrerequisiteError(
                f"Golden step {skill} would fall back to a different first connection. "
                "Use the first profile or an isolated run."
            )
    result = client.request_json(
        "POST",
        f"/api/connections/{selected_id}/test",
        {"model_id": selected.get("default_model")},
        timeout=900,
    )
    if not result.get("ok"):
        raise PrerequisiteError(
            "The selected AModeling connection failed the mandatory tool-call roundtrip: "
            + str(result.get("message") or "unknown error")
        )
    return {
        "id": selected_id,
        "model": selected.get("default_model"),
        "protocol": result.get("protocol"),
    }


def checkpoint_action(checkpoint: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    checkpoint_type = str(checkpoint.get("checkpoint_type") or "")
    if checkpoint_type == "citation_verification":
        raise CitationCheckpointError(
            "Citation verification requires explicit human review; the golden harness did not "
            "confirm, delete, retry, approve, or skip any citation."
        )
    return (
        "approve",
        {
            "comment": "Strict golden harness automatic approval of an ordinary checkpoint",
            "automated_by": "scripts/golden_runner.py",
            "checkpoint_id": checkpoint.get("id"),
        },
    )


def _poll_workflow(
    client: ApiClient,
    workflow_id: str,
    timeout_seconds: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    deadline = time.monotonic() + timeout_seconds
    approvals: list[dict[str, Any]] = []
    seen: set[int] = set()
    while time.monotonic() < deadline:
        workflow = client.request_json("GET", f"/api/workflows/{workflow_id}")
        status = str(workflow.get("status") or "")
        checkpoint = client.request_json(
            "GET", f"/api/workflows/{workflow_id}/checkpoints/current"
        ).get("checkpoint")
        if checkpoint and int(checkpoint["id"]) not in seen:
            if checkpoint.get("checkpoint_type") == "citation_verification":
                citations = client.request_json(
                    "GET", f"/api/workflows/{workflow_id}/citations"
                ).get("citations") or []
                unresolved = [
                    str(row.get("citation_key") or "unknown")
                    for row in citations
                    if row.get("status") != "verified"
                ]
                raise CitationCheckpointError(
                    "Citation verification checkpoint requires a human decision. Unresolved keys: "
                    + (", ".join(unresolved) if unresolved else "see the citation panel")
                )
            action, data = checkpoint_action(checkpoint)
            client.request_json(
                "POST",
                f"/api/workflows/{workflow_id}/checkpoints/resolve",
                {"action": action, "data": data},
            )
            seen.add(int(checkpoint["id"]))
            approvals.append(
                {
                    "id": int(checkpoint["id"]),
                    "step": checkpoint.get("step_name"),
                    "type": checkpoint.get("checkpoint_type"),
                    "action": action,
                }
            )
        if status == "completed":
            return workflow, approvals
        if status == "failed":
            failed = [
                f"{step.get('skill_name')}: {step.get('error_message') or 'failed'}"
                for step in workflow.get("steps") or []
                if step.get("status") == "failed"
            ]
            raise GoldenError("Golden workflow failed: " + "; ".join(failed or ["unknown error"]))
        time.sleep(2)
    raise GoldenError(f"Golden workflow exceeded its {timeout_seconds} second runtime limit")


def _json_without_nonfinite(raw: bytes, path: str) -> Any:
    def reject(value: str) -> NoReturn:
        raise ValueError(f"non-finite JSON number {value}")

    try:
        return json.loads(raw.decode("utf-8"), parse_constant=reject)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise GoldenError(f"{path} is not strict JSON: {exc}") from exc


def _assert_finite_tree(value: Any, path: str = "$") -> None:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise GoldenError(f"all_results.json contains a non-finite value at {path}")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _assert_finite_tree(item, f"{path}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_finite_tree(item, f"{path}.{key}")
        return
    raise GoldenError(f"all_results.json contains an unsupported value at {path}")


def validate_completed_run(
    client: ApiClient,
    workflow: dict[str, Any],
    contract: dict[str, Any],
    approvals: list[dict[str, Any]],
) -> dict[str, Any]:
    failures: list[str] = []
    if workflow.get("status") != "completed":
        failures.append(f"workflow status is {workflow.get('status')!r}, not completed")
    steps = workflow.get("steps") or []
    actual_steps = [row.get("skill_name") for row in steps]
    if actual_steps != contract["expected_steps"]:
        failures.append(f"step sequence differs: {actual_steps!r}")
    incomplete = [
        f"{row.get('skill_name')}={row.get('status')}" for row in steps if row.get("status") != "completed"
    ]
    if incomplete:
        failures.append("steps not completed: " + ", ".join(incomplete))
    expected_approvals = int(contract.get("expected_ordinary_checkpoints") or 0)
    if len(approvals) != expected_approvals:
        failures.append(
            f"ordinary checkpoint approvals were {len(approvals)}, expected {expected_approvals}"
        )

    listed = client.request_json(
        "GET", f"/api/workflows/{workflow['id']}/artifacts"
    ).get("artifacts") or []
    artifacts = {str(row.get("path")): row for row in listed}
    artifact_hashes: dict[str, str] = {}
    for path in contract["required_outputs"]:
        item = artifacts.get(path)
        minimum = int(contract["minimum_output_bytes"][path])
        if not item:
            failures.append(f"required output is missing: {path}")
            continue
        size = int(item.get("size") or 0)
        if size < minimum:
            failures.append(f"required output {path} has {size} bytes, below {minimum}")
            continue
        raw = client.artifact_bytes(str(workflow["id"]), path)
        if len(raw) != size:
            failures.append(f"artifact API size differs for {path}")
        artifact_hashes[path] = _sha256_bytes(raw)

    results_raw = client.artifact_bytes(str(workflow["id"]), "figures/all_results.json")
    results = _json_without_nonfinite(results_raw, "figures/all_results.json")
    if not isinstance(results, (dict, list)) or not results:
        failures.append("figures/all_results.json must be a non-empty object or array")
    else:
        _assert_finite_tree(results)

    improvement = client.artifact_bytes(
        str(workflow["id"]), "paper/PAPER_IMPROVEMENT_LOG.md"
    ).decode("utf-8", errors="replace")
    rounds = [int(value) for value in re.findall(r"(?m)^## Round (\d+)\s*$", improvement)]
    minimum_rounds = int(contract.get("minimum_improvement_rounds") or 1)
    maximum_rounds = int(contract["params"]["improvement_rounds"])
    if len(rounds) < minimum_rounds or len(rounds) > maximum_rounds:
        failures.append(
            f"paper improvement ran {len(rounds)} rounds, expected {minimum_rounds}..{maximum_rounds}"
        )
    if rounds and rounds != list(range(1, len(rounds) + 1)):
        failures.append(f"paper improvement round sequence is invalid: {rounds!r}")

    quality = client.request_json("GET", f"/api/workflows/{workflow['id']}/quality")
    blocking = [
        row
        for row in quality.get("issues") or []
        if str(row.get("severity")).upper() in {"P0", "P1"}
        and str(row.get("status")).lower() != "resolved"
    ]
    if blocking:
        failures.append(f"{len(blocking)} unresolved P0/P1 quality issues remain")

    agent_data = client.request_json("GET", f"/api/workflows/{workflow['id']}/agents")
    failed_agents = [
        row
        for row in agent_data.get("tasks") or []
        if str(row.get("status")).lower() in {"failed", "expired", "interrupted"}
    ]
    if failed_agents:
        failures.append(f"{len(failed_agents)} Agent tasks ended unsuccessfully")

    citation_rows = client.request_json(
        "GET", f"/api/workflows/{workflow['id']}/citations"
    ).get("citations") or []
    verified = [row for row in citation_rows if row.get("status") == "verified"]
    unresolved_citations = [row for row in citation_rows if row.get("status") != "verified"]
    minimum_citations = int(contract.get("minimum_verified_citations") or 0)
    if len(verified) < minimum_citations:
        failures.append(
            f"only {len(verified)} verified citations exist, expected at least {minimum_citations}"
        )
    if unresolved_citations:
        failures.append(f"{len(unresolved_citations)} citation records remain unverified")

    citation_report = client.artifact_bytes(
        str(workflow["id"]), "CITATION_VERIFICATION_REPORT.md"
    ).decode("utf-8", errors="replace")
    cited_match = re.search(r"(?im)^\s*-?\s*Cited records\s*:\s*(\d+)", citation_report)
    verified_match = re.search(r"(?im)^\s*-?\s*Verified\s*:\s*(\d+)", citation_report)
    unresolved_match = re.search(r"(?im)^\s*-?\s*Unresolved\s*:\s*(\d+)", citation_report)
    if not (cited_match and verified_match and unresolved_match):
        failures.append("citation verification report does not contain parseable totals")
    elif (
        int(unresolved_match.group(1)) != 0
        or int(cited_match.group(1)) != int(verified_match.group(1))
        or int(verified_match.group(1)) < minimum_citations
    ):
        failures.append("citation verification report is not fully verified")

    pdf = client.artifact_bytes(str(workflow["id"]), "paper/main.pdf")
    if not pdf.startswith(b"%PDF-"):
        failures.append("paper/main.pdf does not have a PDF signature")
    compile_report = client.artifact_bytes(
        str(workflow["id"]), "paper/COMPILE_REPORT.md"
    ).decode("utf-8", errors="replace")
    if re.search(r"(?i)\b(?:failed|failure|fatal error)\b", compile_report):
        failures.append("paper/COMPILE_REPORT.md contains a failure marker")

    if failures:
        raise GoldenError("Strict golden acceptance failed:\n- " + "\n- ".join(failures))
    return {
        "workflow_id": workflow["id"],
        "status": "passed",
        "steps": actual_steps,
        "ordinary_checkpoints_approved": len(approvals),
        "improvement_rounds": len(rounds),
        "verified_citations": len(verified),
        "quality_issue_count": len(quality.get("issues") or []),
        "artifact_hashes": artifact_hashes,
    }


def _new_run_directory() -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = ROOT / "build-cache" / "golden" / "runs" / stamp
    path.mkdir(parents=True, exist_ok=False)
    return path


def probe_saved_connection(
    source_data_dir: Path, *, connection_id: str = ""
) -> dict[str, Any]:
    """Run only the mandatory synthetic tool roundtrip in an isolated backend."""

    run_dir = _new_run_directory()
    target_data_dir = run_dir / "data"
    result_path = run_dir / "connection-probe-result.json"
    try:
        staged = stage_saved_connection(
            source_data_dir, target_data_dir, connection_id=connection_id
        )
        with isolated_backend(run_dir, secrets=[]) as backend:
            client = ApiClient(backend.url)
            connection = _select_external_connection(
                client, [], connection_id=str(staged["id"])
            )
        result = {
            "schema_version": 1,
            "status": "passed",
            "completed_at": _utc_now(),
            "connection": {
                "id": connection.get("id"),
                "model": connection.get("model"),
                "protocol": connection.get("protocol"),
            },
            "capability_cache_was_copied": staged["capability_cache_copied"],
            "tool_side_effects": "none; mas_probe_echo is synthetic and was not executed locally",
        }
    finally:
        scrub_staged_connection(target_data_dir)
        (run_dir / "backend.log").unlink(missing_ok=True)
    if not staged_connection_is_scrubbed(target_data_dir):
        raise GoldenError("The isolated saved connection could not be securely scrubbed")
    _write_json(result_path, result)
    print(f"SAVED_CONNECTION_PROBE_PASS: {result_path}", flush=True)
    return result


def run_golden(
    contract: dict[str, Any],
    input_dir: Path,
    *,
    app_url: str = "",
    saved_data_dir: Path | None = None,
    saved_connection_id: str = "",
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    source_manifest = require_prepared_input(contract, input_dir)
    gateway_values = [
        os.environ.get("MAS_GOLDEN_BASE_URL", "").strip(),
        os.environ.get("MAS_GOLDEN_API_KEY", ""),
        os.environ.get("MAS_GOLDEN_MODEL", "").strip(),
    ]
    gateway_present = [bool(value) for value in gateway_values]
    if any(gateway_present) and not all(gateway_present):
        raise PrerequisiteError(
            "MAS_GOLDEN_BASE_URL, MAS_GOLDEN_API_KEY and MAS_GOLDEN_MODEL must be set together."
        )
    source_count = int(bool(app_url)) + int(bool(saved_data_dir)) + int(all(gateway_present))
    if source_count > 1:
        raise PrerequisiteError(
            "Use exactly one connection source: a running API, a saved DPAPI profile, or the "
            "three MAS_GOLDEN_* gateway variables."
        )
    if source_count == 0:
        raise PrerequisiteError(
            "A real LLM connection is required. Set MAS_GOLDEN_BASE_URL, MAS_GOLDEN_API_KEY "
            "and MAS_GOLDEN_MODEL, reuse a saved DPAPI profile, or point MAS_GOLDEN_APP_URL "
            "at a running AModeling API."
        )

    run_dir = _new_run_directory()
    api_key = gateway_values[1]
    header_secrets = list(_parse_custom_headers().values()) if all(gateway_present) else []
    secrets = [api_key, *header_secrets]
    backend_context: Any
    connection_source: str
    staged_connection: dict[str, Any] | None = None
    if app_url:
        connection_source = "running_api"
        client = ApiClient(app_url, secrets=secrets)
        _wait_for_health(client)
        backend_context = contextlib.nullcontext(None)
    elif saved_data_dir:
        connection_source = "saved_dpapi"
        staged_connection = stage_saved_connection(
            saved_data_dir,
            run_dir / "data",
            connection_id=saved_connection_id,
        )
        secrets = []
        backend_context = isolated_backend(run_dir, secrets=[])
    else:
        connection_source = "environment"
        backend_context = isolated_backend(run_dir, secrets=secrets)

    started_at = _utc_now()
    result_path = run_dir / "golden-result.json"
    workflow_id: str | None = None
    try:
        with backend_context as backend:
            if backend is not None:
                client = ApiClient(backend.url, secrets=secrets)
                connection = (
                    _select_external_connection(
                        client,
                        contract["expected_steps"],
                        connection_id=str((staged_connection or {})["id"]),
                    )
                    if connection_source == "saved_dpapi"
                    else _configure_isolated_connection(client)
                )
            else:
                connection = _select_external_connection(client, contract["expected_steps"])
            print(
                "Mandatory tool-call roundtrip passed "
                f"(protocol={connection.get('protocol')}, model={connection.get('model')}).",
                flush=True,
            )
            workflow = client.request_json(
                "POST",
                "/api/workflows",
                {
                    "template": contract["template"],
                    "title": contract["title"],
                    "params": contract["params"],
                    "enable_checkpoints": bool(contract.get("enable_checkpoints", True)),
                },
            )
            workflow_id = str(workflow["id"])
            upload_paths = [
                input_dir.joinpath(*PurePosixPath(name).parts)
                for name in contract["source"]["required_members"]
            ]
            upload = client.upload_files(workflow_id, upload_paths)
            if not upload.get("ok") or len(upload.get("files") or []) != len(upload_paths):
                raise GoldenError("Not every official C-problem input was uploaded")
            client.request_json("POST", f"/api/workflows/{workflow_id}/start")
            effective_timeout = timeout_seconds or int(contract["maximum_runtime_seconds"])
            terminal, approvals = _poll_workflow(client, workflow_id, effective_timeout)
            accepted = validate_completed_run(client, terminal, contract, approvals)
            result = {
                "schema_version": 1,
                "case_id": contract["case_id"],
                "started_at": started_at,
                "completed_at": _utc_now(),
                "source_archive_sha256": source_manifest["archive_sha256"],
                "connection": {
                    "id": connection.get("id"),
                    "model": connection.get("model"),
                    "protocol": connection.get("protocol"),
                },
                **accepted,
            }
            _write_json(result_path, result)
            print(f"STRICT_GOLDEN_PASS: {result_path}", flush=True)
            return result
    except Exception as exc:
        failure = {
            "schema_version": 1,
            "case_id": contract["case_id"],
            "started_at": started_at,
            "completed_at": _utc_now(),
            "workflow_id": workflow_id,
            "status": "failed",
            "error": _redact(str(exc), secrets),
        }
        _write_json(result_path, failure)
        raise


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Strict AModeling golden-case harness")
    subcommands = parser.add_subparsers(dest="command", required=True)
    fetch = subcommands.add_parser("fetch", help="download and safely extract the official input")
    fetch.add_argument("--contract", type=Path, default=DEFAULT_CONTRACT)
    fetch.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT)
    fetch.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    fetch.add_argument("--force", action="store_true")
    run = subcommands.add_parser("run", help="run and strictly validate the real full chain")
    run.add_argument("--contract", type=Path, default=DEFAULT_CONTRACT)
    run.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT)
    run.add_argument("--app-url", default=os.environ.get("MAS_GOLDEN_APP_URL", ""))
    run.add_argument("--saved-data-dir", type=Path)
    run.add_argument("--saved-connection-id", default="")
    run.add_argument("--timeout-seconds", type=int, default=0)
    probe = subcommands.add_parser(
        "probe-saved", help="clone a saved DPAPI profile and run only the synthetic tool probe"
    )
    probe.add_argument("--saved-data-dir", type=Path, required=True)
    probe.add_argument("--saved-connection-id", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "probe-saved":
            probe_saved_connection(
                args.saved_data_dir,
                connection_id=str(args.saved_connection_id or ""),
            )
            return 0
        contract = load_contract(args.contract)
        if args.command == "fetch":
            manifest = prepare_official_input(
                contract,
                args.input_dir,
                args.archive,
                force=bool(args.force),
            )
            print(
                f"Official golden input verified: {args.input_dir} "
                f"({len(manifest['files'])} files, SHA-256 {manifest['archive_sha256']})",
                flush=True,
            )
            return 0
        run_golden(
            contract,
            args.input_dir,
            app_url=str(args.app_url or ""),
            saved_data_dir=args.saved_data_dir,
            saved_connection_id=str(args.saved_connection_id or ""),
            timeout_seconds=args.timeout_seconds or None,
        )
        return 0
    except PrerequisiteError as exc:
        print(f"PREREQUISITE_NOT_MET: {_redact(str(exc), [os.environ.get('MAS_GOLDEN_API_KEY', '')])}", file=sys.stderr)
        return PREREQUISITE_EXIT
    except GoldenError as exc:
        print(f"STRICT_GOLDEN_FAIL: {_redact(str(exc), [os.environ.get('MAS_GOLDEN_API_KEY', '')])}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"STRICT_GOLDEN_FAIL: {_redact(str(exc), [os.environ.get('MAS_GOLDEN_API_KEY', '')])}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
