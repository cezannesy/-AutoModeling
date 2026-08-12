"""Thinking-depth suffixes on model identifiers (`claude-opus-4-8-max`)."""

from __future__ import annotations

import pytest

from amodeling.services.reasoning_effort import base_model, effort_for, split_effort


@pytest.mark.parametrize(
    "model,expected_base,expected_level",
    [
        ("claude-opus-4-8-max", "claude-opus-4-8", "max"),
        ("claude-sonnet-5-xhigh", "claude-sonnet-5", "xhigh"),
        ("gpt-5.1-codex-high", "gpt-5.1-codex", "high"),
        ("deepseek-v3-low", "deepseek-v3", "low"),
        ("o3-minimal", "o3", "minimal"),
        ("claude-haiku-4-5-medium", "claude-haiku-4-5", "medium"),
        # Case and padding are operator typing noise, not meaning.
        ("  claude-opus-4-8-MAX  ", "claude-opus-4-8", "max"),
    ],
)
def test_effort_suffix_is_split_off(model, expected_base, expected_level) -> None:
    assert split_effort(model) == (expected_base, expected_level)


@pytest.mark.parametrize(
    "model",
    [
        "claude-opus-4-8",
        "gpt-4o",
        "claude-sonnet-5",
        # Real name parts that merely look like suffixes must survive intact —
        # truncating these would silently run a different model than requested.
        "gpt-5-mini",
        "gpt-5-nano",
        "gemini-2.5-flash",
        "qwen-max-turbo",
        "llama-3.1-instruct",
        "deepseek-r1-thinking",
        # Degenerate inputs must not raise.
        "",
        None,
        "-max",
    ],
)
def test_models_without_an_effort_suffix_are_untouched(model) -> None:
    expected = (model or "").strip()
    assert split_effort(model) == (expected, None)
    assert base_model(model) == expected
    # No suffix means no effort field is sent at all, so the request keeps the
    # exact shape it had before this feature existed.
    assert effort_for(model, "claude") is None
    assert effort_for(model, "openai") is None


def test_levels_are_clamped_to_what_each_runtime_implements() -> None:
    """The two SDKs accept different level sets, so levels are clamped, not passed.

    Claude: low|medium|high|xhigh|max  ·  Codex: minimal|low|medium|high|xhigh
    """
    # `max` is Claude-only; Codex gets its deepest real level rather than nothing.
    assert effort_for("claude-opus-4-8-max", "claude") == "max"
    assert effort_for("gpt-5-max", "openai") == "xhigh"
    # `minimal` is Codex-only; Claude gets its shallowest real level.
    assert effort_for("o3-minimal", "openai") == "minimal"
    assert effort_for("claude-haiku-4-5-minimal", "claude") == "low"
    # Levels both runtimes implement pass through unchanged.
    for level in ("low", "medium", "high", "xhigh"):
        assert effort_for(f"some-model-{level}", "claude") == level
        assert effort_for(f"some-model-{level}", "openai") == level


def test_payload_omits_effort_unless_requested() -> None:
    """An unsuffixed model must not gain a new request field.

    OpenAI-compatible relays reject unknown fields, so a default must never be
    invented for a run that did not ask for a depth.
    """
    from amodeling.services.llm import LLMConfig
    from amodeling.services.sdk_runtime import _effort_payload

    def config(model: str, group: str) -> LLMConfig:
        return LLMConfig(
            base_url="https://example.invalid/v1", api_key="k", model=model,
            custom_headers={}, provider_group=group,
        )

    assert _effort_payload(config("claude-opus-4-8", "claude")) == {}
    assert _effort_payload(config("gpt-5-mini", "openai")) == {}
    assert _effort_payload(config("claude-opus-4-8-max", "claude")) == {"reasoningEffort": "max"}
    assert _effort_payload(config("gpt-5.1-codex-high", "openai")) == {"reasoningEffort": "high"}
    # Clamped at the boundary between the two level sets.
    assert _effort_payload(config("gpt-5-max", "openai")) == {"reasoningEffort": "xhigh"}


def test_llmconfig_normalizes_the_model_at_construction() -> None:
    """`config.model` must be the real identifier on every construction path.

    ~10 direct-HTTP call sites in llm.py forward `config.model` verbatim, so if the
    suffix survived here the operator would get "unknown model" from all of them.
    """
    from amodeling.services.llm import LLMConfig

    config = LLMConfig(
        base_url="https://example.invalid/v1", api_key="k",
        model="claude-opus-4-8-max", custom_headers={}, provider_group="claude",
    )
    assert config.model == "claude-opus-4-8"
    assert config.reasoning_effort == "max"

    plain = LLMConfig(
        base_url="https://example.invalid/v1", api_key="k",
        model="gpt-5-mini", custom_headers={}, provider_group="openai",
    )
    assert plain.model == "gpt-5-mini"
    assert plain.reasoning_effort == ""

    # `replace()` is used widely on this frozen dataclass; it must stay idempotent
    # rather than re-stripping an already-clean name.
    from dataclasses import replace

    assert replace(config, timeout=60).model == "claude-opus-4-8"
    assert replace(config, timeout=60).reasoning_effort == "max"
