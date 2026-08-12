"""Thinking-depth suffixes on model identifiers.

Operators pick a model by typing its name into a free-text combobox, so the
suffix travels with that name: ``claude-opus-4-8-max`` means "run
``claude-opus-4-8`` at maximum reasoning effort". The suffix is OUR convention,
not part of any provider's model catalogue, so it must be stripped before the
identifier reaches an API — sending ``claude-opus-4-8-max`` as a model would be
rejected as unknown.

Absent a suffix nothing is sent at all: the request goes out exactly as it did
before this feature existed, letting the provider apply its own default. That
matters because relays reject unknown request fields, so a value must never be
invented for a run that did not ask for one.

The two runtimes accept DIFFERENT level sets, so a level is clamped per runtime
rather than passed through:

  Claude Agent SDK  ``options.effort``            low | medium | high | xhigh | max
  Codex SDK         ``ThreadOptions.modelReasoningEffort``
                                                  minimal | low | medium | high | xhigh

``max`` therefore lands as ``xhigh`` on Codex, and ``minimal`` lands as ``low``
on Claude — in both cases the nearest level the runtime actually implements.
"""

from __future__ import annotations

from typing import Final

# Ordered shallowest → deepest; the ordering defines what "nearest" means when a
# level has to be clamped for a runtime that does not implement it.
_LEVELS: Final[tuple[str, ...]] = ("minimal", "low", "medium", "high", "xhigh", "max")

_CLAUDE_LEVELS: Final[frozenset[str]] = frozenset({"low", "medium", "high", "xhigh", "max"})
_CODEX_LEVELS: Final[frozenset[str]] = frozenset({"minimal", "low", "medium", "high", "xhigh"})

# Deliberately NOT aliases: `-mini`, `-nano`, `-turbo`, `-flash`, `-lite`, `-pro`,
# `-thinking`, `-instruct` and friends are real parts of real model names. Only
# tokens that are unambiguously effort levels are recognised, so that
# `gpt-5-mini` keeps its identity and is not silently truncated to `gpt-5`.
_ALIASES: Final[dict[str, str]] = {"xhi": "xhigh", "maximum": "max", "min": "minimal"}


def split_effort(model: str | None) -> tuple[str, str | None]:
    """Split ``model`` into its real identifier and an optional effort level.

    Returns ``(model, None)`` unchanged when there is no effort suffix, which is
    the default path for every model name that does not opt in.
    """
    raw = (model or "").strip()
    if "-" not in raw:
        return raw, None
    head, _, tail = raw.rpartition("-")
    token = tail.strip().lower()
    level = _ALIASES.get(token, token)
    if level not in _LEVELS or not head.strip():
        return raw, None
    return head.strip(), level


def base_model(model: str | None) -> str:
    """The identifier to send to the provider, with any effort suffix removed."""
    return split_effort(model)[0]


def clamp_effort(level: str | None, provider_group: str | None) -> str | None:
    """Clamp an already-parsed ``level`` to what ``provider_group`` implements.

    ``None`` means "send no effort field", preserving the pre-existing request
    shape for runs that never asked for a depth.
    """
    level = (level or "").strip().lower() or None
    level = _ALIASES.get(level or "", level)
    if level is None or level not in _LEVELS:
        return None
    supported = _CLAUDE_LEVELS if (provider_group or "").strip().lower() == "claude" else _CODEX_LEVELS
    if level in supported:
        return level
    # Clamp to the nearest level the runtime implements, searching outward from
    # the requested depth so `max` degrades to `xhigh` rather than to `minimal`.
    index = _LEVELS.index(level)
    for distance in range(1, len(_LEVELS)):
        for candidate in (index - distance, index + distance):
            if 0 <= candidate < len(_LEVELS) and _LEVELS[candidate] in supported:
                return _LEVELS[candidate]
    return None


def effort_for(model: str | None, provider_group: str | None) -> str | None:
    """Convenience wrapper: parse a raw model name, then clamp its level."""
    return clamp_effort(split_effort(model)[1], provider_group)
