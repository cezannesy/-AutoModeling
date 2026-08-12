from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

import httpx

from ..database import db, now


class ToolProtocol(StrEnum):
    auto = "auto"
    chat_native_parallel = "chat_native_parallel"
    chat_native_serial = "chat_native_serial"
    responses_http = "responses_http"
    legacy_functions = "legacy_functions"
    json_text = "json_text"
    pure_text = "pure_text"


class GatewayErrorKind(StrEnum):
    authentication = "authentication"
    model_or_endpoint_not_found = "model_or_endpoint_not_found"
    rate_limited = "rate_limited"
    transient = "transient"
    tool_continuation_mismatch = "tool_continuation_mismatch"
    tools_unsupported = "tools_unsupported"
    parallel_tools_unsupported = "parallel_tools_unsupported"
    context_limit = "context_limit"
    invalid_request = "invalid_request"


@dataclass(frozen=True)
class GatewayError:
    status_code: int
    kind: GatewayErrorKind
    message: str
    code: str = ""
    error_type: str = ""


def _error_fields(response: httpx.Response) -> tuple[str, str, str]:
    try:
        value = response.json()
    except (ValueError, json.JSONDecodeError):
        return response.text[:2000], "", ""
    error = value.get("error", value) if isinstance(value, dict) else value
    if isinstance(error, dict):
        message = str(error.get("message") or error.get("detail") or error)
        return message, str(error.get("code") or ""), str(error.get("type") or "")
    return str(error), "", ""


def classify_gateway_error(response: httpx.Response) -> GatewayError:
    message, code, error_type = _error_fields(response)
    haystack = " ".join((message, code, error_type)).lower()
    status = response.status_code
    continuation_markers = (
        "function_call_output",
        "item_reference_ids",
        "no tool call found",
        "previous_response_id",
        "tool_call_id",
        "call_id",
    )
    tool_unsupported_markers = (
        "tools is not supported",
        "tools are not supported",
        "tool calling is not supported",
        "function calling is not supported",
        "unsupported parameter: tools",
        "unsupported parameter: functions",
        "unknown field tools",
        "unknown field functions",
        "unknown parameter: tools",
        "unknown parameter: functions",
        "functions is not supported",
        "functions are not supported",
    )
    parallel_markers = (
        "parallel_tool_calls",
        "parallel tool calls",
        "multiple tool calls",
    )
    context_markers = (
        "context length",
        "context window",
        "maximum context",
        "too many tokens",
    )
    if status == 401 or "invalid_api_key" in haystack or "authentication" in haystack:
        kind = GatewayErrorKind.authentication
    elif status == 429 or "rate_limit" in haystack:
        kind = GatewayErrorKind.rate_limited
    elif any(marker in haystack for marker in continuation_markers):
        kind = GatewayErrorKind.tool_continuation_mismatch
    elif any(marker in haystack for marker in parallel_markers) and (
        "unsupported" in haystack or "invalid" in haystack or "not support" in haystack
    ):
        kind = GatewayErrorKind.parallel_tools_unsupported
    elif any(marker in haystack for marker in tool_unsupported_markers):
        kind = GatewayErrorKind.tools_unsupported
    elif any(marker in haystack for marker in context_markers):
        kind = GatewayErrorKind.context_limit
    elif status == 404 or "model_not_found" in haystack or "model not found" in haystack:
        kind = GatewayErrorKind.model_or_endpoint_not_found
    elif status >= 500:
        kind = GatewayErrorKind.transient
    else:
        kind = GatewayErrorKind.invalid_request
    return GatewayError(status, kind, message[:1200], code[:120], error_type[:120])


def has_responses_style_call_ids(messages: list[dict[str, Any]]) -> bool:
    for message in messages:
        for call in message.get("tool_calls") or []:
            if str(call.get("id") or "").startswith("fc_"):
                return True
    return False


def tool_call_cache_key(call: dict[str, Any]) -> str:
    function = call.get("function") or {}
    try:
        arguments = json.loads(function.get("arguments") or "{}")
        normalized_arguments = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
    except (TypeError, json.JSONDecodeError):
        normalized_arguments = str(function.get("arguments") or "")
    value = "\0".join(
        (str(call.get("id") or ""), str(function.get("name") or ""), normalized_arguments)
    )
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def messages_for_json_tool_protocol(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Convert native tool history into valid plain chat history.

    Completed tool results stay in the converted history. A caller can therefore retry
    transport negotiation without executing an already completed tool a second time.
    """
    converted: list[dict[str, Any]] = []
    call_names: dict[str, str] = {}
    for message in messages:
        role = str(message.get("role") or "user")
        if role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            name = call_names.get(call_id, "unknown")
            converted.append(
                {
                    "role": "user",
                    "content": (
                        f"Completed tool result (do not request it again):\n"
                        f"call_id={call_id}\nname={name}\n{message.get('content') or ''}"
                    ),
                }
            )
            continue
        item = {key: value for key, value in message.items() if key != "tool_calls"}
        calls = message.get("tool_calls") or []
        if calls:
            descriptions: list[str] = []
            for call in calls:
                function = call.get("function") or {}
                call_id = str(call.get("id") or "")
                name = str(function.get("name") or "")
                call_names[call_id] = name
                descriptions.append(
                    json.dumps(
                        {
                            "tool": name,
                            "arguments": _arguments_object(function.get("arguments")),
                            "completed_call_id": call_id,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                )
            existing = str(item.get("content") or "").strip()
            history = "Completed tool request history:\n" + "\n".join(descriptions)
            item["content"] = f"{existing}\n\n{history}".strip()
        converted.append(item)
    schemas = []
    for tool in tools:
        function = tool.get("function") or {}
        schemas.append(
            {
                "name": function.get("name"),
                "description": function.get("description", ""),
                "parameters": function.get("parameters", {"type": "object"}),
            }
        )
    instruction = {
        "role": "system",
        "content": (
            "Native tool calls are unavailable for this session. When a tool is needed, "
            "return exactly one JSON object and no Markdown: "
            '{"tool":"tool_name","arguments":{}}. After receiving a completed tool '
            "result, continue from that result and do not request the same completed call "
            "again. Available tools:\n"
            + json.dumps(schemas, ensure_ascii=False, separators=(",", ":"))
        ),
    }
    if converted and converted[0].get("role") == "system":
        converted[0] = {
            **converted[0],
            "content": f"{converted[0].get('content') or ''}\n\n{instruction['content']}",
        }
    else:
        converted.insert(0, instruction)
    return converted


def messages_for_plain_text(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten native tool history without asking the model to emit more calls."""
    converted: list[dict[str, Any]] = []
    call_names: dict[str, str] = {}
    for message in messages:
        role = str(message.get("role") or "user")
        if role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            converted.append(
                {
                    "role": "user",
                    "content": (
                        "Completed tool result:\n"
                        f"call_id={call_id}\nname={call_names.get(call_id, 'unknown')}\n"
                        f"{message.get('content') or ''}"
                    ),
                }
            )
            continue
        item = {key: value for key, value in message.items() if key != "tool_calls"}
        calls = message.get("tool_calls") or []
        if calls:
            history: list[str] = []
            for call in calls:
                function = call.get("function") or {}
                call_id = str(call.get("id") or "")
                name = str(function.get("name") or "")
                call_names[call_id] = name
                history.append(
                    json.dumps(
                        {
                            "tool": name,
                            "arguments": _arguments_object(function.get("arguments")),
                            "completed_call_id": call_id,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                )
            existing = str(item.get("content") or "").strip()
            item["content"] = (
                f"{existing}\n\nCompleted tool request history:\n" + "\n".join(history)
            ).strip()
        converted.append(item)
    return converted


def messages_for_legacy_functions(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    call_names: dict[str, str] = {}
    for message in messages:
        calls = message.get("tool_calls") or []
        if calls:
            call = calls[0]
            function = call.get("function") or {}
            call_id = str(call.get("id") or "")
            call_names[call_id] = str(function.get("name") or "")
            converted.append(
                {
                    "role": "assistant",
                    "content": message.get("content") or None,
                    "function_call": {
                        "name": function.get("name"),
                        "arguments": function.get("arguments") or "{}",
                    },
                }
            )
            continue
        if message.get("role") == "tool":
            call_id = str(message.get("tool_call_id") or "")
            converted.append(
                {
                    "role": "function",
                    "name": call_names.get(call_id, "unknown"),
                    "content": str(message.get("content") or ""),
                }
            )
            continue
        converted.append(
            {key: value for key, value in message.items() if key in {"role", "content", "name"}}
        )
    return converted


def responses_input(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    instructions: list[str] = []
    items: list[dict[str, Any]] = []
    for message in messages:
        role = str(message.get("role") or "user")
        content = str(message.get("content") or "")
        if role in {"system", "developer"}:
            if content:
                instructions.append(content)
            continue
        if role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": str(message.get("tool_call_id") or ""),
                    "output": content,
                }
            )
            continue
        if content:
            items.append(
                {
                    "role": "assistant" if role == "assistant" else "user",
                    "content": content,
                }
            )
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            items.append(
                {
                    "type": "function_call",
                    "call_id": str(call.get("id") or ""),
                    "name": str(function.get("name") or ""),
                    "arguments": str(function.get("arguments") or "{}"),
                }
            )
    return "\n\n".join(instructions), items


def responses_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for tool in tools:
        function = tool.get("function") or {}
        converted.append(
            {
                "type": "function",
                "name": function.get("name"),
                "description": function.get("description", ""),
                "parameters": function.get("parameters", {"type": "object"}),
            }
        )
    return converted


def normalize_responses_result(value: dict[str, Any]) -> dict[str, Any]:
    content: list[str] = []
    calls: list[dict[str, Any]] = []
    for item in value.get("output") or []:
        item_type = str(item.get("type") or "")
        if item_type == "function_call":
            call_id = str(item.get("call_id") or item.get("id") or "")
            calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": str(item.get("name") or ""),
                        "arguments": str(item.get("arguments") or "{}"),
                    },
                }
            )
        elif item_type == "message":
            for part in item.get("content") or []:
                if part.get("type") in {"output_text", "text"} and part.get("text"):
                    content.append(str(part["text"]))
    if not content and value.get("output_text"):
        content.append(str(value["output_text"]))
    message: dict[str, Any] = {"role": "assistant", "content": "\n".join(content)}
    if calls:
        message["tool_calls"] = calls
    return {
        "id": value.get("id"),
        "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop", "message": message}],
        "usage": value.get("usage") or {},
    }


def normalize_legacy_function_result(value: dict[str, Any]) -> dict[str, Any]:
    choices = value.get("choices") or []
    for choice in choices:
        message = choice.get("message") or {}
        function = message.pop("function_call", None)
        if not function:
            continue
        encoded = json.dumps(function, ensure_ascii=False, sort_keys=True)
        call_id = "legacy_" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:20]
        message["tool_calls"] = [
            {"id": call_id, "type": "function", "function": function}
        ]
        choice["finish_reason"] = "tool_calls"
    return value


def aggregate_sse_result(payload: str, *, responses_style: bool) -> dict[str, Any]:
    """Aggregate Chat or Responses SSE chunks into the internal Chat-shaped result."""
    events: list[dict[str, Any]] = []
    for line in payload.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            value = json.loads(data)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
    if not events:
        raise ValueError("Model stream did not contain valid SSE data events")

    if responses_style:
        completed = next(
            (
                event.get("response")
                for event in reversed(events)
                if event.get("type") == "response.completed" and isinstance(event.get("response"), dict)
            ),
            None,
        )
        if completed:
            return normalize_responses_result(completed)
        text_parts: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        for event in events:
            event_type = str(event.get("type") or "")
            if event_type == "response.output_text.delta" and event.get("delta"):
                text_parts.append(str(event["delta"]))
                continue
            index = int(event.get("output_index") or 0)
            item = event.get("item") or {}
            if event_type in {"response.output_item.added", "response.output_item.done"} and item.get(
                "type"
            ) == "function_call":
                current = calls.setdefault(index, {})
                current.update(
                    {
                        "id": str(item.get("call_id") or item.get("id") or current.get("id") or ""),
                        "name": str(item.get("name") or current.get("name") or ""),
                    }
                )
                if item.get("arguments") is not None:
                    current["arguments"] = str(item.get("arguments") or "")
                continue
            if event_type == "response.function_call_arguments.delta":
                current = calls.setdefault(index, {})
                current["id"] = str(
                    event.get("call_id") or event.get("item_id") or current.get("id") or ""
                )
                current["arguments"] = str(current.get("arguments") or "") + str(
                    event.get("delta") or ""
                )
        message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts)}
        if calls:
            message["tool_calls"] = [
                {
                    "id": str(call.get("id") or f"stream_call_{index}"),
                    "type": "function",
                    "function": {
                        "name": str(call.get("name") or ""),
                        "arguments": str(call.get("arguments") or "{}"),
                    },
                }
                for index, call in sorted(calls.items())
            ]
        return {
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls" if calls else "stop",
                    "message": message,
                }
            ]
        }

    content: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    legacy_function = {"name": "", "arguments": ""}
    finish_reason = "stop"
    response_id: str | None = None
    usage: dict[str, Any] = {}
    for event in events:
        response_id = str(event.get("id") or response_id or "") or None
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        for choice in event.get("choices") or []:
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta") or {}
            if delta.get("content"):
                content.append(str(delta["content"]))
            function_delta = delta.get("function_call") or {}
            if function_delta.get("name"):
                legacy_function["name"] += str(function_delta["name"])
            if function_delta.get("arguments"):
                legacy_function["arguments"] += str(function_delta["arguments"])
            for call in delta.get("tool_calls") or []:
                index = int(call.get("index") or 0)
                current = calls.setdefault(index, {"function": {"name": "", "arguments": ""}})
                if call.get("id"):
                    current["id"] = str(call["id"])
                function = call.get("function") or {}
                target = current["function"]
                if function.get("name"):
                    target["name"] += str(function["name"])
                if function.get("arguments"):
                    target["arguments"] += str(function["arguments"])
    message = {"role": "assistant", "content": "".join(content)}
    if calls:
        message["tool_calls"] = [
            {
                "id": str(call.get("id") or f"stream_call_{index}"),
                "type": "function",
                "function": call["function"],
            }
            for index, call in sorted(calls.items())
        ]
        finish_reason = "tool_calls"
    elif legacy_function["name"]:
        message["function_call"] = legacy_function
        finish_reason = "function_call"
    return {
        "id": response_id,
        "choices": [{"index": 0, "finish_reason": finish_reason, "message": message}],
        "usage": usage,
    }


def _arguments_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(str(value or "{}"))
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def capability_storage_key(connection_id: str, model: str, endpoint: str) -> str:
    identity = f"{connection_id}\0{model}\0{endpoint}".encode("utf-8")
    return "llm_capability:" + hashlib.sha256(identity).hexdigest()


def load_capabilities(connection_id: str, model: str, endpoint: str) -> dict[str, Any]:
    if not connection_id:
        return {}
    row = db.one(
        "SELECT value FROM settings WHERE key=?",
        (capability_storage_key(connection_id, model, endpoint),),
    )
    if not row:
        return {}
    try:
        value = json.loads(row["value"])
    except (TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    try:
        updated_at = datetime.fromisoformat(str(value.get("updated_at") or ""))
    except ValueError:
        updated_at = None
    if updated_at is not None:
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=UTC)
        if datetime.now(UTC) - updated_at > timedelta(days=7):
            return {}
    return value


def save_capabilities(
    connection_id: str, model: str, endpoint: str, values: dict[str, Any]
) -> dict[str, Any]:
    if not connection_id:
        return values
    current = load_capabilities(connection_id, model, endpoint)
    current.update(values)
    current["updated_at"] = now()
    db.execute(
        """INSERT INTO settings(key,value,updated_at) VALUES(?,?,?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
        (
            capability_storage_key(connection_id, model, endpoint),
            json.dumps(current, ensure_ascii=False, sort_keys=True),
            now(),
        ),
    )
    return current


def clear_capabilities(connection_id: str, model: str, endpoint: str) -> None:
    if connection_id:
        db.execute(
            "DELETE FROM settings WHERE key=?",
            (capability_storage_key(connection_id, model, endpoint),),
        )


def gateway_error_dict(error: GatewayError) -> dict[str, Any]:
    return asdict(error) | {"kind": error.kind.value}
