from __future__ import annotations

from dataclasses import replace
import json

import httpx
import pytest

from amodeling.services.llm import (
    GatewayRequestError,
    LLMConfig,
    OpenAICompatClient,
    normalize_api_url,
    normalize_chat_url,
    probe_connection,
    test_connection as verify_connection,
)
from amodeling.services.llm_protocol import (
    GatewayErrorKind,
    ToolProtocol,
    classify_gateway_error,
    load_capabilities,
    save_capabilities,
)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("https://gateway.example", "https://gateway.example/v1/chat/completions"),
        ("https://gateway.example/", "https://gateway.example/v1/chat/completions"),
        ("https://gateway.example/v1", "https://gateway.example/v1/chat/completions"),
        ("https://gateway.example/openai", "https://gateway.example/openai/v1/chat/completions"),
        ("https://gateway.example/v1/chat/completions", "https://gateway.example/v1/chat/completions"),
        ("https://gateway.example/v1/responses", "https://gateway.example/v1/chat/completions"),
    ],
)
def test_normalize_chat_url(source: str, expected: str):
    assert normalize_chat_url(source) == expected


def test_rejects_invalid_base_url():
    with pytest.raises(ValueError):
        normalize_chat_url("[object Object]")


@pytest.mark.parametrize(
    ("source", "mode", "expected"),
    [
        ("https://gateway.example", "responses_http", "https://gateway.example/v1/responses"),
        ("https://gateway.example/v1", "responses_http", "https://gateway.example/v1/responses"),
        (
            "https://gateway.example/v1/chat/completions",
            "responses_http",
            "https://gateway.example/v1/responses",
        ),
        (
            "https://gateway.example/v1/responses",
            "auto",
            "https://gateway.example/v1/responses",
        ),
        (
            "https://gateway.example/v1/responses",
            "json_text",
            "https://gateway.example/v1/chat/completions",
        ),
    ],
)
def test_normalize_api_url_preserves_selected_endpoint(source: str, mode: str, expected: str):
    assert normalize_api_url(source, mode) == expected


def _config() -> LLMConfig:
    return LLMConfig(
        base_url="https://gateway.example/v1/chat/completions",
        api_key="secret",
        model="gpt-test",
        custom_headers={"X-Tenant": "demo"},
    )


@pytest.mark.asyncio
async def test_native_tool_call_payload_and_custom_headers():
    async def handler(request: httpx.Request) -> httpx.Response:
        body = __import__("json").loads(request.content)
        assert body["tools"][0]["function"]["name"] == "read_file"
        assert request.headers["authorization"] == "Bearer secret"
        assert request.headers["x-tenant"] == "demo"
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    client = OpenAICompatClient(_config(), httpx.MockTransport(handler))
    result = await client.complete(
        [{"role": "user", "content": "test"}],
        [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
    )
    assert result["choices"][0]["message"]["content"] == "OK"


@pytest.mark.asyncio
async def test_connection_requires_a_complete_tool_roundtrip():
    requests = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        body = __import__("json").loads(request.content)
        if requests == 1:
            assert body["tools"][0]["function"]["name"] == "mas_probe_echo"
            return _tool_response([1])
        assert any(item.get("role") == "tool" for item in body["messages"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "TOOL_OK"}}]})

    result = await verify_connection(_config(), httpx.MockTransport(handler))
    assert result["ok"] is True
    assert requests == 2


@pytest.mark.asyncio
async def test_connection_rejects_text_only_gateway():
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    with pytest.raises(RuntimeError, match="did not request the required tool"):
        await verify_connection(_config(), httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_deep_probe_fails_overall_when_text_works_but_tools_do_not():
    async def handler(request: httpx.Request) -> httpx.Response:
        body = __import__("json").loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    result = await probe_connection(_config(), httpx.MockTransport(handler))
    assert result["checks"]["text"]["ok"] is True
    assert result["checks"]["effective_tool_roundtrip"]["ok"] is False
    assert result["ok"] is False
    assert result["capabilities"]["tool_roundtrip"] is False


@pytest.mark.asyncio
async def test_connection_accepts_structured_json_tool_fallback():
    requests = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        body = __import__("json").loads(request.content)
        if "tools" in body:
            return httpx.Response(400, json={"error": "tools is not supported"})
        combined = "\n".join(str(item.get("content") or "") for item in body["messages"])
        if "Completed tool result" in combined:
            return httpx.Response(200, json={"choices": [{"message": {"content": "TOOL_OK"}}]})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"tool":"mas_probe_echo","arguments":{"sequence":1}}'
                        }
                    }
                ]
            },
        )

    result = await verify_connection(_config(), httpx.MockTransport(handler))
    assert result["ok"] is True
    assert result["protocol"] == ToolProtocol.json_text.value
    assert requests == 3


@pytest.mark.asyncio
async def test_responses_http_tool_roundtrip_uses_function_call_output():
    payloads: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = __import__("json").loads(request.content)
        payloads.append(body)
        assert request.url.path == "/v1/responses"
        assert body["tools"][0]["type"] == "function"
        if len(payloads) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "resp_1",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_item_1",
                            "call_id": "call_1",
                            "name": "read_file",
                            "arguments": '{"path":"x"}',
                        }
                    ],
                },
            )
        outputs = [item for item in body["input"] if item.get("type") == "function_call_output"]
        assert outputs == [{"type": "function_call_output", "call_id": "call_1", "output": "done"}]
        return httpx.Response(
            200,
            json={
                "id": "resp_2",
                "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": "finished"}]}
                ],
            },
        )

    config = LLMConfig(
        base_url="https://gateway.example/v1/responses",
        api_key="secret",
        model="gpt-test",
        custom_headers={},
        tool_protocol=ToolProtocol.responses_http.value,
    )
    client = OpenAICompatClient(config, httpx.MockTransport(handler))
    messages: list[dict] = [{"role": "user", "content": "read"}]
    first = await client.complete(messages, [_tool()])
    call = first["choices"][0]["message"]["tool_calls"][0]
    assert call["id"] == "call_1"
    messages.extend(
        [
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "call_1", "content": "done"},
        ]
    )
    second = await client.complete(messages, [_tool()])
    assert second["choices"][0]["message"]["content"] == "finished"
    assert second["_mas_tool_protocol"] == ToolProtocol.responses_http.value


@pytest.mark.asyncio
async def test_legacy_functions_payload_and_result_are_normalized():
    payloads: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = __import__("json").loads(request.content)
        payloads.append(body)
        assert "tools" not in body
        assert body["functions"][0]["name"] == "read_file"
        if len(payloads) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": None,
                                "function_call": {"name": "read_file", "arguments": '{"path":"x"}'},
                            }
                        }
                    ]
                },
            )
        assert any(item.get("role") == "function" and item.get("content") == "done" for item in body["messages"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "finished"}}]})

    config = replace(_config(), tool_protocol=ToolProtocol.legacy_functions.value)
    client = OpenAICompatClient(config, httpx.MockTransport(handler))
    messages: list[dict] = [{"role": "user", "content": "read"}]
    first = await client.complete(messages, [_tool()])
    call = first["choices"][0]["message"]["tool_calls"][0]
    assert call["id"].startswith("legacy_")
    messages.extend(
        [
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": call["id"], "content": "done"},
        ]
    )
    second = await client.complete(messages, [_tool()])
    assert second["choices"][0]["message"]["content"] == "finished"


@pytest.mark.asyncio
async def test_pure_text_mode_never_sends_tool_fields_or_json_tool_instruction():
    async def handler(request: httpx.Request) -> httpx.Response:
        body = __import__("json").loads(request.content)
        assert "tools" not in body and "functions" not in body and "tool_choice" not in body
        combined = "\n".join(str(item.get("content") or "") for item in body["messages"])
        assert "Available tools" not in combined
        assert "cached result" in combined
        return httpx.Response(200, json={"choices": [{"message": {"content": "summary"}}]})

    config = replace(_config(), tool_protocol=ToolProtocol.pure_text.value)
    client = OpenAICompatClient(config, httpx.MockTransport(handler))
    result = await client.complete(
        [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "cached result"},
        ],
        [_tool()],
    )
    assert result["_mas_tool_protocol"] == ToolProtocol.pure_text.value


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", [ToolProtocol.chat_native_parallel, ToolProtocol.responses_http])
async def test_streamed_tool_arguments_are_aggregated(protocol: ToolProtocol):
    async def handler(_: httpx.Request) -> httpx.Response:
        if protocol == ToolProtocol.responses_http:
            events = [
                {"type": "response.output_item.added", "output_index": 0, "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read_file", "arguments": ""}},
                {"type": "response.function_call_arguments.delta", "output_index": 0, "item_id": "fc_1", "call_id": "call_1", "delta": '{"path"'},
                {"type": "response.function_call_arguments.delta", "output_index": 0, "item_id": "fc_1", "call_id": "call_1", "delta": ':"x"}'},
            ]
        else:
            events = [
                {"id": "chat_1", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "read_file", "arguments": '{"path"'}}]}}]},
                {"id": "chat_1", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": ':"x"}'}}]}, "finish_reason": "tool_calls"}]},
            ]
        body = "\n\n".join(f"data: {__import__('json').dumps(event)}" for event in events)
        return httpx.Response(200, text=body + "\n\ndata: [DONE]\n\n", headers={"content-type": "text/event-stream"})

    endpoint = (
        "https://gateway.example/v1/responses"
        if protocol == ToolProtocol.responses_http
        else "https://gateway.example/v1/chat/completions"
    )
    config = replace(_config(), base_url=endpoint, tool_protocol=protocol.value)
    client = OpenAICompatClient(config, httpx.MockTransport(handler))
    result = await client.complete(
        [{"role": "user", "content": "read"}], [_tool()], stream=True
    )
    call = result["choices"][0]["message"]["tool_calls"][0]
    assert call["id"] == "call_1"
    assert __import__("json").loads(call["function"]["arguments"]) == {"path": "x"}


@pytest.mark.asyncio
async def test_tool_protocol_fallback_for_simple_gateway():
    requests = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        body = __import__("json").loads(request.content)
        if "tools" in body:
            return httpx.Response(400, json={"error": "tools is not supported"})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"tool":"list_files","arguments":{}}'}}]},
        )

    client = OpenAICompatClient(_config(), httpx.MockTransport(handler))
    result = await client.complete(
        [{"role": "user", "content": "test"}],
        [{"type": "function", "function": {"name": "list_files", "parameters": {"type": "object"}}}],
    )
    assert requests == 2
    assert result["_mas_tool_protocol_fallback"] is True
    assert json.loads(result["choices"][0]["message"]["content"])["tool"] == "list_files"


@pytest.mark.asyncio
async def test_reports_authentication_error_without_leaking_key():
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "bad key"})

    client = OpenAICompatClient(_config(), httpx.MockTransport(handler))
    with pytest.raises(RuntimeError, match="401") as error:
        await client.complete([{"role": "user", "content": "test"}])
    assert "secret" not in str(error.value)


def _tool(name: str = "read_file") -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "parameters": {"type": "object", "properties": {}},
        },
    }


@pytest.mark.asyncio
async def test_arbitrary_bad_request_does_not_disable_tools_or_retry():
    requests = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(
            400,
            json={"error": {"message": "temperature must be omitted", "type": "invalid_request_error"}},
        )

    client = OpenAICompatClient(_config(), httpx.MockTransport(handler))
    with pytest.raises(GatewayRequestError) as error:
        await client.complete([{"role": "user", "content": "test"}], [_tool()])
    assert error.value.gateway_error.kind == GatewayErrorKind.invalid_request
    assert requests == 1
    assert client.tool_protocol == ToolProtocol.chat_native_parallel


@pytest.mark.asyncio
async def test_parallel_rejection_downgrades_to_native_serial():
    payloads: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = __import__("json").loads(request.content)
        payloads.append(body)
        if len(payloads) == 1:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "parallel tool calls are not supported",
                        "type": "invalid_request_error",
                    }
                },
            )
        assert body["parallel_tool_calls"] is False
        assert "tools" in body
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    client = OpenAICompatClient(_config(), httpx.MockTransport(handler))
    result = await client.complete([{"role": "user", "content": "test"}], [_tool()])
    assert result["_mas_tool_protocol"] == ToolProtocol.chat_native_serial.value
    assert client.tool_protocol == ToolProtocol.chat_native_serial


@pytest.mark.parametrize(
    "message",
    [
        "No tool call found for function call output with call_id fc_example.",
        (
            "function_call_output requires item_reference_ids matching each call_id on HTTP "
            "requests; continuation via previous_response_id is only supported on Responses "
            "WebSocket v2"
        ),
    ],
)
@pytest.mark.asyncio
async def test_tool_continuation_400_converts_history_without_reexecuting(message: str):
    payloads: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = __import__("json").loads(request.content)
        payloads.append(body)
        if len(payloads) == 1:
            return httpx.Response(
                400,
                json={"error": {"message": message, "type": "invalid_request_error"}},
            )
        assert "tools" not in body
        assert all(item.get("role") != "tool" for item in body["messages"])
        assert all("tool_calls" not in item for item in body["messages"])
        combined = "\n".join(str(item.get("content") or "") for item in body["messages"])
        assert "already-read" in combined
        assert "do not request it again" in combined
        return httpx.Response(200, json={"choices": [{"message": {"content": "continued"}}]})

    messages = [
        {"role": "user", "content": "read a file"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_123",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"x"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_123", "content": "already-read"},
    ]
    client = OpenAICompatClient(_config(), httpx.MockTransport(handler))
    result = await client.complete(messages, [_tool()])
    assert len(payloads) == 2
    assert result["_mas_tool_protocol"] == ToolProtocol.json_text.value
    assert result["_mas_tool_protocol_fallback"] is True


def test_classifies_both_tool_continuation_error_shapes():
    for message in (
        "No tool call found for function call output with call_id fc_abc",
        "function_call_output requires item_reference_ids matching each call_id",
    ):
        response = httpx.Response(400, json={"error": {"message": message}})
        assert classify_gateway_error(response).kind == GatewayErrorKind.tool_continuation_mismatch


@pytest.mark.asyncio
async def test_responses_style_call_id_preemptively_uses_json_protocol():
    async def handler(request: httpx.Request) -> httpx.Response:
        body = __import__("json").loads(request.content)
        assert "tools" not in body
        assert all(item.get("role") != "tool" for item in body["messages"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "fc_responses_style",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "fc_responses_style", "content": "cached"},
    ]
    client = OpenAICompatClient(_config(), httpx.MockTransport(handler))
    result = await client.complete(messages, [_tool()])
    assert result["_mas_tool_protocol"] == ToolProtocol.json_text.value


@pytest.mark.asyncio
async def test_full_probe_covers_single_multi_round_and_nine_parallel_calls():
    async def handler(request: httpx.Request) -> httpx.Response:
        body = __import__("json").loads(request.content)
        messages = body["messages"]
        initial = str(messages[0].get("content") or "")
        tool_results = [item for item in messages if item.get("role") == "tool"]
        if "Reply with exactly" in initial:
            return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})
        if "exactly once" in initial:
            if tool_results:
                return httpx.Response(200, json={"choices": [{"message": {"content": "done"}}]})
            return _tool_response([1])
        if "two-round probe" in initial:
            if len(tool_results) < 2:
                return _tool_response([len(tool_results) + 1])
            return httpx.Response(200, json={"choices": [{"message": {"content": "done"}}]})
        if "two times" in initial:
            if tool_results:
                return httpx.Response(200, json={"choices": [{"message": {"content": "done"}}]})
            return _tool_response([1, 2])
        if "nine times" in initial:
            if tool_results:
                return httpx.Response(200, json={"choices": [{"message": {"content": "done"}}]})
            return _tool_response(list(range(1, 10)))
        if "large-result probe" in initial:
            if tool_results:
                assert len(str(tool_results[0].get("content") or "")) > 32000
                return httpx.Response(200, json={"choices": [{"message": {"content": "done"}}]})
            return _tool_response([1])
        if "JSON-Schema probe" in initial:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_schema",
                                        "type": "function",
                                        "function": {
                                            "name": "mas_probe_schema",
                                            "arguments": '{"mode":"strict","items":[{"value":1},{"value":2}]}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        if "Streaming-arguments probe" in initial:
            chunks = [
                {"id": "stream_probe", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_stream", "function": {"name": "mas_probe_echo", "arguments": '{"sequence"'}}]}}]},
                {"id": "stream_probe", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": ":1}"}}]}, "finish_reason": "tool_calls"}]},
            ]
            text = "\n\n".join(f"data: {__import__('json').dumps(chunk)}" for chunk in chunks)
            return httpx.Response(200, text=text + "\n\ndata: [DONE]\n\n")
        raise AssertionError(f"unexpected probe request: {initial}")

    result = await probe_connection(_config(), httpx.MockTransport(handler))
    assert result["ok"] is True
    assert result["checks"]["native_single_roundtrip"]["ok"] is True
    assert result["checks"]["native_multi_round"]["ok"] is True
    assert result["checks"]["native_parallel_2"]["ok"] is True
    assert result["checks"]["native_parallel_9"]["ok"] is True
    assert result["checks"]["large_tool_result"]["ok"] is True
    assert result["checks"]["json_schema"]["ok"] is True
    assert result["checks"]["streamed_tool_arguments"]["ok"] is True
    assert result["preferred_protocol"] == ToolProtocol.chat_native_parallel.value


def _tool_response(sequences: list[int]) -> httpx.Response:
    calls = [
        {
            "id": f"call_{sequence}",
            "type": "function",
            "function": {
                "name": "mas_probe_echo",
                "arguments": __import__("json").dumps({"sequence": sequence}),
            },
        }
        for sequence in sequences
    ]
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": "", "tool_calls": calls}}]},
    )


def test_capabilities_are_isolated_by_connection_model_and_endpoint():
    first = ("connection-a", "model-a", "https://one.example/v1/chat/completions")
    second = ("connection-a", "model-b", "https://one.example/v1/chat/completions")
    third = ("connection-a", "model-a", "https://two.example/v1/chat/completions")
    save_capabilities(*first, {"preferred_protocol": ToolProtocol.chat_native_serial.value})
    assert load_capabilities(*first)["preferred_protocol"] == ToolProtocol.chat_native_serial.value
    assert load_capabilities(*second) == {}
    assert load_capabilities(*third) == {}


@pytest.mark.asyncio
async def test_local_retry_reuses_one_idempotency_request_id(monkeypatch):
    request_ids: list[str] = []

    async def no_sleep(_delay: float) -> None:
        return None

    async def handler(request: httpx.Request) -> httpx.Response:
        request_ids.append(request.headers["x-request-id"])
        if len(request_ids) == 1:
            return httpx.Response(503, json={"error": {"message": "temporary outage"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr("amodeling.services.llm.asyncio.sleep", no_sleep)
    config = replace(_config(), connection_id="local-test")
    result = await OpenAICompatClient(config, httpx.MockTransport(handler)).complete(
        [{"role": "user", "content": "hello"}]
    )

    assert result["choices"][0]["message"]["content"] == "ok"
    assert len(request_ids) == 2
    assert request_ids[0] == request_ids[1]
    assert len(request_ids[0]) == 36
