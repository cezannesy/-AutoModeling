from __future__ import annotations

import json

import httpx
import pytest

from amodeling.services.llm import LLMConfig, _claude_messages_url, probe_connection


def test_claude_messages_url_is_appended_once():
    for base in ("https://gateway.example", "https://gateway.example/", "https://gateway.example/v1", "https://gateway.example/v1/messages"):
        assert _claude_messages_url(base) == "https://gateway.example/v1/messages"


def _anthropic_relay(request: httpx.Request) -> httpx.Response:
    # Fail loudly if we ever POST to the bare host or with OpenAI-style auth —
    # that was the original 405 bug.
    assert request.url.path.endswith("/v1/messages"), f"probe hit wrong path: {request.url.path}"
    assert request.headers.get("anthropic-version") == "2023-06-01"
    assert request.headers.get("x-api-key") == "test-key"
    body = json.loads(request.content)
    msgs = body.get("messages", [])
    if any(isinstance(m.get("content"), list) and any(b.get("type") == "tool_result" for b in m["content"]) for m in msgs):
        return httpx.Response(200, json={"content": [{"type": "text", "text": "done"}]})
    if body.get("tools"):
        name = body["tools"][0]["name"]
        if "twice" in json.dumps(msgs):
            return httpx.Response(200, json={"content": [
                {"type": "tool_use", "id": "a", "name": name, "input": {"sequence": 1}},
                {"type": "tool_use", "id": "b", "name": name, "input": {"sequence": 2}},
            ]})
        payload = {"mode": "strict", "items": [{"value": 1}]} if name == "mas_probe_schema" else {"sequence": 1}
        return httpx.Response(200, json={"content": [{"type": "tool_use", "id": "a", "name": name, "input": payload}]})
    return httpx.Response(200, json={"content": [{"type": "text", "text": "OK"}]})


@pytest.mark.asyncio
async def test_claude_probe_uses_messages_api_and_validates_tools():
    cfg = LLMConfig(base_url="https://gateway.example", api_key="test-key", model="claude-opus-4.8",
                    custom_headers={}, connection_id="", provider_group="claude")
    r = await probe_connection(cfg, transport=httpx.MockTransport(_anthropic_relay))
    assert r["ok"] is True
    assert r["endpoint"] == "https://gateway.example/v1/messages"
    assert r["checks"]["text"]["ok"] and r["checks"]["effective_tool_roundtrip"]["ok"]
    assert r["capabilities"]["native_tools"] is True
    assert r["capabilities"]["parallel_tools"] is True
    assert r["capabilities"]["provider_protocol"] == "anthropic_messages"


@pytest.mark.asyncio
async def test_claude_probe_reports_relay_405_without_crashing():
    # A relay that 405s the messages path → probe returns ok=False with the
    # real message, not an exception (matches OpenAI probe behavior).
    def relay(request: httpx.Request) -> httpx.Response:
        return httpx.Response(405, text="<html>405 Not Allowed</html>")

    cfg = LLMConfig(base_url="https://gateway.example", api_key="test-key", model="claude-opus-4.8",
                    custom_headers={}, connection_id="", provider_group="claude")
    r = await probe_connection(cfg, transport=httpx.MockTransport(relay))
    assert r["ok"] is False
    assert "405" in r["checks"]["text"]["message"]
