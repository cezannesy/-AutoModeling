from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal


ProviderGroup = Literal["openai", "claude"]
ContextWindowSource = Literal["group_default", "detected", "user", "learned"]

OPENAI_DEFAULT_CONTEXT_WINDOW = 270_000
CLAUDE_DEFAULT_CONTEXT_WINDOW = 1_000_000
DEFAULT_TOOL_RESERVE_TOKENS = 16_384
DEFAULT_CONTEXT_SAFETY_TOKENS = 8_192


def normalize_provider_group(value: str | None, model: str | None = None) -> ProviderGroup:
    candidate = (value or "").strip().lower()
    if candidate in {"anthropic", "claude"}:
        return "claude"
    if candidate in {"openai", "codex"}:
        return "openai"
    return "claude" if (model or "").strip().lower().startswith("claude") else "openai"


def default_context_window(provider_group: str | None) -> int:
    return (
        CLAUDE_DEFAULT_CONTEXT_WINDOW
        if normalize_provider_group(provider_group) == "claude"
        else OPENAI_DEFAULT_CONTEXT_WINDOW
    )


def context_limit_from_error(message: str) -> int | None:
    """Extract only an explicitly stated gateway context/window maximum."""
    text = message.lower().replace(",", "")
    patterns = (
        r"(?:maximum|max(?:imum)?)[^\d]{0,40}(\d{4,8})\s*(?:tokens?|context)",
        r"context (?:length|window)[^\d]{0,40}(?:is|of|=)?\s*(\d{4,8})",
        r"supports? (?:up to )?(\d{4,8})\s*tokens?",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            value = int(match.group(1))
            if 16_384 <= value <= 2_000_000:
                return value
    return None


@dataclass(frozen=True)
class ContextWindowPolicy:
    provider_group: ProviderGroup
    configured_window: int
    source: ContextWindowSource
    max_output_tokens: int
    tool_reserve_tokens: int = DEFAULT_TOOL_RESERVE_TOKENS
    safety_tokens: int = DEFAULT_CONTEXT_SAFETY_TOKENS

    @property
    def usable_input_tokens(self) -> int:
        return max(
            16_384,
            self.configured_window
            - self.max_output_tokens
            - self.tool_reserve_tokens
            - self.safety_tokens,
        )

    @property
    def compact_at_tokens(self) -> int:
        return int(self.usable_input_tokens * 0.75)

    @property
    def compact_to_tokens(self) -> int:
        return int(self.usable_input_tokens * 0.50)
