from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from amodeling.database import db, now
from amodeling.services.llm import LLMConfig
from amodeling.services.memory import ContextManager, _transcript_events, message_tokens


class SummaryClient:
    def __init__(self) -> None:
        self.config = LLMConfig(
            base_url="https://example.test/v1/chat/completions",
            api_key="test",
            model="unknown-compatible-model",
            custom_headers={},
            context_window=16_384,
            max_output_tokens=512,
        )
        self.requests: list[list[dict[str, Any]]] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        stream: bool = False,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        self.requests.append(messages)
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            "Prior work was compressed [source_ref=agent_message:3]. "
                            "An unresolved validation remains [source_ref=agent_message:3]."
                        )
                    }
                }
            ]
        }


def _workflow(workspace: Path, workflow_id: str = "memory-wf") -> None:
    timestamp = now()
    db.execute(
        """INSERT INTO workflows(id,template,title,params,status,workspace_dir,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (workflow_id, "comp_cumcm", "Memory test", "{}", "running", str(workspace), timestamp, timestamp),
    )


def _assert_no_orphan_tool_messages(messages: list[dict[str, Any]]) -> None:
    pending: set[str] = set()
    for message in messages:
        if message.get("role") == "assistant":
            pending = {
                str(call["id"])
                for call in message.get("tool_calls") or []
                if isinstance(call, dict) and call.get("id")
            }
        elif message.get("role") == "tool":
            tool_call_id = str(message.get("tool_call_id") or "")
            assert tool_call_id in pending
            pending.remove(tool_call_id)


def test_native_parallel_tool_request_and_results_form_one_event() -> None:
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": "one", "arguments": "{}"}},
                {"id": "b", "type": "function", "function": {"name": "two", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "a", "content": "first"},
        {"role": "tool", "tool_call_id": "b", "content": "second"},
        {"role": "user", "content": "continue"},
    ]

    events = _transcript_events(messages)

    assert len(events) == 2
    assert [message["role"] for message in events[0].messages] == ["assistant", "tool", "tool"]
    assert events[0].message_indexes == (1, 2, 3)
    assert events[0].orphan_tool is False


@pytest.mark.asyncio
async def test_compaction_keeps_tool_events_atomic_and_persists_sourced_facts(tmp_path: Path) -> None:
    _workflow(tmp_path)
    client = SummaryClient()
    old_transcript = " ".join(f"old_token_{index}" for index in range(5_500))
    old_transcript += (
        "\nfigures/all_results.json:12 records the verified result 42.5."
        "\nCitation DOI 10.1000/example remains to be verified."
        "\nUnresolved: confirm the boundary condition?"
    )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "SYSTEM CONSTRAINT: never invent numerical results."},
        {"role": "user", "content": "CURRENT PLAN: validate, implement, then compile."},
        {"role": "assistant", "content": old_transcript},
        {"role": "tool", "tool_call_id": "orphan-call", "content": "orphan result"},
        {
            "role": "assistant",
            "content": "I will inspect the result file.",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"RESULTS.md"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": "verified output"},
        {"role": "user", "content": "Continue with the latest validation."},
    ]
    usable = max(8192, client.config.context_window - client.config.max_output_tokens - 8192)
    assert message_tokens(messages) >= int(usable * 0.75)

    compacted = await ContextManager().compact_if_needed(
        messages, client, "memory-wf", "comp-code"
    )

    assert compacted[0]["role"] == "system"
    assert any("CURRENT PLAN" in str(message.get("content")) for message in compacted)
    assert any("latest validation" in str(message.get("content")) for message in compacted)
    assert not any(message.get("tool_call_id") == "orphan-call" for message in compacted)
    assert message_tokens(compacted) <= int(usable * 0.55)
    _assert_no_orphan_tool_messages(compacted)
    tool_request = next(index for index, item in enumerate(compacted) if item.get("tool_calls"))
    assert compacted[tool_request + 1]["tool_call_id"] == "call-1"
    assert client.requests

    snapshot = db.one(
        "SELECT source_refs,facts,summary FROM memory_snapshots WHERE workflow_id=?",
        ("memory-wf",),
    )
    assert snapshot is not None
    source_refs = json.loads(snapshot["source_refs"])
    facts = json.loads(snapshot["facts"])
    assert source_refs and isinstance(source_refs[0], dict)
    assert any(
        fact["kind"] == "numeric_fact"
        and fact["authoritative"] is True
        and "figures/all_results.json:12" in fact["source_refs"]
        for fact in facts
    )
    assert any(fact["kind"] == "citation" for fact in facts)
    assert any(fact["kind"] == "unresolved" and fact["status"] == "open" for fact in facts)
    assert "source_ref" in snapshot["summary"]


def test_large_csv_is_profiled_read_only_instead_of_fulltext_indexed(tmp_path: Path) -> None:
    _workflow(tmp_path)
    dataset = tmp_path / "user_data" / "large.csv"
    dataset.parent.mkdir(parents=True)
    lines = ["group,value,note"]
    for index in range(6_001):
        note = "" if index % 997 == 0 else f"row-{index}"
        lines.append(f"{index % 3},{index * 0.5},{note}")
    dataset.write_text("\n".join(lines), encoding="utf-8")
    before = hashlib.sha256(dataset.read_bytes()).hexdigest()

    indexed = ContextManager().index_workspace("memory-wf", tmp_path)

    after = hashlib.sha256(dataset.read_bytes()).hexdigest()
    assert before == after
    assert indexed == 1
    row = db.one(
        "SELECT source_ref,content FROM memory_fts WHERE workflow_id=? AND scope='artifact'",
        ("memory-wf",),
    )
    assert row is not None
    profile = json.loads(row["content"])
    assert row["source_ref"] == "user_data/large.csv#dataset-profile"
    assert profile["kind"] == "dataset_profile"
    assert profile["content_indexed"] is False
    assert profile["read_only"] is True
    assert profile["rows"] == 6_001
    assert profile["column_count"] == 3
    assert next(column for column in profile["columns"] if column["name"] == "note")["missing"] > 0
    assert profile["sampling"]["method"] == "head"
    assert len(row["content"]) < dataset.stat().st_size


def test_over_two_megabyte_text_gets_traceable_profile_without_tail_content(tmp_path: Path) -> None:
    _workflow(tmp_path)
    document = tmp_path / "RESULTS.md"
    marker = "UNIQUE_TAIL_MUST_NOT_ENTER_FTS"
    document.write_text("A" * (2_010_000) + marker, encoding="utf-8")
    before = hashlib.sha256(document.read_bytes()).hexdigest()

    assert ContextManager().index_workspace("memory-wf", tmp_path) == 1

    assert hashlib.sha256(document.read_bytes()).hexdigest() == before
    row = db.one(
        "SELECT source_ref,content FROM memory_fts WHERE workflow_id=? AND scope='artifact'",
        ("memory-wf",),
    )
    assert row is not None
    profile = json.loads(row["content"])
    assert row["source_ref"] == "RESULTS.md#text-profile"
    assert profile["kind"] == "large_text_profile"
    assert profile["bytes"] > 2_000_000
    assert profile["content_indexed"] is False
    assert marker not in row["content"]


def test_retrieve_includes_persistent_summary_snapshots(tmp_path: Path) -> None:
    _workflow(tmp_path)
    db.execute(
        "INSERT INTO memory_fts(workflow_id,scope,content,source_ref) VALUES(?,?,?,?)",
        (
            "memory-wf",
            "summary",
            "Persistent decision: use lexicographic optimization.",
            "memory_snapshot:test",
        ),
    )

    recalled = ContextManager().retrieve("memory-wf", "lexicographic optimization")

    assert "memory_snapshot:test" in recalled
    assert "Persistent decision" in recalled
