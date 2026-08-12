from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass, replace
from typing import Any, AsyncIterator
from urllib.parse import urlparse, urlunparse

import httpx

from ..database import db
from ..secrets import decrypt_secret
from .reasoning_effort import split_effort
from .llm_protocol import (
    GatewayError,
    GatewayErrorKind,
    ToolProtocol,
    aggregate_sse_result,
    classify_gateway_error,
    clear_capabilities,
    gateway_error_dict,
    has_responses_style_call_ids,
    load_capabilities,
    messages_for_json_tool_protocol,
    messages_for_legacy_functions,
    messages_for_plain_text,
    normalize_legacy_function_result,
    normalize_responses_result,
    responses_input,
    responses_tools,
    save_capabilities,
)
from .resources import resource_limits
from .provider_runtime import context_limit_from_error, default_context_window, normalize_provider_group


def normalize_chat_url(base_url: str) -> str:
    value = base_url.strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Base URL must be a valid http:// or https:// address")
    path = parsed.path.rstrip("/")
    if path.endswith("/chat/completions"):
        final_path = path
    elif path.endswith("/responses"):
        final_path = path[: -len("/responses")] + "/chat/completions"
    elif path.endswith("/v1"):
        final_path = path + "/chat/completions"
    elif not path:
        final_path = "/v1/chat/completions"
    else:
        final_path = path + "/v1/chat/completions"
    return urlunparse(parsed._replace(path=final_path, params="", query="", fragment=""))


def normalize_api_url(base_url: str, protocol_mode: str = ToolProtocol.auto.value) -> str:
    """Normalize a root, v1, Chat, or Responses URL without changing its protocol."""
    value = base_url.strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Base URL must be a valid http:// or https:// address")
    path = parsed.path.rstrip("/")
    try:
        protocol = ToolProtocol(protocol_mode)
    except ValueError as exc:
        raise ValueError(f"Unsupported protocol mode: {protocol_mode}") from exc
    responses_endpoint = protocol == ToolProtocol.responses_http or (
        protocol == ToolProtocol.auto and path.endswith("/responses")
    )
    if responses_endpoint:
        if path.endswith("/responses"):
            final_path = path
        elif path.endswith("/chat/completions"):
            final_path = path[: -len("/chat/completions")] + "/responses"
        elif path.endswith("/v1"):
            final_path = path + "/responses"
        elif not path:
            final_path = "/v1/responses"
        else:
            final_path = path + "/v1/responses"
    else:
        final_path = urlparse(normalize_chat_url(value)).path
    return urlunparse(parsed._replace(path=final_path, params="", query="", fragment=""))


@dataclass(frozen=True)
class LLMConfig:
    base_url: str
    api_key: str
    model: str
    custom_headers: dict[str, str]
    timeout: int = 300
    temperature: float = 0.2
    max_output_tokens: int = 16384
    context_window: int = 270_000
    provider_group: str = "openai"
    context_window_source: str = "group_default"
    tool_reserve_tokens: int = 16_384
    max_concurrency: int = 4
    requests_per_minute: int = 0
    tokens_per_minute: int = 0
    connection_id: str = ""
    tool_protocol: str = ToolProtocol.auto.value
    # Parsed from a `-max`/`-high`/… suffix on the operator's model name; empty when
    # no depth was requested. Never sent as part of `model`.
    reasoning_effort: str = ""

    def __post_init__(self) -> None:
        """Strip our thinking-depth suffix from ``model`` at construction.

        Operators type the model name freely, so ``claude-opus-4-8-max`` arrives as
        one string. The suffix is a MAS convention that no provider catalogue
        contains, and ``model`` is forwarded verbatim by ~10 direct-HTTP call sites
        plus both SDK runtimes — normalising here means every one of them sends the
        real identifier, instead of each having to remember to strip it.
        """
        identifier, level = split_effort(self.model)
        if identifier != self.model:
            object.__setattr__(self, "model", identifier)
        if level and not self.reasoning_effort:
            object.__setattr__(self, "reasoning_effort", level)


def _snapshot_binding(
    revision: dict[str, Any] | None, skill_name: str, role: str,
) -> dict[str, Any] | None:
    if not revision:
        return None
    raw = revision.get("step_agent_bindings") or "{}"
    bindings = json.loads(raw) if isinstance(raw, str) else raw
    for key in (f"{skill_name}:{role}", f"{skill_name}:default", f"*:{role}", "*:default"):
        value = bindings.get(key) if isinstance(bindings, dict) else None
        if isinstance(value, dict):
            return value
    return None


def resolve_llm_config(
    skill_name: str, role: str = "default", *, execution_revision_id: str | None = None,
) -> LLMConfig:
    revision = (
        db.one("SELECT * FROM execution_config_revisions WHERE id=?", (execution_revision_id,))
        if execution_revision_id else None
    )
    binding = _snapshot_binding(revision, skill_name, role)
    if revision:
        connection_snapshot = json.loads(revision.get("connection_snapshot") or "{}")
        connection_id = str((binding or {}).get("connection_id") or revision.get("connection_id") or "")
        snapshot = connection_snapshot.get(connection_id) if isinstance(connection_snapshot, dict) else None
        if isinstance(snapshot, dict):
            return LLMConfig(
                base_url=str(snapshot["base_url"]), api_key=decrypt_secret(str(snapshot["api_key_encrypted"])),
                model=str((binding or {}).get("model_id") or snapshot["default_model"]),
                custom_headers=dict(snapshot.get("custom_headers") or {}), timeout=int(snapshot.get("timeout") or 300),
                temperature=float((binding or {}).get("temperature") or 0.2),
                max_output_tokens=int((binding or {}).get("max_output_tokens") or 16384),
                context_window=int((binding or {}).get("context_window") or snapshot.get("context_window") or 270000),
                provider_group=str(snapshot.get("provider_group") or "openai"),
                context_window_source=str(snapshot.get("context_window_source") or "group_default"),
                tool_reserve_tokens=int(snapshot.get("tool_reserve_tokens") or 16384),
                max_concurrency=int(snapshot.get("max_concurrency") or 4),
                requests_per_minute=int(snapshot.get("requests_per_minute") or 0),
                tokens_per_minute=int(snapshot.get("tokens_per_minute") or 0),
                connection_id=connection_id, tool_protocol=str(snapshot.get("protocol_mode") or "auto"),
            )
    row = db.one(
        """SELECT b.model_id,b.temperature,b.max_output_tokens,p.*
           FROM agent_model_bindings b JOIN connection_profiles p ON p.id=b.connection_id
           WHERE b.skill_name=? AND b.role=?""",
        (skill_name, role),
    )
    if not row and role != "default":
        row = db.one(
            """SELECT b.model_id,b.temperature,b.max_output_tokens,p.*
               FROM agent_model_bindings b JOIN connection_profiles p ON p.id=b.connection_id
               WHERE b.skill_name=? AND b.role='default'""",
            (skill_name,),
        )
    if not row:
        row = db.one(
            """SELECT b.model_id,b.temperature,b.max_output_tokens,p.*
               FROM step_model_bindings b JOIN connection_profiles p ON p.id=b.connection_id
               WHERE b.skill_name=?""",
            (skill_name,),
        )
    if not row:
        row = db.one(
            "SELECT *,NULL AS model_id,0.2 AS temperature,16384 AS max_output_tokens "
            "FROM connection_profiles ORDER BY created_at LIMIT 1"
        )
    if not row:
        raise RuntimeError("No OpenAI-compatible connection is configured")
    protocol_mode = str(row.get("protocol_mode") or ToolProtocol.auto.value)
    if protocol_mode == ToolProtocol.pure_text.value:
        raise RuntimeError(
            "The selected connection is in pure-text diagnostic mode and cannot run workflows. "
            "Select a tool-capable protocol and pass the tool connection test first."
        )
    provider_group = normalize_provider_group(row.get("provider_group"), row.get("model_id") or row.get("default_model"))
    configured_window = int(row.get("context_window") or default_context_window(provider_group))
    learned_window = int(row.get("learned_context_window") or 0)
    verified_window = int(row.get("verified_context_window") or 0)
    known_limits = [configured_window]
    known_limits.extend(value for value in (verified_window, learned_window) if value > 0)
    effective_window = min(known_limits)
    return LLMConfig(
        base_url=(
            str(row["base_url"]).strip().rstrip("/")
            if provider_group == "claude"
            else normalize_api_url(row["base_url"], protocol_mode)
        ),
        api_key=decrypt_secret(row["api_key_encrypted"]),
        model=row.get("model_id") or row["default_model"],
        custom_headers=json.loads(row.get("custom_headers") or "{}"),
        timeout=int(row.get("timeout") or 300),
        temperature=float(row.get("temperature") or 0.2),
        max_output_tokens=int(row.get("max_output_tokens") or 16384),
        context_window=effective_window,
        provider_group=provider_group,
        context_window_source=str(row.get("context_window_source") or "group_default"),
        tool_reserve_tokens=int(row.get("tool_reserve_tokens") or 16384),
        max_concurrency=int(row.get("max_concurrency") or 4),
        requests_per_minute=int(row.get("requests_per_minute") or 0),
        tokens_per_minute=int(row.get("tokens_per_minute") or 0),
        connection_id=str(row["id"]),
        tool_protocol=protocol_mode,
    )


class _ConnectionGate:
    def __init__(self, concurrency: int) -> None:
        self.semaphore = asyncio.Semaphore(concurrency)
        self.lock = asyncio.Lock()
        self.requests: deque[float] = deque()
        self.tokens: deque[tuple[float, int]] = deque()

    async def throttle(self, requests_per_minute: int, tokens_per_minute: int, tokens: int) -> None:
        while requests_per_minute or tokens_per_minute:
            wait = 0.0
            async with self.lock:
                current = time.monotonic()
                cutoff = current - 60
                while self.requests and self.requests[0] <= cutoff:
                    self.requests.popleft()
                while self.tokens and self.tokens[0][0] <= cutoff:
                    self.tokens.popleft()
                if requests_per_minute and len(self.requests) >= requests_per_minute:
                    wait = max(wait, 60 - (current - self.requests[0]))
                used_tokens = sum(item[1] for item in self.tokens)
                if tokens_per_minute and used_tokens + tokens > tokens_per_minute and self.tokens:
                    wait = max(wait, 60 - (current - self.tokens[0][0]))
                if wait <= 0:
                    self.requests.append(current)
                    self.tokens.append((current, tokens))
                    return
            await asyncio.sleep(min(max(wait, 0.05), 60))


_GATES: dict[str, _ConnectionGate] = {}


def _gate(config: LLMConfig) -> _ConnectionGate:
    key = config.connection_id or config.base_url
    concurrency = max(1, min(config.max_concurrency, resource_limits().agent_concurrency))
    gate = _GATES.get(key)
    if gate is None:
        gate = _ConnectionGate(concurrency)
        _GATES[key] = gate
    return gate


def _estimate_tokens(messages: list[dict[str, Any]], output_tokens: int) -> int:
    chars = sum(len(str(message.get("content") or "")) for message in messages)
    return max(1, chars // 4) + output_tokens


def _looks_like_json_tool_call(content: Any) -> bool:
    text = str(content or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if lines and lines[-1].strip() == "```" else lines[1:])
    try:
        value = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return False
    return isinstance(value, dict) and isinstance(value.get("tool"), str) and isinstance(
        value.get("arguments", {}), dict
    )


class GatewayRequestError(RuntimeError):
    def __init__(
        self,
        error: GatewayError,
        message: str | None = None,
        secrets: tuple[str, ...] = (),
    ) -> None:
        self.gateway_error = error
        detail = message or error.message or error.kind.value
        for secret in secrets:
            if secret:
                detail = detail.replace(secret, "[redacted]")
        super().__init__(f"Model service returned {error.status_code} ({error.kind.value}): {detail[:600]}")


class OpenAICompatClient:
    def __init__(
        self,
        config: LLMConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        persist_capabilities: bool = True,
    ) -> None:
        self.config = config
        self.transport = transport
        self.persist_capabilities = persist_capabilities
        self._omit_parallel_parameter = False
        self._tool_protocol = self._initial_tool_protocol()

    @property
    def tool_protocol(self) -> ToolProtocol:
        return self._tool_protocol

    def set_tool_protocol(self, protocol: ToolProtocol | str) -> None:
        self._tool_protocol = ToolProtocol(protocol)

    def _initial_tool_protocol(self) -> ToolProtocol:
        configured = ToolProtocol(self.config.tool_protocol)
        if configured != ToolProtocol.auto:
            return configured
        capabilities = load_capabilities(
            self.config.connection_id, self.config.model, self.config.base_url
        )
        preferred = capabilities.get("preferred_protocol")
        if preferred:
            try:
                return ToolProtocol(preferred)
            except ValueError:
                pass
        if self._uses_responses_payload():
            return ToolProtocol.responses_http
        if capabilities.get("native_tools_unstable") or capabilities.get("native_tools") is False:
            return ToolProtocol.json_text
        if capabilities.get("parallel_tools") is False:
            return ToolProtocol.chat_native_serial
        return ToolProtocol.chat_native_parallel

    def _uses_responses_payload(self) -> bool:
        return getattr(self, "_tool_protocol", None) == ToolProtocol.responses_http or urlparse(
            self.config.base_url
        ).path.rstrip("/").endswith("/responses")

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        headers.update(self.config.custom_headers)
        return headers

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        stream: bool = False,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        output_tokens = max_output_tokens or self.config.max_output_tokens
        timeout = httpx.Timeout(self.config.timeout, connect=min(30, self.config.timeout))
        gate = _gate(self.config)
        last_error: Exception | None = None
        if (
            tools
            and not self._uses_responses_payload()
            and self._tool_protocol
            in {ToolProtocol.chat_native_parallel, ToolProtocol.chat_native_serial}
            and has_responses_style_call_ids(messages)
        ):
            self._downgrade_to_json_text(
                "responses-style fc_* call id was returned by a Chat Completions endpoint"
            )
        transient_attempt = 0
        protocol_transitions = 0
        request_headers = self._headers()
        while transient_attempt < 3:
            payload = self._payload(messages, tools, output_tokens, stream)
            try:
                await gate.throttle(
                    self.config.requests_per_minute,
                    self.config.tokens_per_minute,
                    _estimate_tokens(messages, output_tokens),
                )
                async with gate.semaphore:
                    async with httpx.AsyncClient(
                        timeout=timeout, follow_redirects=True, transport=self.transport
                    ) as client:
                        response = await client.post(
                            self.config.base_url, headers=request_headers, json=payload
                        )
                if response.status_code >= 400:
                    error = classify_gateway_error(response)
                    transitioned = self._transition_protocol(error, bool(tools))
                    if transitioned and protocol_transitions < 4:
                        protocol_transitions += 1
                        continue
                    if error.kind == GatewayErrorKind.authentication:
                        raise GatewayRequestError(error, "API authentication failed; check the API key")
                    if error.kind == GatewayErrorKind.model_or_endpoint_not_found:
                        raise GatewayRequestError(error, "API endpoint or model was not found")
                    if error.kind == GatewayErrorKind.context_limit:
                        learned = context_limit_from_error(error.message)
                        if learned and self.config.connection_id:
                            db.execute(
                                "UPDATE connection_profiles SET learned_context_window=?,context_window_source='learned' WHERE id=?",
                                (min(learned, self.config.context_window), self.config.connection_id),
                            )
                        raise GatewayRequestError(
                            error,
                            f"Gateway context limit was exceeded{f'; learned safe limit {learned}' if learned else ''}",
                        )
                    if error.kind in {GatewayErrorKind.rate_limited, GatewayErrorKind.transient}:
                        if transient_attempt < 2:
                            transient_attempt += 1
                            retry_after = response.headers.get("retry-after")
                            try:
                                delay = min(60.0, max(1.0, float(retry_after or 0)))
                            except ValueError:
                                delay = 1.5 * (2 ** (transient_attempt - 1))
                            await asyncio.sleep(delay)
                            continue
                    raise GatewayRequestError(
                        error,
                        secrets=(self.config.api_key, *self.config.custom_headers.values()),
                    )
                try:
                    result = (
                        aggregate_sse_result(
                            response.text, responses_style=self._uses_responses_payload()
                        )
                        if stream
                        else response.json()
                    )
                except (ValueError, json.JSONDecodeError) as exc:
                    raise RuntimeError("Model response is not valid JSON or SSE") from exc
                if self._uses_responses_payload() and not stream:
                    result = normalize_responses_result(result)
                elif self._tool_protocol == ToolProtocol.legacy_functions:
                    result = normalize_legacy_function_result(result)
                if not result.get("choices"):
                    raise RuntimeError("Model response does not contain choices")
                if self._tool_protocol == ToolProtocol.legacy_functions and tools:
                    message = result["choices"][0].get("message") or {}
                    if not message.get("tool_calls") and _looks_like_json_tool_call(
                        message.get("content")
                    ):
                        self._downgrade_to_json_text(
                            "gateway returned a structured JSON tool call instead of Legacy Functions"
                        )
                result["_mas_tool_protocol"] = self._tool_protocol.value
                if self._tool_protocol == ToolProtocol.json_text and tools:
                    result["_mas_tool_protocol_fallback"] = True
                if self._tool_protocol in {
                    ToolProtocol.chat_native_parallel,
                    ToolProtocol.chat_native_serial,
                }:
                    message = result["choices"][0].get("message") or {}
                    if has_responses_style_call_ids([message]):
                        result["_mas_tool_protocol_warning"] = "responses_call_id_on_chat"
                        self._downgrade_to_json_text(
                            "gateway returned a Responses-style fc_* id on Chat Completions"
                        )
                return result
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_error = exc
                transient_attempt += 1
                if transient_attempt < 3:
                    await asyncio.sleep(1.5 * transient_attempt)
        raise RuntimeError(f"Model connection failed: {last_error}")

    def _payload(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        output_tokens: int,
        stream: bool,
    ) -> dict[str, Any]:
        request_messages = messages
        if tools and self._tool_protocol == ToolProtocol.json_text:
            request_messages = messages_for_json_tool_protocol(messages, tools)
        elif self._tool_protocol == ToolProtocol.pure_text:
            request_messages = messages_for_plain_text(messages)

        if self._uses_responses_payload():
            instructions, input_items = responses_input(request_messages)
            payload: dict[str, Any] = {
                "model": self.config.model,
                "input": input_items,
                "temperature": self.config.temperature,
                "max_output_tokens": output_tokens,
                "stream": stream,
            }
            if instructions:
                payload["instructions"] = instructions
            if tools and self._tool_protocol == ToolProtocol.responses_http:
                payload["tools"] = responses_tools(tools)
                payload["tool_choice"] = "auto"
                if not self._omit_parallel_parameter:
                    payload["parallel_tool_calls"] = True
            return payload

        payload = {
            "model": self.config.model,
            "temperature": self.config.temperature,
            "max_tokens": output_tokens,
            "stream": stream,
            "messages": request_messages,
        }
        if tools and self._tool_protocol == ToolProtocol.legacy_functions:
            payload["messages"] = messages_for_legacy_functions(messages)
            payload["functions"] = [tool.get("function") or {} for tool in tools]
            payload["function_call"] = "auto"
        elif tools and self._tool_protocol in {
            ToolProtocol.chat_native_parallel,
            ToolProtocol.chat_native_serial,
        }:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
            if (
                self._tool_protocol == ToolProtocol.chat_native_serial
                and not self._omit_parallel_parameter
            ):
                payload["parallel_tool_calls"] = False
        return payload

    def _transition_protocol(self, error: GatewayError, has_tools: bool) -> bool:
        if not has_tools:
            return False
        if (
            error.kind == GatewayErrorKind.parallel_tools_unsupported
            and self._tool_protocol == ToolProtocol.chat_native_parallel
        ):
            self._tool_protocol = ToolProtocol.chat_native_serial
            self._save_capabilities(
                {
                    "parallel_tools": False,
                    "preferred_protocol": ToolProtocol.chat_native_serial.value,
                    "last_error": gateway_error_dict(error),
                }
            )
            return True
        if (
            error.kind == GatewayErrorKind.parallel_tools_unsupported
            and self._tool_protocol == ToolProtocol.responses_http
            and not self._omit_parallel_parameter
        ):
            self._omit_parallel_parameter = True
            self._save_capabilities(
                {
                    "parallel_tools": False,
                    "preferred_protocol": ToolProtocol.responses_http.value,
                    "last_error": gateway_error_dict(error),
                }
            )
            return True
        if (
            error.kind == GatewayErrorKind.invalid_request
            and self._tool_protocol
            in {ToolProtocol.chat_native_serial, ToolProtocol.responses_http}
            and "parallel_tool_calls" in error.message.lower()
            and not self._omit_parallel_parameter
        ):
            self._omit_parallel_parameter = True
            return True
        if error.kind == GatewayErrorKind.tools_unsupported and self._tool_protocol in {
            ToolProtocol.chat_native_parallel,
            ToolProtocol.chat_native_serial,
        }:
            self._tool_protocol = ToolProtocol.legacy_functions
            self._save_capabilities(
                {
                    "native_tools": False,
                    "preferred_protocol": ToolProtocol.legacy_functions.value,
                    "last_error": gateway_error_dict(error),
                }
            )
            return True
        if error.kind in {
            GatewayErrorKind.tool_continuation_mismatch,
            GatewayErrorKind.tools_unsupported,
        } and self._tool_protocol not in {ToolProtocol.json_text, ToolProtocol.pure_text}:
            self._downgrade_to_json_text(error.message, error)
            return True
        return False

    def _downgrade_to_json_text(
        self, reason: str, error: GatewayError | None = None
    ) -> None:
        self._tool_protocol = ToolProtocol.json_text
        values: dict[str, Any] = {
            "preferred_protocol": ToolProtocol.json_text.value,
            "native_tools_unstable": True,
            "downgrade_reason": reason[:1200],
        }
        if error:
            values["last_error"] = gateway_error_dict(error)
            if error.kind == GatewayErrorKind.tools_unsupported:
                values["native_tools"] = False
        self._save_capabilities(values)

    def _save_capabilities(self, values: dict[str, Any]) -> None:
        if self.persist_capabilities:
            save_capabilities(
                self.config.connection_id, self.config.model, self.config.base_url, values
            )

    async def stream_text(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        payload = self._payload(messages, None, self.config.max_output_tokens, True)
        timeout = httpx.Timeout(self.config.timeout, connect=min(30, self.config.timeout))
        gate = _gate(self.config)
        await gate.throttle(
            self.config.requests_per_minute,
            self.config.tokens_per_minute,
            _estimate_tokens(messages, self.config.max_output_tokens),
        )
        async with gate.semaphore:
            async with httpx.AsyncClient(
                timeout=timeout, follow_redirects=True, transport=self.transport
            ) as client:
                async with client.stream(
                    "POST", self.config.base_url, headers=self._headers(), json=payload
                ) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        error = classify_gateway_error(response)
                        raise GatewayRequestError(
                            error,
                            secrets=(self.config.api_key, *self.config.custom_headers.values()),
                        )
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            event = json.loads(data)
                        except (KeyError, IndexError, json.JSONDecodeError):
                            continue
                        if self._uses_responses_payload():
                            delta = (
                                event.get("delta")
                                if event.get("type") == "response.output_text.delta"
                                else None
                            )
                        else:
                            try:
                                delta = event["choices"][0]["delta"].get("content")
                            except (KeyError, IndexError, TypeError):
                                delta = None
                        if delta:
                            yield str(delta)


async def test_connection(
    config: LLMConfig, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    client = OpenAICompatClient(config, transport, persist_capabilities=False)
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                "Call mas_probe_echo exactly once with sequence 1. "
                "After its result, reply with exactly: TOOL_OK"
            ),
        }
    ]
    try:
        first = await client.complete(
            messages,
            [_PROBE_TOOL],
            max_output_tokens=128,
        )
        calls = _tool_calls(first)
        if len(calls) != 1 or (calls[0].get("function") or {}).get("name") != "mas_probe_echo":
            raise RuntimeError(
                "The model did not request the required tool. This connection cannot run AModeling workflows."
            )
        messages.append(_assistant_message(first))
        messages.append(
            {
                "role": "tool",
                "tool_call_id": calls[0].get("id"),
                "content": '{"sequence":1,"echo":"ok"}',
            }
        )
        second = await client.complete(messages, [_PROBE_TOOL], max_output_tokens=32)
        if _tool_calls(second):
            raise RuntimeError("The model repeated the probe tool instead of accepting its result.")
        content = str(second["choices"][0].get("message", {}).get("content") or "").strip()
        if not content:
            raise RuntimeError("The model accepted a tool request but returned no continuation text.")
    except Exception as exc:
        save_capabilities(
            config.connection_id,
            config.model,
            config.base_url,
            {"tool_roundtrip": False, "tool_roundtrip_error": str(exc)[:600]},
        )
        raise
    save_capabilities(
        config.connection_id,
        config.model,
        config.base_url,
        {
            "tool_roundtrip": True,
            "tool_roundtrip_error": None,
            "preferred_protocol": client.tool_protocol.value,
        },
    )
    return {
        "ok": True,
        "message": f"Tool roundtrip succeeded ({client.tool_protocol.value})",
        "model": config.model,
        "protocol": client.tool_protocol.value,
    }


_PROBE_TOOL = {
    "type": "function",
    "function": {
        "name": "mas_probe_echo",
        "description": "Echo a probe sequence number.",
        "parameters": {
            "type": "object",
            "properties": {"sequence": {"type": "integer"}},
            "required": ["sequence"],
            "additionalProperties": False,
        },
    },
}

_PROBE_SCHEMA_TOOL = {
    "type": "function",
    "function": {
        "name": "mas_probe_schema",
        "description": "Validate nested JSON Schema tool arguments.",
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["strict"]},
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"value": {"type": "integer"}},
                        "required": ["value"],
                        "additionalProperties": False,
                    },
                    "minItems": 2,
                },
            },
            "required": ["mode", "items"],
            "additionalProperties": False,
        },
    },
}


def _tool_calls(result: dict[str, Any]) -> list[dict[str, Any]]:
    choices = result.get("choices") or []
    if not choices:
        return []
    message = choices[0].get("message") or {}
    calls = message.get("tool_calls") or []
    if isinstance(calls, list) and calls:
        return calls
    content = str(message.get("content") or "").strip()
    if content.startswith("```"):
        lines = content.splitlines()
        content = "\n".join(
            lines[1:-1] if lines and lines[-1].strip() == "```" else lines[1:]
        )
    try:
        value = json.loads(content)
    except json.JSONDecodeError:
        return []
    if not isinstance(value, dict) or not isinstance(value.get("tool"), str):
        return []
    arguments = value.get("arguments", {})
    if not isinstance(arguments, dict):
        return []
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return [
        {
            "id": "json_" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:20],
            "type": "function",
            "function": {
                "name": value["tool"],
                "arguments": json.dumps(arguments, ensure_ascii=False, separators=(",", ":")),
            },
        }
    ]


def _assistant_message(result: dict[str, Any]) -> dict[str, Any]:
    message = (result.get("choices") or [{}])[0].get("message") or {}
    output: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
    if message.get("tool_calls"):
        output["tool_calls"] = message["tool_calls"]
    return output


def _check(ok: bool, message: str = "") -> dict[str, Any]:
    return {"ok": ok, "message": message[:600]}


def _claude_messages_url(base_url: str) -> str:
    """Anthropic Messages endpoint from a stored Claude base_url (bare host or /v1)."""
    value = base_url.strip().rstrip("/")
    if value.endswith("/v1/messages"):
        return value
    if value.endswith("/v1"):
        return value + "/messages"
    return value + "/v1/messages"


async def _claude_call(
    url: str, headers: dict[str, str], body: dict[str, Any],
    transport: httpx.AsyncBaseTransport | None, timeout_s: float,
) -> dict[str, Any]:
    """One Anthropic Messages POST. Raises with a classified message on non-2xx."""
    timeout = httpx.Timeout(timeout_s, connect=min(30, timeout_s))
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, transport=transport) as client:
        resp = await client.post(url, headers=headers, json=body)
    if resp.status_code >= 400:
        detail = resp.text[:600]
        raise RuntimeError(f"Anthropic endpoint returned {resp.status_code}: {detail}")
    try:
        return resp.json()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Anthropic response was not JSON: {resp.text[:300]}") from exc


def _claude_blocks(result: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    content = result.get("content")
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == kind]


async def claude_complete(
    config: LLMConfig,
    messages: list[dict[str, str]],
    *,
    max_output_tokens: int | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Single Anthropic Messages completion for non-SDK callers (e.g. the editor).

    OpenAICompatClient speaks only the OpenAI Chat/Responses protocol and POSTs to
    a bare Anthropic host → 405. This routes a Claude-bound config to the real
    Messages endpoint and returns an OpenAI-shaped dict ({"choices":[{"message":
    {"content": ...}}]}) so existing callers need no parsing change. `system`
    role messages become Anthropic's top-level `system` param.
    """
    url = _claude_messages_url(config.base_url)
    headers = {
        "content-type": "application/json",
        "anthropic-version": "2023-06-01",
        **({"x-api-key": config.api_key, "authorization": f"Bearer {config.api_key}"} if config.api_key else {}),
        **dict(config.custom_headers or {}),
    }
    system_parts = [str(m.get("content") or "") for m in messages if m.get("role") == "system"]
    convo = [
        {"role": ("assistant" if m.get("role") == "assistant" else "user"), "content": str(m.get("content") or "")}
        for m in messages
        if m.get("role") != "system"
    ]
    body: dict[str, Any] = {
        "model": config.model,
        "max_tokens": int(max_output_tokens or min(config.max_output_tokens, 32768)),
        "messages": convo or [{"role": "user", "content": ""}],
    }
    if system_parts:
        body["system"] = "\n\n".join(part for part in system_parts if part)
    result = await _claude_call(url, headers, body, transport, float(getattr(config, "timeout", 120) or 120))
    text = "".join(str(b.get("text") or "") for b in _claude_blocks(result, "text"))
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


async def _probe_claude(
    config: LLMConfig, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    """Real Anthropic Messages compatibility probe (text + tool round-trips)."""
    checks: dict[str, dict[str, Any]] = {}
    url = _claude_messages_url(config.base_url)
    headers = {
        "content-type": "application/json",
        "anthropic-version": "2023-06-01",
        **({"x-api-key": config.api_key, "authorization": f"Bearer {config.api_key}"} if config.api_key else {}),
        **dict(config.custom_headers or {}),
    }
    timeout_s = float(getattr(config, "timeout", 120) or 120)
    tool = {
        "name": "mas_probe_echo",
        "description": "Echo the given sequence number back.",
        "input_schema": {"type": "object", "properties": {"sequence": {"type": "integer"}}, "required": ["sequence"]},
    }

    # 1) text
    try:
        r = await _claude_call(url, headers, {
            "model": config.model, "max_tokens": 16,
            "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
        }, transport, timeout_s)
        text = "".join(b.get("text", "") for b in _claude_blocks(r, "text"))
        checks["text"] = _check(True, text or "Connection succeeded")
    except Exception as exc:  # noqa: BLE001
        checks["text"] = _check(False, str(exc))

    # 2) native single tool round-trip (tool_use → tool_result → continuation)
    try:
        first = await _claude_call(url, headers, {
            "model": config.model, "max_tokens": 256, "tools": [tool],
            "tool_choice": {"type": "tool", "name": "mas_probe_echo"},
            "messages": [{"role": "user", "content": "Call mas_probe_echo once with sequence 1."}],
        }, transport, timeout_s)
        uses = _claude_blocks(first, "tool_use")
        if len(uses) != 1 or uses[0].get("name") != "mas_probe_echo":
            raise RuntimeError(f"expected one mas_probe_echo tool_use, got {[u.get('name') for u in uses]}")
        cont = await _claude_call(url, headers, {
            "model": config.model, "max_tokens": 64, "tools": [tool],
            "messages": [
                {"role": "user", "content": "Call mas_probe_echo once with sequence 1."},
                {"role": "assistant", "content": first.get("content") or []},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": uses[0].get("id"), "content": "1"}]},
            ],
        }, transport, timeout_s)
        _ = _claude_blocks(cont, "text")
        checks["native_single_roundtrip"] = _check(True, "tool_use + tool_result continuation accepted")
        checks["effective_tool_roundtrip"] = _check(True, "native Anthropic tool round-trip works")
    except Exception as exc:  # noqa: BLE001
        checks["native_single_roundtrip"] = _check(False, str(exc))
        checks["effective_tool_roundtrip"] = _check(False, str(exc))

    return await _finalize_claude_probe(config, checks, tool, url, headers, timeout_s, transport)


async def _finalize_claude_probe(
    config: LLMConfig, checks: dict[str, dict[str, Any]], tool: dict[str, Any],
    url: str, headers: dict[str, str], timeout_s: float,
    transport: httpx.AsyncBaseTransport | None,
) -> dict[str, Any]:
    native_ok = bool(checks.get("native_single_roundtrip", {}).get("ok"))

    # parallel tool use (Anthropic can emit multiple tool_use blocks in one turn)
    if native_ok:
        try:
            r = await _claude_call(url, headers, {
                "model": config.model, "max_tokens": 512, "tools": [tool],
                "messages": [{"role": "user", "content": "Call mas_probe_echo twice, once with sequence 1 and once with sequence 2, in a single turn."}],
            }, transport, timeout_s)
            n = len(_claude_blocks(r, "tool_use"))
            checks["native_parallel_2"] = _check(n >= 2, f"{n} tool_use block(s) in one turn")
        except Exception as exc:  # noqa: BLE001
            checks["native_parallel_2"] = _check(False, str(exc))

        # nested strict JSON input_schema
        schema_tool = {
            "name": "mas_probe_schema", "description": "Accept nested strict items.",
            "input_schema": {"type": "object", "properties": {
                "mode": {"type": "string"},
                "items": {"type": "array", "items": {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]}},
            }, "required": ["mode", "items"]},
        }
        try:
            r = await _claude_call(url, headers, {
                "model": config.model, "max_tokens": 256, "tools": [schema_tool],
                "tool_choice": {"type": "tool", "name": "mas_probe_schema"},
                "messages": [{"role": "user", "content": "Call mas_probe_schema once with mode strict and items values 1 and 2."}],
            }, transport, timeout_s)
            uses = _claude_blocks(r, "tool_use")
            ok = len(uses) == 1 and isinstance(uses[0].get("input"), dict) and "items" in (uses[0].get("input") or {})
            checks["json_schema"] = _check(bool(ok), "nested schema accepted" if ok else "schema tool_use missing/invalid")
        except Exception as exc:  # noqa: BLE001
            checks["json_schema"] = _check(False, str(exc))
    else:
        for k in ("native_parallel_2", "json_schema"):
            checks[k] = _check(False, "skipped: native tool round-trip failed")

    native_tools = native_ok
    parallel_tools = bool(checks.get("native_parallel_2", {}).get("ok"))
    capabilities = save_capabilities(
        config.connection_id, config.model, config.base_url,
        {
            "native_tools": native_tools,
            "parallel_tools": parallel_tools,
            "multi_round_tools": native_tools,
            "large_tool_results": native_tools,  # Anthropic accepts large tool_result; not separately stressed here
            "json_schema": bool(checks.get("json_schema", {}).get("ok")),
            "streamed_tool_arguments": native_tools,  # SDK path streams; not separately probed
            "preferred_protocol": ToolProtocol.chat_native_parallel.value if parallel_tools else ToolProtocol.chat_native_serial.value,
            "native_tools_unstable": not native_tools,
            "tool_roundtrip": bool(checks.get("effective_tool_roundtrip", {}).get("ok")),
            "provider_protocol": "anthropic_messages",
            "checks": checks,
        },
    )
    return {
        "ok": bool(checks.get("text", {}).get("ok") and checks.get("effective_tool_roundtrip", {}).get("ok")),
        "message": (
            checks.get("effective_tool_roundtrip", {}).get("message")
            if checks.get("text", {}).get("ok")
            else checks.get("text", {}).get("message")
        ),
        "model": config.model,
        "endpoint": _claude_messages_url(config.base_url),
        "preferred_protocol": capabilities.get("preferred_protocol"),
        "checks": checks,
        "capabilities": capabilities,
    }


async def probe_connection(
    config: LLMConfig, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    """Run an end-to-end compatibility probe without executing external tools."""
    # Claude/Anthropic endpoints speak the Messages API (POST {base}/v1/messages
    # with x-api-key + anthropic-version), NOT OpenAI Chat Completions. The
    # OpenAICompatClient below would POST to the bare host with a Bearer/Chat
    # payload → nginx 405 / protocol mismatch. Route Claude to a real Anthropic
    # probe so the panel shows genuine capability results.
    if str(getattr(config, "provider_group", "") or "").lower() == "claude":
        return await _probe_claude(config, transport)
    checks: dict[str, dict[str, Any]] = {}
    plain_client = OpenAICompatClient(config, transport, persist_capabilities=False)
    try:
        result = await plain_client.complete(
            [{"role": "user", "content": "Reply with exactly: OK"}],
            max_output_tokens=16,
        )
        content = str(result["choices"][0].get("message", {}).get("content") or "")
        checks["text"] = _check(True, content or "Connection succeeded")
    except Exception as exc:
        checks["text"] = _check(False, str(exc))

    try:
        effective = await test_connection(config, transport)
        checks["effective_tool_roundtrip"] = _check(True, effective["message"])
    except Exception as exc:
        checks["effective_tool_roundtrip"] = _check(False, str(exc))

    configured = ToolProtocol(config.tool_protocol)
    if urlparse(config.base_url).path.rstrip("/").endswith("/responses"):
        native_protocol = ToolProtocol.responses_http
    elif configured == ToolProtocol.legacy_functions:
        native_protocol = ToolProtocol.legacy_functions
    else:
        native_protocol = ToolProtocol.chat_native_parallel
    native_config = replace(config, tool_protocol=native_protocol.value)
    single_client = OpenAICompatClient(native_config, transport, persist_capabilities=False)
    try:
        messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": "Call mas_probe_echo exactly once with sequence 1, then confirm completion.",
            }
        ]
        first = await single_client.complete(messages, [_PROBE_TOOL], max_output_tokens=128)
        calls = _tool_calls(first)
        if len(calls) != 1 or first.get("_mas_tool_protocol") == ToolProtocol.json_text.value:
            raise RuntimeError("gateway did not return one native tool call")
        messages.append(_assistant_message(first))
        messages.append(
            {
                "role": "tool",
                "tool_call_id": calls[0].get("id"),
                "content": '{"sequence":1,"echo":"ok"}',
            }
        )
        second = await single_client.complete(messages, [_PROBE_TOOL], max_output_tokens=64)
        if second.get("_mas_tool_protocol") == ToolProtocol.json_text.value:
            raise RuntimeError("native result continuation required JSON fallback")
        checks["native_single_roundtrip"] = _check(True, "native call and result accepted")
    except Exception as exc:
        checks["native_single_roundtrip"] = _check(False, str(exc))

    multi_client = OpenAICompatClient(native_config, transport, persist_capabilities=False)
    try:
        messages = [
            {
                "role": "user",
                "content": (
                    "Run a two-round probe. First call mas_probe_echo with sequence 1. "
                    "After its result call it with sequence 2, then finish."
                ),
            }
        ]
        for sequence in (1, 2):
            result = await multi_client.complete(messages, [_PROBE_TOOL], max_output_tokens=128)
            calls = _tool_calls(result)
            if len(calls) != 1 or result.get("_mas_tool_protocol") == ToolProtocol.json_text.value:
                raise RuntimeError(f"native round {sequence} did not return one tool call")
            messages.append(_assistant_message(result))
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": calls[0].get("id"),
                    "content": json.dumps({"sequence": sequence, "echo": "ok"}),
                }
            )
        final = await multi_client.complete(messages, [_PROBE_TOOL], max_output_tokens=64)
        if final.get("_mas_tool_protocol") == ToolProtocol.json_text.value:
            raise RuntimeError("multi-round native continuation required JSON fallback")
        checks["native_multi_round"] = _check(True, "two result continuations accepted")
    except Exception as exc:
        checks["native_multi_round"] = _check(False, str(exc))

    for count, key, prompt in (
        (2, "native_parallel_2", "In one response call mas_probe_echo two times with sequence 1 and 2."),
        (9, "native_parallel_9", "In one response call mas_probe_echo nine times with sequence 1 through 9."),
    ):
        parallel_client = OpenAICompatClient(native_config, transport, persist_capabilities=False)
        try:
            messages = [{"role": "user", "content": prompt}]
            result = await parallel_client.complete(
                messages, [_PROBE_TOOL], max_output_tokens=1024
            )
            calls = _tool_calls(result)
            if len(calls) != count or result.get("_mas_tool_protocol") == ToolProtocol.json_text.value:
                raise RuntimeError(f"expected {count} native tool calls, received {len(calls)}")
            messages.append(_assistant_message(result))
            for index, call in enumerate(calls, 1):
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "content": json.dumps({"sequence": index, "echo": "ok"}),
                    }
                )
            followup = await parallel_client.complete(
                messages, [_PROBE_TOOL], max_output_tokens=64
            )
            if followup.get("_mas_tool_protocol") == ToolProtocol.json_text.value:
                raise RuntimeError("parallel result continuation required JSON fallback")
            checks[key] = _check(True, f"{count} parallel results accepted")
        except Exception as exc:
            checks[key] = _check(False, str(exc))

    large_client = OpenAICompatClient(native_config, transport, persist_capabilities=False)
    try:
        messages = [
            {
                "role": "user",
                "content": "Run the large-result probe: call mas_probe_echo once with sequence 1, then accept its result.",
            }
        ]
        first = await large_client.complete(messages, [_PROBE_TOOL], max_output_tokens=128)
        calls = _tool_calls(first)
        if len(calls) != 1:
            raise RuntimeError("large-result probe did not return one tool call")
        messages.append(_assistant_message(first))
        messages.append(
            {
                "role": "tool",
                "tool_call_id": calls[0].get("id"),
                "content": json.dumps({"sequence": 1, "payload": "x" * 32768}),
            }
        )
        followup = await large_client.complete(messages, [_PROBE_TOOL], max_output_tokens=64)
        if _tool_calls(followup):
            raise RuntimeError("large tool result was not accepted")
        checks["large_tool_result"] = _check(True, "32 KiB tool result accepted")
    except Exception as exc:
        checks["large_tool_result"] = _check(False, str(exc))

    schema_client = OpenAICompatClient(native_config, transport, persist_capabilities=False)
    try:
        result = await schema_client.complete(
            [
                {
                    "role": "user",
                    "content": (
                        "Call mas_probe_schema once with mode strict and items containing "
                        "values 1 and 2. This is the JSON-Schema probe."
                    ),
                }
            ],
            [_PROBE_SCHEMA_TOOL],
            max_output_tokens=256,
        )
        calls = _tool_calls(result)
        if len(calls) != 1:
            raise RuntimeError("JSON-Schema probe did not return one tool call")
        arguments = json.loads((calls[0].get("function") or {}).get("arguments") or "{}")
        if arguments != {"mode": "strict", "items": [{"value": 1}, {"value": 2}]}:
            raise RuntimeError(f"JSON-Schema arguments differ: {arguments}")
        checks["json_schema"] = _check(True, "nested strict schema accepted")
    except Exception as exc:
        checks["json_schema"] = _check(False, str(exc))

    stream_client = OpenAICompatClient(native_config, transport, persist_capabilities=False)
    try:
        result = await stream_client.complete(
            [
                {
                    "role": "user",
                    "content": "Streaming-arguments probe: call mas_probe_echo once with sequence 1.",
                }
            ],
            [_PROBE_TOOL],
            stream=True,
            max_output_tokens=128,
        )
        calls = _tool_calls(result)
        if len(calls) != 1:
            raise RuntimeError("stream did not yield one complete tool call")
        json.loads((calls[0].get("function") or {}).get("arguments") or "{}")
        checks["streamed_tool_arguments"] = _check(True, "streamed arguments reassembled")
    except Exception as exc:
        checks["streamed_tool_arguments"] = _check(False, str(exc))

    native_tools = checks["native_single_roundtrip"]["ok"] and checks["native_multi_round"]["ok"]
    parallel_tools = bool(
        native_tools
        and checks["native_parallel_2"]["ok"]
        and checks["native_parallel_9"]["ok"]
    )
    if parallel_tools:
        preferred = native_protocol
    elif native_tools:
        preferred = (
            ToolProtocol.chat_native_serial
            if native_protocol == ToolProtocol.chat_native_parallel
            else native_protocol
        )
    else:
        preferred = ToolProtocol.json_text
    capabilities = save_capabilities(
        config.connection_id,
        config.model,
        config.base_url,
        {
            "native_tools": bool(native_tools),
            "parallel_tools": parallel_tools,
            "multi_round_tools": bool(checks["native_multi_round"]["ok"]),
            "large_tool_results": bool(checks["large_tool_result"]["ok"]),
            "json_schema": bool(checks["json_schema"]["ok"]),
            "streamed_tool_arguments": bool(checks["streamed_tool_arguments"]["ok"]),
            "preferred_protocol": preferred.value,
            "native_tools_unstable": not native_tools,
            "tool_roundtrip": bool(checks["effective_tool_roundtrip"]["ok"]),
            "checks": checks,
        },
    )
    return {
        "ok": bool(checks["text"]["ok"] and checks["effective_tool_roundtrip"]["ok"]),
        "message": (
            checks["effective_tool_roundtrip"]["message"]
            if checks["text"]["ok"]
            else checks["text"]["message"]
        ),
        "model": config.model,
        "endpoint": config.base_url,
        "preferred_protocol": preferred.value,
        "checks": checks,
        "capabilities": capabilities,
    }


def connection_capabilities(config: LLMConfig) -> dict[str, Any]:
    return load_capabilities(config.connection_id, config.model, config.base_url)


def reset_connection_capabilities(config: LLMConfig) -> None:
    clear_capabilities(config.connection_id, config.model, config.base_url)
