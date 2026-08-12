from __future__ import annotations

import csv
import json
import random
import re
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

from ..database import db, now
from .llm import LLMConfig, OpenAICompatClient
from .lifecycle import lifecycle


TEXT_SUFFIXES = {".md", ".txt", ".tex", ".bib", ".py", ".json", ".jsonl", ".csv", ".html", ".svg"}
DATA_SUFFIXES = {".csv", ".json", ".jsonl", ".parquet", ".pq", ".xlsx", ".xls"}
MAX_FULLTEXT_BYTES = 2_000_000
MAX_FULLTEXT_LINES = 5_000
PROFILE_SAMPLE_ROWS = 5

_PLAN_MARKERS = (
    "current plan",
    "execution plan",
    "remaining plan",
    "\u5f53\u524d\u8ba1\u5212",
    "\u5b9e\u65bd\u8ba1\u5212",
    "\u6267\u884c\u8ba1\u5212",
    "\u540e\u7eed\u8ba1\u5212",
    "\u5f85\u529e\u4e8b\u9879",
)
_UNRESOLVED_MARKERS = (
    "unresolved",
    "open question",
    "blocker",
    "not yet resolved",
    "\u672a\u89e3\u51b3",
    "\u5f85\u786e\u8ba4",
    "\u5f85\u5904\u7406",
    "\u963b\u585e",
    "\u65e0\u6cd5\u786e\u8ba4",
)
_URL_RE = re.compile(r"https?://[^\s<>\]\[()\"']+", re.IGNORECASE)
_DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.IGNORECASE)
_CITE_RE = re.compile(r"\\cite[a-zA-Z*]*\{([^}]+)\}")
_FILE_REF_RE = re.compile(
    r"(?:(?:[A-Za-z]:[\\/])|(?:\.\.?[\\/])?)?"
    r"(?:[^\s:\uFF1A,\uFF0C;\uFF1B<>\"'|]+[\\/])*"
    r"[^\s:\uFF1A,\uFF0C;\uFF1B<>\"'|]+\."
    r"(?:md|txt|tex|bib|py|json|jsonl|csv|parquet|pq|xlsx|xls|html|svg)"
    r"(?::L?\d+)?",
    re.IGNORECASE,
)
_EXPLICIT_SOURCE_RE = re.compile(
    r"(?:source_refs?|source|evidence|\u6765\u6e90|\u8bc1\u636e)"
    r"\s*[:\uFF1A]\s*([^\s,\uFF0C;\uFF1B]+)",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?:%|\u2030|[eE][+-]?\d+)?")


def estimate_tokens(value: str) -> int:
    try:
        import tiktoken

        return len(tiktoken.get_encoding("o200k_base").encode(value))
    except Exception:
        return max(1, len(value) // 4)


def _message_text(message: dict[str, Any]) -> str:
    """Serialize every model-visible field, including tool names and arguments."""
    visible = {
        key: value
        for key, value in message.items()
        if key not in {"created_at", "token_estimate"} and value not in (None, "", [], {})
    }
    return json.dumps(visible, ensure_ascii=False, sort_keys=True, default=str)


def message_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_tokens(_message_text(message)) + 8 for message in messages)


def _chunks(text: str, maximum: int = 12_000) -> list[tuple[int, str]]:
    lines = text.splitlines()
    chunks: list[tuple[int, str]] = []
    current: list[str] = []
    start = 1
    size = 0
    for number, line in enumerate(lines, 1):
        if current and size + len(line) + 1 > maximum:
            chunks.append((start, "\n".join(current)))
            current = []
            start = number
            size = 0
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append((start, "\n".join(current)))
    return chunks


def _safe_fts_query(query: str) -> str:
    words = re.findall(r"[A-Za-z0-9_\u4e00-\u9fff]{2,}", query)
    return " OR ".join(f'"{word}"' for word in words[:20])


def _ensure_memory_fts() -> bool:
    """Create the optional FTS index lazily for migrated and test databases."""
    try:
        db.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING "
            "fts5(workflow_id UNINDEXED, scope UNINDEXED, content, source_ref UNINDEXED)"
        )
        return True
    except Exception:
        return False


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date, Decimal)):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return str(value)


def _quoted_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _duckdb_dataset_expression(path: Path) -> str | None:
    escaped = str(path).replace("'", "''")
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return f"read_csv_auto('{escaped}', sample_size=-1)"
    if suffix in {".json", ".jsonl"}:
        return f"read_json_auto('{escaped}')"
    if suffix in {".parquet", ".pq"}:
        return f"read_parquet('{escaped}')"
    return None


def _duckdb_profile(path: Path, relative: str) -> dict[str, Any] | None:
    expression = _duckdb_dataset_expression(path)
    if not expression:
        return None
    try:
        import duckdb
    except Exception:
        return None

    connection = duckdb.connect(":memory:")
    try:
        # Only a temporary in-memory view is created. Every query against the
        # project file is SELECT-only and the source file is never attached.
        connection.execute(f"CREATE TEMP VIEW dataset AS SELECT * FROM {expression}")
        row_count = int(connection.execute("SELECT COUNT(*) FROM dataset").fetchone()[0])
        described = connection.execute("DESCRIBE SELECT * FROM dataset").fetchall()
        columns = [{"name": str(item[0]), "type": str(item[1])} for item in described]
        missing: dict[str, int] = {}
        for offset in range(0, len(columns), 64):
            batch = columns[offset : offset + 64]
            expressions = [
                f"SUM(CASE WHEN {_quoted_identifier(item['name'])} IS NULL THEN 1 ELSE 0 END)"
                for item in batch
            ]
            values = connection.execute("SELECT " + ",".join(expressions) + " FROM dataset").fetchone()
            missing.update({item["name"]: int(value or 0) for item, value in zip(batch, values)})
        if row_count > 10_000:
            sample_query = f"SELECT * FROM dataset USING SAMPLE {PROFILE_SAMPLE_ROWS} ROWS (reservoir, 42)"
            sampling = {"method": "reservoir", "size": PROFILE_SAMPLE_ROWS, "seed": 42}
        else:
            sample_query = f"SELECT * FROM dataset LIMIT {PROFILE_SAMPLE_ROWS}"
            sampling = {"method": "head", "size": min(PROFILE_SAMPLE_ROWS, row_count)}
        cursor = connection.execute(sample_query)
        sample_names = [str(item[0]) for item in cursor.description]
        sample = [
            {name: _jsonable(value) for name, value in zip(sample_names, row)}
            for row in cursor.fetchall()
        ]
        return {
            "kind": "dataset_profile",
            "source_ref": f"{relative}#dataset-profile",
            "path": relative,
            "format": path.suffix.lower().lstrip("."),
            "bytes": path.stat().st_size,
            "rows": row_count,
            "column_count": len(columns),
            "columns": [
                {**item, "missing": missing.get(item["name"], 0)} for item in columns
            ],
            "wide": len(columns) > 50,
            "long": row_count > 10_000,
            "sampling": sampling,
            "sample": sample,
            "content_indexed": False,
            "read_only": True,
        }
    except Exception:
        return None
    finally:
        connection.close()


def _value_type(value: Any) -> str:
    if value is None or value == "":
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, (date, datetime)):
        return "datetime"
    text = str(value).strip()
    if re.fullmatch(r"[+-]?\d+", text):
        return "integer"
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\d*\.\d+)(?:[eE][+-]?\d+)?", text):
        return "number"
    return "string"


def _profile_tabular_rows(
    rows: Iterable[Iterable[Any]],
    headers: list[str],
) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    missing = [0 for _ in headers]
    types: list[set[str]] = [set() for _ in headers]
    head: list[dict[str, Any]] = []
    reservoir: list[dict[str, Any]] = []
    generator = random.Random(42)
    row_count = 0
    for raw_row in rows:
        row_count += 1
        values = list(raw_row)
        record: dict[str, Any] = {}
        for index, header in enumerate(headers):
            value = values[index] if index < len(values) else None
            value_type = _value_type(value)
            if value_type == "null":
                missing[index] += 1
            else:
                types[index].add(value_type)
            record[header] = _jsonable(value)
        if len(head) < PROFILE_SAMPLE_ROWS:
            head.append(record)
        if len(reservoir) < PROFILE_SAMPLE_ROWS:
            reservoir.append(record)
        else:
            replacement = generator.randrange(row_count)
            if replacement < PROFILE_SAMPLE_ROWS:
                reservoir[replacement] = record
    schema = []
    for index, header in enumerate(headers):
        observed = sorted(types[index])
        schema.append(
            {
                "name": header,
                "type": observed[0] if len(observed) == 1 else "mixed[" + ",".join(observed) + "]",
                "missing": missing[index],
            }
        )
    if row_count > 10_000:
        return row_count, schema, reservoir, {
            "method": "reservoir",
            "size": len(reservoir),
            "seed": 42,
        }
    return row_count, schema, head, {"method": "head", "size": len(head)}


def _csv_profile(path: Path, relative: str) -> dict[str, Any] | None:
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
            reader = csv.reader(handle)
            raw_headers = next(reader, [])
            if not raw_headers:
                return None
            headers = [str(value).strip() or f"column_{index + 1}" for index, value in enumerate(raw_headers)]
            rows, columns, sample, sampling = _profile_tabular_rows(reader, headers)
        return {
            "kind": "dataset_profile",
            "source_ref": f"{relative}#dataset-profile",
            "path": relative,
            "format": "csv",
            "bytes": path.stat().st_size,
            "rows": rows,
            "column_count": len(columns),
            "columns": columns,
            "wide": len(columns) > 50,
            "long": rows > 10_000,
            "sampling": sampling,
            "sample": sample,
            "content_indexed": False,
            "read_only": True,
            "profile_engine": "python_streaming_fallback",
        }
    except (OSError, csv.Error):
        return None


def _xlsx_profile(path: Path, relative: str) -> dict[str, Any] | None:
    if path.suffix.lower() != ".xlsx":
        return None
    try:
        from openpyxl import load_workbook
    except Exception:
        return None
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
        sheets: list[dict[str, Any]] = []
        for worksheet in workbook.worksheets:
            rows = worksheet.iter_rows(values_only=True)
            raw_headers = list(next(rows, ()))
            headers = [
                str(value).strip() if value not in (None, "") else f"column_{index + 1}"
                for index, value in enumerate(raw_headers)
            ]
            row_count, columns, sample, sampling = _profile_tabular_rows(rows, headers)
            sheets.append(
                {
                    "name": worksheet.title,
                    "rows": row_count,
                    "column_count": len(columns),
                    "columns": columns,
                    "sampling": sampling,
                    "sample": sample,
                }
            )
        return {
            "kind": "dataset_profile",
            "source_ref": f"{relative}#dataset-profile",
            "path": relative,
            "format": "xlsx",
            "bytes": path.stat().st_size,
            "sheet_count": len(sheets),
            "sheets": sheets,
            "rows": sum(sheet["rows"] for sheet in sheets),
            "column_count": max((sheet["column_count"] for sheet in sheets), default=0),
            "wide": any(sheet["column_count"] > 50 for sheet in sheets),
            "long": any(sheet["rows"] > 10_000 for sheet in sheets),
            "content_indexed": False,
            "read_only": True,
            "profile_engine": "openpyxl_read_only",
        }
    except Exception:
        return None
    finally:
        try:
            workbook.close()
        except (NameError, AttributeError):
            pass


def _dataset_profile(path: Path, relative: str) -> dict[str, Any] | None:
    return (
        _duckdb_profile(path, relative)
        or (_csv_profile(path, relative) if path.suffix.lower() == ".csv" else None)
        or _xlsx_profile(path, relative)
    )


def _streaming_text_profile(path: Path, relative: str) -> dict[str, Any]:
    first: list[dict[str, Any]] = []
    last: deque[dict[str, Any]] = deque(maxlen=PROFILE_SAMPLE_ROWS)
    line_count = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line_count, line in enumerate(handle, 1):
            record = {"line": line_count, "text": line.rstrip("\r\n")[:500]}
            if line_count <= PROFILE_SAMPLE_ROWS:
                first.append(record)
            last.append(record)
    sample = first
    if line_count > PROFILE_SAMPLE_ROWS * 2:
        sample = first + list(last)
    return {
        "kind": "large_text_profile",
        "source_ref": f"{relative}#text-profile",
        "path": relative,
        "format": path.suffix.lower().lstrip("."),
        "bytes": path.stat().st_size,
        "lines": line_count,
        "sampling": {"method": "head_tail", "head": len(first), "tail": len(sample) - len(first)},
        "sample": sample,
        "content_indexed": False,
        "read_only": True,
    }


def _line_count(text: str) -> int:
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


@dataclass(frozen=True)
class TranscriptEvent:
    messages: tuple[dict[str, Any], ...]
    message_indexes: tuple[int, ...]
    orphan_tool: bool = False

    @property
    def is_system(self) -> bool:
        return all(message.get("role") == "system" for message in self.messages)

    @property
    def tokens(self) -> int:
        return message_tokens(list(self.messages))


def _tool_call_ids(message: dict[str, Any]) -> set[str]:
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return set()
    return {
        str(call.get("id"))
        for call in calls
        if isinstance(call, dict) and call.get("id") is not None
    }


def _transcript_events(messages: list[dict[str, Any]]) -> list[TranscriptEvent]:
    """Group a native tool request and all contiguous matching results."""
    events: list[TranscriptEvent] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        call_ids = _tool_call_ids(message) if message.get("role") == "assistant" else set()
        if call_ids:
            grouped = [message]
            indexes = [index + 1]
            cursor = index + 1
            while cursor < len(messages) and messages[cursor].get("role") == "tool":
                tool_message = messages[cursor]
                tool_call_id = str(tool_message.get("tool_call_id") or "")
                if tool_call_id not in call_ids:
                    break
                grouped.append(tool_message)
                indexes.append(cursor + 1)
                cursor += 1
            events.append(TranscriptEvent(tuple(grouped), tuple(indexes)))
            index = cursor
            continue
        events.append(
            TranscriptEvent(
                (message,),
                (index + 1,),
                orphan_tool=message.get("role") == "tool",
            )
        )
        index += 1
    return events


def _event_is_current_plan(event: TranscriptEvent) -> bool:
    for message in event.messages:
        metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        if metadata.get("pin") in {True, "current_plan"} or metadata.get("memory_role") == "current_plan":
            return True
        content = str(message.get("content") or "").lower()
        if any(marker in content for marker in _PLAN_MARKERS):
            return True
    return False


def _event_source_refs(event: TranscriptEvent) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for message_index, message in zip(event.message_indexes, event.messages):
        ref: dict[str, Any] = {
            "id": f"agent_message:{message_index}",
            "kind": "agent_message",
            "message_index": message_index,
            "role": str(message.get("role") or "unknown"),
        }
        metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        supplied = metadata.get("source_refs") or metadata.get("source_ref")
        if supplied:
            ref["supplied_refs"] = supplied if isinstance(supplied, list) else [supplied]
        refs.append(ref)
    return refs


def _content_sentences(messages: Iterable[dict[str, Any]]) -> Iterable[str]:
    for message in messages:
        content = str(message.get("content") or "")
        for sentence in re.split(r"(?<=[.!?\u3002\uFF01\uFF1F])\s+|[\r\n]+", content):
            sentence = sentence.strip(" \t-*\u2022")
            if sentence:
                yield sentence[:1000]


def _claim_refs(sentence: str) -> list[str]:
    refs: list[str] = []
    refs.extend(_URL_RE.findall(sentence))
    refs.extend(_DOI_RE.findall(sentence))
    refs.extend(_FILE_REF_RE.findall(sentence))
    refs.extend(_EXPLICIT_SOURCE_RE.findall(sentence))
    for citation_group in _CITE_RE.findall(sentence):
        refs.extend(f"citation:{item.strip()}" for item in citation_group.split(",") if item.strip())
    # Keep order while removing duplicate regex overlaps.
    return list(dict.fromkeys(ref.rstrip(".,\u3002") for ref in refs if ref))


def _extract_structured_facts(events: list[TranscriptEvent]) -> list[dict[str, Any]]:
    facts: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for event in events:
        transcript_ref = f"agent_message:{event.message_indexes[0]}"
        for sentence in _content_sentences(event.messages):
            lowered = sentence.lower()
            refs = _claim_refs(sentence)
            kind: str | None = None
            authoritative = False
            if any(marker in lowered for marker in _UNRESOLVED_MARKERS) or sentence.endswith(("?", "\uFF1F")):
                kind = "unresolved"
                refs = refs or [transcript_ref]
            elif (_DOI_RE.search(sentence) or _CITE_RE.search(sentence)):
                kind = "citation"
            elif refs and _NUMBER_RE.search(sentence):
                kind = "numeric_fact"
                authoritative = any(
                    not ref.startswith(("agent_message:", "citation:")) for ref in refs
                )
            if not kind:
                continue
            key = (kind, sentence[:500])
            if key in seen:
                continue
            seen.add(key)
            facts.append(
                {
                    "id": f"fact:{len(facts) + 1}",
                    "kind": kind,
                    "claim": sentence[:500],
                    "source_refs": refs,
                    "authoritative": authoritative,
                    "status": "open" if kind == "unresolved" else "recorded",
                }
            )
    return facts


def _render_events(events: list[TranscriptEvent]) -> str:
    rendered: list[str] = []
    for event in events:
        label = ",".join(str(index) for index in event.message_indexes)
        rendered.append(f"## source_ref=agent_message:{label}")
        for message in event.messages:
            rendered.append(_message_text(message))
    return "\n".join(rendered)


def _summary_content(result: dict[str, Any]) -> str:
    try:
        return str(result["choices"][0].get("message", {}).get("content") or "").strip()
    except (KeyError, IndexError, TypeError):
        return ""


class ContextManager:
    def index_workspace(self, workflow_id: str, workspace: Path) -> int:
        if not _ensure_memory_fts():
            return 0
        try:
            db.execute("DELETE FROM memory_fts WHERE workflow_id=? AND scope='artifact'", (workflow_id,))
        except Exception:
            return 0
        indexed = 0
        for path in sorted(workspace.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES | DATA_SUFFIXES:
                continue
            relative_path = path.relative_to(workspace)
            if any(part.startswith(".") for part in relative_path.parts):
                continue
            relative = relative_path.as_posix()
            size = path.stat().st_size
            profile: dict[str, Any] | None = None
            text: str | None = None
            if path.suffix.lower() in TEXT_SUFFIXES and size <= MAX_FULLTEXT_BYTES:
                text = path.read_text(encoding="utf-8", errors="replace")
                if _line_count(text) > MAX_FULLTEXT_LINES:
                    profile = _dataset_profile(path, relative) if path.suffix.lower() in DATA_SUFFIXES else None
                    profile = profile or _streaming_text_profile(path, relative)
            else:
                profile = _dataset_profile(path, relative) if path.suffix.lower() in DATA_SUFFIXES else None
                if profile is None and path.suffix.lower() in TEXT_SUFFIXES:
                    profile = _streaming_text_profile(path, relative)
            if profile is not None:
                db.execute(
                    "INSERT INTO memory_fts(workflow_id,scope,content,source_ref) VALUES(?,?,?,?)",
                    (
                        workflow_id,
                        "artifact",
                        json.dumps(profile, ensure_ascii=False, sort_keys=True),
                        str(profile["source_ref"]),
                    ),
                )
                indexed += 1
                continue
            if text is None:
                continue
            for start, chunk in _chunks(text):
                db.execute(
                    "INSERT INTO memory_fts(workflow_id,scope,content,source_ref) VALUES(?,?,?,?)",
                    (workflow_id, "artifact", chunk, f"{relative}:{start}"),
                )
                indexed += 1
        return indexed

    def retrieve(self, workflow_id: str, query: str, limit: int = 12) -> str:
        expression = _safe_fts_query(query)
        if not expression or not _ensure_memory_fts():
            return ""
        try:
            rows = db.all(
                """SELECT source_ref,content,bm25(memory_fts) AS score FROM memory_fts
                   WHERE workflow_id=? AND scope IN ('artifact','summary') AND memory_fts MATCH ?
                   ORDER BY score LIMIT ?""",
                (workflow_id, expression, limit),
            )
        except Exception:
            return ""
        return "\n\n".join(f"## {row['source_ref']}\n{row['content']}" for row in rows)

    def project_context(self, workflow: dict[str, Any], step: dict[str, Any]) -> str:
        workspace = Path(workflow["workspace_dir"])
        self.index_workspace(workflow["id"], workspace)
        query = " ".join(
            [
                workflow["title"],
                step["display_name"],
                step["skill_name"],
                *[str(item) for item in step.get("output_files", [])],
            ]
        )
        return self.retrieve(workflow["id"], query)

    async def _summarize_events(
        self,
        events: list[TranscriptEvent],
        client: OpenAICompatClient,
        output_budget: int,
        workflow_id: str,
        step_run_id: str | None,
    ) -> str:
        source = _render_events(events)
        pieces = [chunk for _, chunk in _chunks(source, 40_000)] or [source]
        per_piece = max(256, min(2048, output_budget // max(1, len(pieces))))
        summaries: list[str] = []
        for chunk in pieces:
            result = await self._summary_complete(
                workflow_id,
                step_run_id,
                client,
                [
                    {
                        "role": "system",
                        "content": (
                            "Compress an agent transcript without inventing facts. Preserve the current plan, "
                            "decisions, unresolved questions, file changes, citations, tool outcomes, and next actions. "
                            "Every factual or numeric statement must carry one of the exact source_ref labels from the "
                            "input. Claims without a source_ref must be explicitly labelled non-authoritative. Never "
                            "separate a tool request from its result when describing an event."
                        ),
                    },
                    {"role": "user", "content": chunk},
                ],
                per_piece,
            )
            content = _summary_content(result)
            if content:
                summaries.append(content)
        combined = "\n\n".join(summaries)
        if estimate_tokens(combined) <= output_budget or len(summaries) <= 1:
            return combined
        result = await self._summary_complete(
            workflow_id,
            step_run_id,
            client,
            [
                {
                    "role": "system",
                    "content": (
                        "Merge these transcript summaries within the requested budget. Keep exact source_ref labels, "
                        "unresolved questions, citations, tool outcomes and next actions. Unsourced prose is "
                        "non-authoritative; do not invent facts."
                    ),
                },
                {"role": "user", "content": combined},
            ],
            output_budget,
        )
        return _summary_content(result) or combined

    @staticmethod
    async def _summary_complete(
        workflow_id: str,
        step_run_id: str | None,
        client: OpenAICompatClient,
        messages: list[dict[str, Any]],
        max_output_tokens: int,
    ) -> dict[str, Any]:
        ticket = (
            lifecycle.before_model(
                workflow_id,
                name=f"context:{client.config.model}",
                step_run_id=step_run_id,
            )
            if step_run_id
            else None
        )
        try:
            result = await client.complete(messages, max_output_tokens=max_output_tokens)
        except Exception:
            if ticket:
                lifecycle.after_model(ticket, status="failed")
            raise
        if ticket:
            usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
            lifecycle.after_model(
                ticket,
                status="completed",
                counters={
                    "prompt_tokens": int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
                    "output_tokens": int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
                },
            )
        return result

    async def compact_if_needed(
        self,
        messages: list[dict[str, Any]],
        client: OpenAICompatClient,
        workflow_id: str,
        scope: str,
        *,
        step_run_id: str | None = None,
    ) -> list[dict[str, Any]]:
        config: LLMConfig = client.config
        # Unknown models arrive with the LLMConfig default of 64K. Reserve the
        # configured output and a fixed 8K block for tools/protocol overhead.
        usable = max(
            8192,
            int(config.context_window or 270_000)
            - config.max_output_tokens
            - int(getattr(config, "tool_reserve_tokens", 16384))
            - 8192,
        )
        if message_tokens(messages) < int(usable * 0.75):
            return messages

        events = _transcript_events(messages)
        system_indexes = {index for index, event in enumerate(events) if event.is_system}
        non_system = [index for index, event in enumerate(events) if not event.is_system and not event.orphan_tool]
        plan_candidates = [index for index in non_system if _event_is_current_plan(events[index])]
        selected = set(system_indexes)
        if plan_candidates:
            selected.add(plan_candidates[-1])

        # Keep the latest interaction events, but choose only whole events so a
        # tool request can never be cut away from its matching result messages.
        selected.update(non_system[-2:])
        summary_reserve = max(512, min(4096, int(usable * 0.10)))
        target_total = int(usable * 0.50)
        fixed_tokens = sum(events[index].tokens for index in selected)
        recent_budget = max(0, target_total - fixed_tokens - summary_reserve)
        used_recent = 0
        for index in reversed(non_system):
            if index in selected:
                continue
            event_tokens = events[index].tokens
            if used_recent + event_tokens > recent_budget:
                continue
            selected.add(index)
            used_recent += event_tokens

        removed = [event for index, event in enumerate(events) if index not in selected]
        if not removed:
            return [message for event in events if not event.orphan_tool for message in event.messages]

        source_refs = [ref for event in removed for ref in _event_source_refs(event)]
        facts = _extract_structured_facts(removed)
        summary = await self._summarize_events(
            removed,
            client,
            summary_reserve,
            workflow_id,
            step_run_id,
        )
        snapshot_id = uuid.uuid4().hex
        db.execute(
            """INSERT INTO memory_snapshots(id,workflow_id,scope,summary,source_refs,facts,token_estimate,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (
                snapshot_id,
                workflow_id,
                scope,
                summary,
                json.dumps(source_refs, ensure_ascii=False),
                json.dumps(facts, ensure_ascii=False),
                estimate_tokens(summary),
                now(),
            ),
        )
        try:
            _ensure_memory_fts()
            db.execute(
                "INSERT INTO memory_fts(workflow_id,scope,content,source_ref) VALUES(?,?,?,?)",
                (workflow_id, "summary", summary, f"memory_snapshot:{snapshot_id}"),
            )
        except Exception:
            pass
        memory_message = {
            "role": "user",
            "content": (
                "Persistent transcript memory. The narrative summary is non-authoritative unless a claim includes "
                "an exact source_ref. Only facts with authoritative=true may be reused as facts without reopening "
                "their source; citation records still require the citation verification gate.\n\n"
                f"STRUCTURED_FACTS={json.dumps(facts, ensure_ascii=False)}\n\n"
                f"NARRATIVE_SUMMARY:\n{summary}"
            ),
        }
        retained = [
            message
            for index, event in enumerate(events)
            if index in selected and not event.is_system and not event.orphan_tool
            for message in event.messages
        ]
        systems = [
            message
            for index, event in enumerate(events)
            if index in system_indexes
            for message in event.messages
        ]
        return systems + [memory_message] + retained


context_manager = ContextManager()
