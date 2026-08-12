from __future__ import annotations

import json

import httpx
import pytest

from amodeling.services import editor_ai
from amodeling.services.llm import LLMConfig, claude_complete


def _claude_config() -> LLMConfig:
    return LLMConfig(
        model="claude-sonnet-5",
        api_key="sk-test",
        base_url="https://api.anthropic.com",
        provider_group="claude",
        custom_headers={},
        connection_id=None,
    )


@pytest.mark.asyncio
async def test_claude_complete_targets_messages_endpoint_and_shapes_openai():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"content": [{"type": "text", "text": "hello"}], "role": "assistant"})

    result = await claude_complete(
        _claude_config(),
        [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        max_output_tokens=256,
        transport=httpx.MockTransport(handler),
    )
    # Anthropic Messages endpoint + auth headers (the 405 root cause was POSTing an
    # OpenAI Chat body to the bare host).
    assert captured["url"].endswith("/v1/messages")
    assert captured["headers"].get("x-api-key") == "sk-test"
    assert captured["headers"].get("anthropic-version") == "2023-06-01"
    # system role hoisted to top-level; only user/assistant left in messages
    assert captured["body"]["system"] == "sys"
    assert all(m["role"] != "system" for m in captured["body"]["messages"])
    # OpenAI-shaped return so existing editor parsing is unchanged
    assert result["choices"][0]["message"]["content"] == "hello"


@pytest.mark.asyncio
async def test_editor_proposal_routes_claude_config_to_messages(tmp_path, monkeypatch):
    # A Claude-bound editor config must use claude_complete, NOT OpenAICompatClient
    # (which would 405 against the bare Anthropic host).
    (tmp_path / "paper").mkdir()
    target = tmp_path / "paper" / "main.tex"
    target.write_text(r"\documentclass{article}\begin{document}x\end{document}", encoding="utf-8")

    monkeypatch.setattr(editor_ai, "resolve_llm_config", lambda *a, **k: _claude_config())

    called = {"claude": False, "openai": False}

    class _Routed(Exception):
        pass

    async def fake_claude(config, messages, *, max_output_tokens=None, transport=None):
        called["claude"] = True
        # Stop right after the routing decision so the test needs no persisted
        # workflow row (the DB insert downstream is not what we're verifying here).
        raise _Routed()

    class FakeOpenAI:
        def __init__(self, config):
            called["openai"] = True

        async def complete(self, *a, **k):
            return {"choices": [{"message": {"content": "{}"}}]}

    monkeypatch.setattr(editor_ai, "claude_complete", fake_claude)
    monkeypatch.setattr(editor_ai, "OpenAICompatClient", FakeOpenAI)

    from amodeling.schemas import EditorAIRequest

    req = EditorAIRequest(path="paper/main.tex", instruction="tidy", mode="ask")
    with pytest.raises(_Routed):
        await editor_ai.create_editor_proposal("wf", tmp_path, req)
    assert called["claude"] is True
    assert called["openai"] is False


@pytest.mark.asyncio
async def test_editor_inherits_workflow_execution_revision(tmp_path, monkeypatch):
    # The editor must use the SAME provider the workflow was created with. It does
    # this by resolving against the workflow's latest execution_config_revision, so
    # a Claude workflow's editor is Claude and an OpenAI workflow's editor is OpenAI.
    from amodeling.database import db, now

    (tmp_path / "paper").mkdir()
    (tmp_path / "paper" / "main.tex").write_text("x", encoding="utf-8")

    db.execute(
        "INSERT INTO workflows(id,template,title,params,status,workspace_dir,provider_group,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        ("wf-rev", "comp_cumcm", "t", "{}", "paused", str(tmp_path), "claude", now(), now()),
    )
    cols = ("id,workflow_id,workflow_run_id,revision,connection_id,provider_group,"
            "configuration_signature,step_agent_bindings,context_window_snapshot,"
            "connection_snapshot,effective_from_event_id,created_at")
    ph = ",".join(["?"] * 12)
    db.execute(
        f"INSERT INTO execution_config_revisions({cols}) VALUES({ph})",
        ("execfg-A", "wf-rev", None, "1", None, "claude", "sigA", "{}", "{}", "{}", "0", now()),
    )
    db.execute(
        f"INSERT INTO execution_config_revisions({cols}) VALUES({ph})",
        ("execfg-B", "wf-rev", None, "2", None, "claude", "sigB", "{}", "{}", "{}", "0", now()),
    )

    seen: dict = {}

    def fake_resolve(skill, role, *, execution_revision_id=None):
        seen["revision_id"] = execution_revision_id
        return _claude_config()

    monkeypatch.setattr(editor_ai, "resolve_llm_config", fake_resolve)

    async def fake_claude(*a, **k):
        raise RuntimeError("stop-after-resolve")

    monkeypatch.setattr(editor_ai, "claude_complete", fake_claude)

    from amodeling.schemas import EditorAIRequest

    req = EditorAIRequest(path="paper/main.tex", instruction="tidy", mode="ask")
    with pytest.raises(RuntimeError):
        await editor_ai.create_editor_proposal("wf-rev", tmp_path, req)
    # Latest revision (highest `revision`) is chosen, not the older one.
    assert seen["revision_id"] == "execfg-B"
