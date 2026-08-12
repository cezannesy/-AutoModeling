from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from amodeling.database import Database, LATEST_SCHEMA_VERSION
from amodeling.database import db
from amodeling.schemas import ConnectionProfileCreate
from amodeling.schemas import WorkflowCreate
from amodeling.services.llm import LLMConfig
from amodeling.services.provider_runtime import (
    CLAUDE_DEFAULT_CONTEXT_WINDOW,
    OPENAI_DEFAULT_CONTEXT_WINDOW,
    ContextWindowPolicy,
    context_limit_from_error,
    default_context_window,
)
from amodeling.services.skill_catalog import compile_catalog, compiled_skill
from amodeling.services.sdk_runtime import (
    _agent_host_entry,
    _mcp_server_spec,
    _ensure_session,
    _record_event,
    _successful_tool_completion,
    _recoverable_terminal_stream_disconnect,
    _is_sdk_inactivity_stall,
    _READ_ONLY_CONTINUATION_TOOLS,
    _HEAVY_READ_CONTINUATION_TOOLS,
    _FAST_CONTINUATION_TOOLS,
    agent_host,
    run_sdk_turn,
    sdk_provider_base_url,
    run_sdk_skill,
    _is_transient_review_error,
    _review_retry_delay,
    REVIEW_TRANSIENT_MAX_ATTEMPTS,
    REVIEW_TRANSIENT_MIN_RETRY_SECONDS,
    ROOT_TRANSIENT_MAX_ATTEMPTS,
    _parse_review,
    _root_prompt,
    _persist_review_markdown,
    _store_review_issues,
    AgentHostClient,
    sync_subagent_definitions,
)
from amodeling.services.workflow_engine import engine
from amodeling.skills import load_skill_manifest


def test_provider_group_context_defaults_and_budget() -> None:
    assert default_context_window("openai") == OPENAI_DEFAULT_CONTEXT_WINDOW == 270_000
    assert default_context_window("claude") == CLAUDE_DEFAULT_CONTEXT_WINDOW == 1_000_000
    policy = ContextWindowPolicy(
        provider_group="openai",
        configured_window=270_000,
        source="group_default",
        max_output_tokens=16_384,
    )
    assert policy.usable_input_tokens == 229_040
    assert policy.compact_at_tokens == int(229_040 * 0.75)
    assert policy.compact_to_tokens == int(229_040 * 0.50)
    assert context_limit_from_error("maximum context length is 131072 tokens") == 131_072
    assert context_limit_from_error("too many tokens") is None


def test_connection_schema_uses_group_default_when_window_omitted() -> None:
    openai = ConnectionProfileCreate(
        provider_group="openai", name="OpenAI", base_url="https://example.com/v1",
        api_key="x", default_model="gpt-test",
    )
    claude = ConnectionProfileCreate(
        provider_group="claude", name="Claude", base_url="https://example.com/v1",
        api_key="x", default_model="claude-test",
    )
    assert openai.context_window is None
    assert claude.context_window is None
    assert openai.context_window_source == claude.context_window_source == "group_default"


def test_v10_schema_contains_runtime_session_and_unified_recovery(tmp_path: Path) -> None:
    database = Database(tmp_path / "runtime.db")
    database.initialize()
    assert database.schema_version() == LATEST_SCHEMA_VERSION == 11
    tables = {
        row["name"] for row in database.all("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "agent_sessions", "agent_session_turns", "runtime_events",
        "runtime_capability_snapshots", "subagent_definitions", "subagent_runs",
        "subagent_result_cache",
    } <= tables
    assert database.one("SELECT value FROM settings WHERE key='sdk_runtime_v1'") == {
        "value": "true"
    }
    columns = {row["name"] for row in database.all("PRAGMA table_info(step_runs)")}
    assert {"pause_pending", "last_safe_event_id", "pending_action", "overlay_id"} <= columns


def test_skills_define_fixed_subagents_and_compile_for_both_runtimes(tmp_path: Path) -> None:
    code = load_skill_manifest("comp-code")
    assert [item.id for item in code.subagents] == ["code_reviewer", "numerical_reviewer"]
    assert all(item.read_only for item in code.subagents)
    codex = compiled_skill("comp-code", "openai")
    claude = compiled_skill("comp-code", "claude")
    assert [item["id"] for item in codex["subagents"]] == [item["id"] for item in claude["subagents"]]
    assert {item["runtime_kind"] for item in codex["subagents"]} == {"codex_declared_thread"}
    assert {item["runtime_kind"] for item in claude["subagents"]} == {"claude_native_subagent"}
    assert {item["event_origin"] for item in codex["subagents"]} == {"mas_runtime"}
    assert {item["event_origin"] for item in claude["subagents"]} == {"sdk_native"}
    catalog = compile_catalog(tmp_path / "catalog")
    assert len(catalog["catalog_id"]) == 64
    assert json.loads((tmp_path / "catalog" / "openai" / "comp-code.json").read_text("utf-8"))["id"] == "comp-code"
    assert not (tmp_path / "catalog" / "openai" / "PROVENANCE.json").exists()
    assert {item["id"] for item in catalog["providers"]["openai"]} == {
        path.stem for path in Path("apps/api/amodeling/skills").glob("*.md")
        if path.read_text(encoding="utf-8").startswith("---\n")
    }


def test_paper_skills_keep_all_four_reviewers() -> None:
    expected = {
        "scientific_reviewer", "citation_reviewer", "competition_reviewer", "layout_reviewer"
    }
    for skill in ("comp-paper-zh", "comp-paper-en", "comp-paper-zh-docx", "comp-paper-en-docx"):
        assert {item.id for item in load_skill_manifest(skill).subagents} == expected


def test_source_agent_host_and_probe_entries_are_built() -> None:
    entry = _agent_host_entry()
    assert entry.is_file()
    assert entry.with_name("probe-mcp.js").is_file()


def test_formal_mcp_bootstrap_does_not_depend_on_pythonpath(tmp_path: Path) -> None:
    spec = _mcp_server_spec(
        tmp_path, "comp-prob-analysis", ["PROBLEM_ANALYSIS.md"],
        "workflow-test", "step-run-test",
    )
    assert spec["args"][:1] == ["-c"]
    assert "sys.path.insert" in spec["args"][1]
    assert "amodeling.services.mcp_stdio" in spec["args"][1]
    assert "PYTHONPATH" not in spec["env"]


def test_sdk_probe_rejects_failed_mcp_completion_event() -> None:
    failed = {
        "type": "tool_completed",
        "payload": {
            "item": {
                "type": "mcp_tool_call", "tool": "mas_probe_echo",
                "status": "failed", "error": {"message": "user cancelled MCP tool call"},
            }
        },
    }
    completed = {
        "type": "tool_completed",
        "payload": {
            "item": {
                "type": "mcp_tool_call", "tool": "mas_probe_echo",
                "status": "completed", "error": None,
            }
        },
    }
    assert _successful_tool_completion(failed, "mas_probe_echo") is False
    assert _successful_tool_completion(completed, "mas_probe_echo") is True


def test_only_terminal_responses_stream_disconnect_is_recoverable() -> None:
    assert _recoverable_terminal_stream_disconnect(
        "Reconnecting... 1/5 (stream disconnected before completion: "
        "stream closed before response.completed)"
    ) is True
    assert _recoverable_terminal_stream_disconnect("connection reset before any response") is False
    assert _recoverable_terminal_stream_disconnect("MCP tool write_file failed") is False


def test_inactivity_stall_is_recognized_separately_from_stream_eof() -> None:
    # A stall (gateway silent for the whole inactivity window) is a distinct
    # signal from a terminal-frame EOF. Both are gated by output existence +
    # tool persistence at the call sites, so recognizing a stall here only lets
    # a genuinely-complete candidate escape the "done but no final token"
    # deadlock; it is never success on its own.
    assert _is_sdk_inactivity_stall("SDK runtime stalled: no event for 300s (no diagnostics)") is True
    assert _is_sdk_inactivity_stall("stream disconnected before completion") is False
    assert _is_sdk_inactivity_stall("MCP tool write_file failed") is False
    # The root turn keeps retrying a transient stall (no fail-fast wall-clock
    # cut-off); recovery only short-circuits when the candidate is already
    # complete, so a genuinely-done turn commits instead of looping.
    assert ROOT_TRANSIENT_MAX_ATTEMPTS == 30


def test_watchdog_never_time_limits_a_running_tool() -> None:
    from amodeling.services.sdk_runtime import (
        _watchdog_wait_seconds, MAX_SYNC_TOOL_SECONDS,
        READ_TOOL_CONTINUATION_TIMEOUT_SECONDS,
    )
    inactivity = 300.0  # managed default
    # A tool actively executing must get a ceiling ABOVE its own hard cap
    # (run_python = 600s), never the 300s model-inactivity window — otherwise a
    # legitimate long computation is killed mid-run as a false stall.
    run_wait, reason = _watchdog_wait_seconds("run_python", None, inactivity)
    assert run_wait >= 600  # covers run_python's 600s cap
    assert run_wait == max(inactivity, MAX_SYNC_TOOL_SECONDS)
    assert "run_python" in reason
    # A just-completed cheap read still uses the fast 30s continuation window.
    read_wait, _ = _watchdog_wait_seconds(None, "read_file", inactivity)
    assert read_wait == READ_TOOL_CONTINUATION_TIMEOUT_SECONDS
    # Plain model thinking uses the full inactivity window.
    idle_wait, _ = _watchdog_wait_seconds(None, None, inactivity)
    assert idle_wait == inactivity
    # An in-flight tool takes precedence over a stale read marker.
    both_wait, _ = _watchdog_wait_seconds("run_python", "read_file", inactivity)
    assert both_wait >= 600


def test_heavy_image_reads_bypass_the_fast_continuation_timeout() -> None:
    # A render_document_page/ocr_document_page result is a large vision payload;
    # the model's first continuation event legitimately takes ~2min on a big
    # context (observed 117s in a real managed run). The 30s fast-continuation
    # watchdog must NOT apply to them (it misfired and forced a wasteful resume),
    # yet they must remain in the recoverable read set for a genuine loss.
    assert _HEAVY_READ_CONTINUATION_TOOLS <= _READ_ONLY_CONTINUATION_TOOLS
    assert _FAST_CONTINUATION_TOOLS.isdisjoint(_HEAVY_READ_CONTINUATION_TOOLS)
    assert "render_document_page" not in _FAST_CONTINUATION_TOOLS
    assert "ocr_document_page" not in _FAST_CONTINUATION_TOOLS
    # Cheap text reads keep the fast watchdog.
    assert "read_file" in _FAST_CONTINUATION_TOOLS
    assert "read_document" in _FAST_CONTINUATION_TOOLS
    # Heavy reads are still resumable when the continuation is truly lost.
    assert "render_document_page" in _READ_ONLY_CONTINUATION_TOOLS


def test_review_gateway_transients_are_classified_without_hiding_policy_errors() -> None:
    assert _is_transient_review_error(
        'unexpected status 502 Bad Gateway: {"type":"upstream_error"}'
    ) is True
    assert _is_transient_review_error("stream disconnected before response.completed") is True
    assert _is_transient_review_error("MCP tool read_file_section failed") is False
    assert _is_transient_review_error("stage permission denied") is False


def test_review_gateway_uses_thirty_bounded_jittered_attempts(monkeypatch) -> None:
    assert REVIEW_TRANSIENT_MAX_ATTEMPTS == 30
    assert ROOT_TRANSIENT_MAX_ATTEMPTS == 30
    assert REVIEW_TRANSIENT_MIN_RETRY_SECONDS >= 30
    monkeypatch.setattr("amodeling.services.sdk_runtime.random.uniform", lambda _low, high: high)
    assert _review_retry_delay(0) == pytest.approx(1.25)
    assert _review_retry_delay(5) == pytest.approx(33.0)
    assert _review_retry_delay(29) == pytest.approx(33.0)


@pytest.mark.asyncio
async def test_parallel_reviewers_start_exactly_one_agent_host(monkeypatch) -> None:
    class EmptyReader:
        async def readline(self):
            return b""

    class FakeProcess:
        returncode = None
        stdout = EmptyReader()
        stderr = EmptyReader()
        stdin = object()

    starts = 0

    async def fake_spawn(*_args, **_kwargs):
        nonlocal starts
        starts += 1
        await asyncio.sleep(0)
        return FakeProcess()

    monkeypatch.setattr("amodeling.services.sdk_runtime._agent_host_entry", lambda: Path(__file__))
    monkeypatch.setattr("amodeling.services.sdk_runtime.asyncio.create_subprocess_exec", fake_spawn)
    client = AgentHostClient()
    await asyncio.gather(client._ensure_process(), client._ensure_process())
    await asyncio.sleep(0)
    assert starts == 1


def test_review_markdown_contract_is_parsed_locally() -> None:
    result = _parse_review(
        """# MAS Review
## Summary
One blocking issue.
## Issues
### Issue P1
- Category: units
- File: PROBLEM_ANALYSIS.md
- Evidence: Revenue mixes yuan and ten-thousand yuan.
- Suggestion: Normalize the unit and recheck derived values.
"""
    )
    assert result is not None
    assert result["summary"] == "One blocking issue."
    assert result["issues"] == [{
        "severity": "P1", "category": "units", "file_path": "PROBLEM_ANALYSIS.md",
        "evidence": "Revenue mixes yuan and ten-thousand yuan.",
        "suggestion": "Normalize the unit and recheck derived values.",
    }]


def test_review_markdown_none_and_invalid_are_distinct() -> None:
    empty = _parse_review("# MAS Review\n## Summary\nPassed.\n## Issues\nNone")
    assert empty is not None and empty["issues"] == []
    assert _parse_review("Looks fine to me.") is None


def test_record_event_skips_claude_partial_stream_frames_but_keeps_real_events(monkeypatch) -> None:
    # F1: Claude's includePartialMessages emits thousands of per-token `stream_event`
    # partials per turn. They must NOT be persisted (DB/UI flood) — but every real
    # event (session_started, the final assistant message, tool events, codex's
    # agent_message assistant_delta) MUST still be recorded. The heartbeat watchdog
    # is upstream in agent_host.request, so skipping persistence here is safe.
    import amodeling.services.sdk_runtime as sr

    calls: list[str] = []
    monkeypatch.setattr(sr.db, "execute", lambda *a, **k: calls.append("execute"))
    monkeypatch.setattr(sr.db, "append_event", lambda *a, **k: calls.append("append_event"))
    monkeypatch.setattr(sr.db, "one", lambda *a, **k: {"step_run_id": "sr1"})

    # Claude per-token partial -> skipped (zero DB writes)
    calls.clear()
    _record_event("wf", "sess", "turn", {
        "type": "assistant_delta", "origin": "sdk_native", "providerGroup": "claude",
        "payload": {"type": "stream_event", "event": {"delta": {"thinking": "x", "type": "thinking_delta"}}},
    })
    assert calls == [], f"partial stream_event must not be persisted, got {calls}"

    # Claude system/thinking_tokens ping -> skipped (second flood source)
    calls.clear()
    _record_event("wf", "sess", "turn", {
        "type": "runtime_event", "origin": "sdk_native", "providerGroup": "claude",
        "payload": {"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 12},
    })
    assert calls == [], f"thinking_tokens must not be persisted, got {calls}"

    # api_retry (503) is low-frequency + important -> MUST still be recorded
    calls.clear()
    _record_event("wf", "sess", "turn", {
        "type": "api_retry", "origin": "sdk_native", "providerGroup": "claude",
        "payload": {"type": "system", "subtype": "api_retry", "error_status": 503, "attempt": 1},
    })
    assert "execute" in calls, "api_retry must be persisted so 503s stay visible"

    # Claude FINAL assistant message -> recorded
    calls.clear()
    _record_event("wf", "sess", "turn", {
        "type": "assistant_delta", "origin": "sdk_native", "providerGroup": "claude", "sessionId": "sdk1",
        "payload": {"type": "assistant", "message": {"content": [{"type": "text", "text": "final"}]}},
    })
    assert "execute" in calls and "append_event" in calls

    # Codex agent_message assistant_delta -> recorded (codex NEVER emits stream_event)
    calls.clear()
    _record_event("wf", "sess", "turn", {
        "type": "assistant_delta", "origin": "mas_runtime", "providerGroup": "openai",
        "payload": {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
    })
    assert "execute" in calls and "append_event" in calls

    # session_started / tool events -> recorded
    for pl in ({"type": "system", "subtype": "init"}, {"type": "assistant"}):
        calls.clear()
        _record_event("wf", "sess", "turn", {"type": "session_started", "origin": "sdk_native", "payload": pl})
        assert "execute" in calls


def test_review_markdown_tolerates_a_duplicated_block() -> None:
    # Regression: Claude emitted the final text twice (terminal assistant message
    # + result), so a reviewer's whole "# MAS Review … ## Issues None" block was
    # concatenated with itself. The greedy Issues capture then swallowed the second
    # copy, failing both the None fast-path and the ### Issue parse -> _parse_review
    # returned None -> sdk_post_gate_review hard-crashed the workflow. Parsing the
    # first block must still succeed.
    one = "# MAS Review\n## Summary\n数据审计通过，未捏造数据。\n## Issues\nNone"
    doubled_none = _parse_review(one + "\n" + one)
    assert doubled_none is not None and doubled_none["issues"] == []

    issue = (
        "# MAS Review\n## Summary\nProblem missing.\n## Issues\n"
        "### Issue P0\n- Category: 题意缺失\n- File: PROBLEM_ANALYSIS.md\n"
        "- Evidence: line 3 BLOCKED\n- Suggestion: re-provision inputs"
    )
    doubled_issue = _parse_review(issue + "\n" + issue)
    assert doubled_issue is not None and len(doubled_issue["issues"]) == 1
    assert doubled_issue["issues"][0]["severity"] == "P0"


def test_review_markdown_is_journaled_as_real_md() -> None:
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="review journal"))
    relative = _persist_review_markdown(
        workflow["id"], "steprun_test", "problem_reviewer", "subrun_test",
        "# MAS Review\n## Summary\nPassed.\n## Issues\nNone",
    )
    target = Path(workflow["workspace_dir"]) / relative
    assert relative == ".mas/reviews/steprun_test/problem_reviewer.subrun_test.md"
    assert target.read_text(encoding="utf-8").endswith("## Issues\nNone\n")


def test_review_issues_are_persisted_with_matching_sql_columns() -> None:
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="review issues"))
    _store_review_issues(
        workflow["id"],
        {
            "issues": [
                {
                    "severity": "P1", "category": "numerical",
                    "file_path": "figures/all_results.json",
                    "evidence": "metric is missing", "suggestion": "add the metric",
                },
                {
                    "severity": "P2", "category": "implementation",
                    "file_path": "code/main.py",
                    "evidence": "branch is untested", "suggestion": "add a test",
                },
            ]
        },
        "subrun_test",
    )
    rows = db.all(
        "SELECT category,severity,status,file_path,evidence,suggestion "
        "FROM quality_issues WHERE workflow_id=? ORDER BY rowid",
        (workflow["id"],),
    )
    assert rows == [
        {
            "category": "numerical", "severity": "P1", "status": "open",
            "file_path": "figures/all_results.json", "evidence": "metric is missing",
            "suggestion": "add the metric",
        },
        {
            "category": "implementation", "severity": "P2", "status": "open",
            "file_path": "code/main.py", "evidence": "branch is untested",
            "suggestion": "add a test",
        },
    ]


def test_subagent_definition_id_is_scoped_to_skill_version(monkeypatch) -> None:
    original = load_skill_manifest("comp-modeling")
    sync_subagent_definitions("comp-modeling")
    first = db.one(
        "SELECT id FROM subagent_definitions WHERE skill_name=? AND skill_version=? AND role=?",
        ("comp-modeling", original.version, "assumption_reviewer"),
    )
    newer = type(original)(
        **{**original.__dict__, "version": "999.0.0"}
    )
    monkeypatch.setattr("amodeling.services.sdk_runtime.load_skill_manifest", lambda _name: newer)
    sync_subagent_definitions("comp-modeling")
    second = db.one(
        "SELECT id FROM subagent_definitions WHERE skill_name=? AND skill_version=? AND role=?",
        ("comp-modeling", "999.0.0", "assumption_reviewer"),
    )
    assert first and second and first["id"] != second["id"]


@pytest.mark.asyncio
async def test_semantic_safe_point_reuses_candidate_without_root_turn(monkeypatch) -> None:
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="safe candidate"))
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    step = workflow["steps"][0]
    step_run = db.create_step_run(
        workflow_run["id"], step["skill_name"], workflow_step_id=step["id"],
        status="interrupted", overlay_dir=str(Path(workflow["workspace_dir"]) / ".mas" / "overlays" / "safe"),
    )
    view = Path(step_run["overlay_dir"]) / "view"
    view.mkdir(parents=True)
    (view / "PROBLEM_ANALYSIS.md").write_text("有效候选\n", encoding="utf-8")
    db.execute(
        "UPDATE step_runs SET last_safe_point='semantic_quality' WHERE id=?",
        (step_run["id"],),
    )
    runtime_step = {
        **step, "run_id": step_run["id"], "workflow_run_id": workflow_run["id"],
    }
    runtime_workflow = {**workflow, "workspace_dir": str(view)}

    async def forbidden_turn(*args, **kwargs):
        raise AssertionError("validated candidate must not start another root turn")

    monkeypatch.setattr("amodeling.services.sdk_runtime.run_sdk_turn", forbidden_turn)
    await run_sdk_skill(runtime_workflow, runtime_step)
    event = db.one(
        "SELECT event_type FROM event_log WHERE workflow_id=? ORDER BY id DESC LIMIT 1",
        (workflow["id"],),
    )
    assert event and event["event_type"] == "validated_candidate_reused"


@pytest.mark.asyncio
async def test_checkpoint_revision_forces_root_turn_and_is_injected(monkeypatch) -> None:
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="feedback resume"))
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    step = workflow["steps"][0]
    step_run = db.create_step_run(
        workflow_run["id"], step["skill_name"], workflow_step_id=step["id"],
        status="interrupted", overlay_dir=str(Path(workflow["workspace_dir"]) / ".mas" / "overlays" / "feedback"),
    )
    view = Path(step_run["overlay_dir"]) / "view"
    view.mkdir(parents=True)
    (view / "PROBLEM_ANALYSIS.md").write_text("old candidate\n", encoding="utf-8")
    db.execute("UPDATE step_runs SET last_safe_point='semantic_quality' WHERE id=?", (step_run["id"],))
    revision = db.create_step_revision(
        workflow["id"], step["skill_name"], action="revise",
        feedback="必须比较三个候选模型并说明选择依据",
    )
    db.add_checkpoint_feedback(revision["id"], revision["feedback"])
    runtime_step = {**step, "run_id": step_run["id"], "workflow_run_id": workflow_run["id"]}
    runtime_workflow = {**workflow, "workspace_dir": str(view)}
    prompts: list[str] = []

    async def root_turn(_workflow, _step, prompt, **_kwargs):
        prompts.append(prompt)
        return {"text": "done", "session": {"id": "session-test"}}

    async def no_review(*_args, **_kwargs):
        return []

    monkeypatch.setattr(
        "amodeling.services.sdk_runtime.resolve_llm_config",
        lambda *_args, **_kwargs: LLMConfig(
            base_url="https://example.com/v1", api_key="test", model="gpt-test",
            custom_headers={}, provider_group="openai",
        ),
    )
    monkeypatch.setattr("amodeling.services.sdk_runtime._run_root_turn_with_reconnect", root_turn)
    monkeypatch.setattr("amodeling.services.sdk_runtime.run_subagent_phase", no_review)
    await run_sdk_skill(runtime_workflow, runtime_step)
    assert prompts
    assert revision["id"] in prompts[0]
    assert revision["feedback"] in prompts[0]
    assert f".mas/revisions/{revision['id']}.json" in prompts[0]


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("https://gateway.example/v1/chat/completions", "https://gateway.example/v1"),
        ("https://gateway.example/v1/responses", "https://gateway.example/v1"),
        ("https://gateway.example/v1", "https://gateway.example/v1"),
        ("https://gateway.example", "https://gateway.example/v1"),
        ("https://gateway.example/proxy/v1/chat/completions", "https://gateway.example/proxy/v1"),
    ],
)
def test_codex_sdk_receives_provider_base_instead_of_concrete_endpoint(
    endpoint: str, expected: str,
) -> None:
    config = LLMConfig(
        base_url=endpoint, api_key="test", model="gpt-test", custom_headers={},
        provider_group="openai",
    )
    assert sdk_provider_base_url(config) == expected


def test_claude_sdk_base_url_is_not_rewritten() -> None:
    config = LLMConfig(
        base_url="https://gateway.example/anthropic", api_key="test",
        model="claude-test", custom_headers={}, provider_group="claude",
    )
    assert sdk_provider_base_url(config) == "https://gateway.example/anthropic"


def test_all_model_authored_workflow_skills_declare_fixed_reviewers() -> None:
    for skill in (
        "comp-prob-analysis", "comp-stats-topic", "comp-modeling", "comp-code",
        "paper-figure", "paper-figure-html", "paper-figure-drawio",
        "comp-paper-zh", "comp-paper-en", "comp-paper-zh-docx", "comp-paper-en-docx",
        "auto-paper-improvement-loop",
    ):
        assert load_skill_manifest(skill).subagents, skill


def test_reviewers_have_evidence_access_but_no_mutating_or_execution_tools() -> None:
    """Reviewers must be able to inspect evidence without bypassing root ownership."""
    visual_roles = {"visual_reviewer", "diagram_reviewer", "layout_reviewer"}
    banned = {
        "write_file", "replace_text", "apply_patch_batch", "run_python",
        "start_python_job", "poll_python_job", "read_job_log", "stop_python_job",
        "scratch_python", "render_html_pdf", "render_drawio_pdf",
    }
    for path in Path("apps/api/amodeling/skills").glob("*.md"):
        if not path.read_text(encoding="utf-8").startswith("---\n"):
            continue
        manifest = load_skill_manifest(path.stem)
        for reviewer in manifest.subagents:
            tools = set(reviewer.allowed_tools)
            assert reviewer.read_only, f"{path.stem}/{reviewer.id}"
            assert not tools & banned, f"{path.stem}/{reviewer.id}: {tools & banned}"
            assert {"list_files", "artifact_summary"} <= tools, (
                f"{path.stem}/{reviewer.id} cannot discover candidate evidence"
            )
            if reviewer.id in visual_roles:
                assert {"read_document", "render_document_page"} <= tools, (
                    f"{path.stem}/{reviewer.id} cannot visually inspect artifacts"
                )


@pytest.mark.asyncio
async def test_invalid_native_session_rebuilds_once_from_local_events(monkeypatch) -> None:
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="native resume"))
    db.execute("UPDATE workflows SET status='running' WHERE id=?", (workflow["id"],))
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    step = workflow["steps"][0]
    step_run = db.create_step_run(
        workflow_run["id"], step["skill_name"], workflow_step_id=step["id"], status="running"
    )
    runtime_step = {**step, "run_id": step_run["id"], "workflow_run_id": workflow_run["id"]}
    config = LLMConfig(
        base_url="https://example.test/v1/responses", api_key="test", model="gpt-test",
        custom_headers={}, provider_group="openai", connection_id="test",
    )
    session = _ensure_session(workflow, runtime_step, "problem_analyst", True, config)
    db.execute("UPDATE agent_sessions SET sdk_session_id='expired-native-id' WHERE id=?", (session["id"],))
    calls: list[str | None] = []

    async def capabilities():
        return {"openai": {"mcp": True, "version": "test"}}

    async def request(payload):
        calls.append(payload.get("sessionId"))
        if len(calls) == 1:
            yield {"type": "turn_failed", "origin": "sdk_native", "payload": {"message": "session not found"}}
            return
        yield {"type": "session_started", "origin": "sdk_native", "sessionId": "rebuilt-native-id", "payload": {}}
        yield {"type": "turn_completed", "origin": "sdk_native", "payload": {"result": "continued"}}

    monkeypatch.setattr(
        "amodeling.services.sdk_runtime.resolve_llm_config",
        lambda *_args, **_kwargs: config,
    )
    monkeypatch.setattr(agent_host, "capabilities", capabilities)
    monkeypatch.setattr(agent_host, "request", request)

    result = await run_sdk_turn(
        workflow, runtime_step, "continue", role="problem_analyst", is_root=True
    )

    assert calls == ["expired-native-id", None]
    assert result["text"] == "continued"
    current = db.one("SELECT sdk_session_id,resume_count FROM agent_sessions WHERE id=?", (session["id"],))
    assert current == {"sdk_session_id": "rebuilt-native-id", "resume_count": 1}
    assert db.one(
        "SELECT COUNT(*) AS count FROM event_log WHERE workflow_id=? AND event_type='session_rebuilt_from_local_events'",
        (workflow["id"],),
    )["count"] == 1


@pytest.mark.asyncio
async def test_claude_root_cannot_freely_start_fixed_subagents(monkeypatch) -> None:
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="fixed scheduler"))
    db.execute(
        "UPDATE workflows SET provider_group='claude',agent_runtime='claude_sdk',status='running' WHERE id=?",
        (workflow["id"],),
    )
    workflow = {**workflow, "provider_group": "claude", "agent_runtime": "claude_sdk"}
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    step = workflow["steps"][0]
    step_run = db.create_step_run(
        workflow_run["id"], step["skill_name"], workflow_step_id=step["id"], status="running"
    )
    runtime_step = {**step, "run_id": step_run["id"], "workflow_run_id": workflow_run["id"]}
    config = LLMConfig(
        base_url="https://example.test", api_key="test", model="claude-test",
        custom_headers={}, provider_group="claude", connection_id="test",
    )
    payloads: list[dict] = []

    async def capabilities():
        return {"claude": {"mcp": True, "version": "test"}}

    async def request(payload):
        payloads.append(payload)
        yield {"type": "session_started", "origin": "sdk_native", "sessionId": f"native-{len(payloads)}", "payload": {}}
        yield {"type": "turn_completed", "origin": "sdk_native", "payload": {"result": "{\"summary\":\"ok\",\"issues\":[]}"}}

    monkeypatch.setattr(
        "amodeling.services.sdk_runtime.resolve_llm_config",
        lambda *_args, **_kwargs: config,
    )
    monkeypatch.setattr(agent_host, "capabilities", capabilities)
    monkeypatch.setattr(agent_host, "request", request)

    await run_sdk_turn(workflow, runtime_step, "root", role="problem_analyst", is_root=True)
    reviewer = load_skill_manifest(step["skill_name"]).subagents[0]
    await run_sdk_turn(
        workflow, runtime_step, "review", role=reviewer.id, is_root=False,
        definition=reviewer,
    )

    assert payloads[0]["subagents"] == []
    assert "agentDefinition" not in payloads[0]
    assert "outputSchema" not in payloads[0]
    assert payloads[1]["subagents"] == []
    assert payloads[1]["agentDefinition"]["id"] == reviewer.id
    assert "outputSchema" not in payloads[1]
    assert "outputSchema" not in payloads[1]["agentDefinition"]


def _turn_failed_scenario(monkeypatch, provider_group: str, template_group: str | None):
    """Drive one fresh-session turn that fails with an EMPTY-message result frame.

    The frame also carries a Claude-shaped subtype/api_error_status plus prior
    assistant text.  Returns the RuntimeError text that run_sdk_turn raised so a
    test can assert exactly which fields leaked into the surfaced error.
    """
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title=f"turnfail-{provider_group}"))
    if template_group:
        db.execute(
            "UPDATE workflows SET provider_group=?,status='running' WHERE id=?",
            (template_group, workflow["id"]),
        )
        workflow = {**workflow, "provider_group": template_group}
    else:
        db.execute("UPDATE workflows SET status='running' WHERE id=?", (workflow["id"],))
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    step = workflow["steps"][0]
    step_run = db.create_step_run(
        workflow_run["id"], step["skill_name"], workflow_step_id=step["id"], status="running"
    )
    runtime_step = {**step, "run_id": step_run["id"], "workflow_run_id": workflow_run["id"]}
    config = LLMConfig(
        base_url="https://example.test", api_key="test", model="m-test",
        custom_headers={}, provider_group=provider_group, connection_id="test",
    )

    async def capabilities():
        return {provider_group: {"mcp": True, "version": "test"}}

    async def request(payload):
        # Prior assistant text, then a terminal result frame with NO `message`
        # (the exact shape a relay produces on a mid-turn failure).
        yield {"type": "assistant_delta", "origin": "sdk_native",
               "payload": {"message": {"content": [{"type": "text", "text": "SECRET-ASSISTANT-TEXT"}]}}}
        yield {"type": "turn_failed", "origin": "sdk_native",
               "payload": {"subtype": "error_during_execution", "api_error_status": 418, "message": ""}}

    monkeypatch.setattr(
        "amodeling.services.sdk_runtime.resolve_llm_config",
        lambda *_args, **_kwargs: config,
    )
    monkeypatch.setattr(agent_host, "capabilities", capabilities)
    monkeypatch.setattr(agent_host, "request", request)

    with pytest.raises(RuntimeError) as excinfo:
        asyncio.get_event_loop().run_until_complete(
            run_sdk_turn(workflow, runtime_step, "go", role="problem_analyst", is_root=True)
        )
    return str(excinfo.value)


def test_codex_turn_failed_never_gets_claude_error_fallback(monkeypatch) -> None:
    # Constraint: fixing the Claude path must NOT change the codex path. A codex
    # result with an empty message must stay the long-standing generic string and
    # must NOT leak assistant text or Claude-only subtype/api_error_status fields.
    message = _turn_failed_scenario(monkeypatch, provider_group="openai", template_group=None)
    assert message == "SDK turn failed"
    assert "SECRET-ASSISTANT-TEXT" not in message
    assert "error_during_execution" not in message
    assert "418" not in message


def test_claude_turn_failed_builds_rich_error_for_transient_classification(monkeypatch) -> None:
    # Claude's result frame carries no `message`; the real cause must be rebuilt
    # from subtype/api_error_status/assistant text so the transient classifier can
    # see it. 418 is deliberately non-transient so the turn raises instead of
    # entering the retry/rebuild loop, letting us inspect the surfaced string.
    message = _turn_failed_scenario(monkeypatch, provider_group="claude", template_group="claude")
    assert "error_during_execution" in message
    assert "api_error_status=418" in message
    assert "SECRET-ASSISTANT-TEXT" in message


def _unparsed_write_frame():
    # The exact shape the Claude SDK emits when a relay truncates a large tool
    # argument: a tool_use whose input is {"__unparsedToolInput": {...}}.
    return {
        "type": "tool_started", "origin": "sdk_native",
        "payload": {"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "tu_x", "name": "mcp__mas__write_file",
            "input": {"__unparsedToolInput": {"raw": '{"path": "MODELING_REPORT.md"', "len": 29}},
        }]}},
    }


@pytest.mark.asyncio
async def test_claude_unparsed_tool_loop_breaks_and_rebuilds_with_chunk_guidance(monkeypatch) -> None:
    # A wedged loop of truncated (unparseable) tool calls must break after
    # TOOL_INPUT_LOOP_MAX and rebuild ONCE from the transcript with an explicit
    # chunked-write correction, instead of spinning forever inside one turn.
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="tool loop"))
    db.execute(
        "UPDATE workflows SET provider_group='claude',agent_runtime='claude_sdk',status='running' WHERE id=?",
        (workflow["id"],),
    )
    workflow = {**workflow, "provider_group": "claude", "agent_runtime": "claude_sdk"}
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    step = workflow["steps"][0]
    step_run = db.create_step_run(
        workflow_run["id"], step["skill_name"], workflow_step_id=step["id"], status="running"
    )
    runtime_step = {**step, "run_id": step_run["id"], "workflow_run_id": workflow_run["id"]}
    config = LLMConfig(
        base_url="https://example.test", api_key="test", model="claude-test",
        custom_headers={}, provider_group="claude", connection_id="test",
    )
    session = _ensure_session(workflow, runtime_step, "modeler", True, config)
    db.execute("UPDATE agent_sessions SET sdk_session_id='wedged-native-id' WHERE id=?", (session["id"],))
    prompts: list[str] = []

    async def capabilities():
        return {"claude": {"mcp": True, "version": "test"}}

    async def request(payload):
        prompts.append(payload.get("prompt") or "")
        if len(prompts) == 1:
            # Turn 1: three consecutive unparseable tool calls -> must trip the guard.
            for _ in range(3):
                yield _unparsed_write_frame()
            yield {"type": "turn_completed", "origin": "sdk_native", "payload": {"result": "should-not-reach"}}
        else:
            # Rebuilt turn: clean completion.
            yield {"type": "session_started", "origin": "sdk_native", "sessionId": "rebuilt-id", "payload": {}}
            yield {"type": "turn_completed", "origin": "sdk_native", "payload": {"result": "done"}}

    async def no_interrupt(_sid):
        return None

    monkeypatch.setattr(
        "amodeling.services.sdk_runtime.resolve_llm_config", lambda *_a, **_k: config
    )
    monkeypatch.setattr("amodeling.services.sdk_runtime._interrupt_unresponsive_session", no_interrupt)
    monkeypatch.setattr(agent_host, "capabilities", capabilities)
    monkeypatch.setattr(agent_host, "request", request)

    result = await run_sdk_turn(workflow, runtime_step, "build the model", role="modeler", is_root=True)

    assert result["text"] == "done"
    assert len(prompts) == 2  # broke turn 1, rebuilt exactly once
    # The rebuilt prompt must carry the chunked-write correction.
    assert "small" in prompts[1] and "replace_text" in prompts[1]
    assert db.one(
        "SELECT COUNT(*) AS count FROM event_log WHERE workflow_id=? "
        "AND event_type='session_rebuilt_from_local_events'",
        (workflow["id"],),
    )["count"] == 1


@pytest.mark.asyncio
async def test_codex_unparsed_tool_frames_do_not_trigger_loop_break(monkeypatch) -> None:
    # Codex must be completely unaffected by the Claude-only loop guard: even a
    # burst of unparsed-looking tool frames completes normally with no rebuild.
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="codex noloop"))
    db.execute("UPDATE workflows SET status='running' WHERE id=?", (workflow["id"],))
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    step = workflow["steps"][0]
    step_run = db.create_step_run(
        workflow_run["id"], step["skill_name"], workflow_step_id=step["id"], status="running"
    )
    runtime_step = {**step, "run_id": step_run["id"], "workflow_run_id": workflow_run["id"]}
    config = LLMConfig(
        base_url="https://example.test/v1/responses", api_key="test", model="gpt-test",
        custom_headers={}, provider_group="openai", connection_id="test",
    )
    _ensure_session(workflow, runtime_step, "modeler", True, config)
    calls = {"n": 0}

    async def capabilities():
        return {"openai": {"mcp": True, "version": "test"}}

    async def request(payload):
        calls["n"] += 1
        for _ in range(5):
            yield _unparsed_write_frame()
        yield {"type": "turn_completed", "origin": "sdk_native", "payload": {"result": "codex-fine"}}

    monkeypatch.setattr(
        "amodeling.services.sdk_runtime.resolve_llm_config", lambda *_a, **_k: config
    )
    monkeypatch.setattr(agent_host, "capabilities", capabilities)
    monkeypatch.setattr(agent_host, "request", request)

    result = await run_sdk_turn(workflow, runtime_step, "go", role="modeler", is_root=True)

    assert result["text"] == "codex-fine"
    assert calls["n"] == 1  # no loop-break, no rebuild
    assert db.one(
        "SELECT COUNT(*) AS count FROM event_log WHERE workflow_id=? "
        "AND event_type='session_rebuilt_from_local_events'",
        (workflow["id"],),
    )["count"] == 0
