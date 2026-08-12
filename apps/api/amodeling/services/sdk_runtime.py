from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import sys
import uuid
import re
import tempfile
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import urlparse, urlunparse

from ..config import settings
from ..database import db, now
from ..skills import SubagentDefinition, load_skill_manifest
from .llm import LLMConfig, normalize_api_url, resolve_llm_config
from .provider_runtime import context_limit_from_error
from .reasoning_effort import base_model, clamp_effort
from .skill_catalog import compiled_skill
from .policy import policy_for_step
from .workspace_catalog import workspace_catalog
from .execution_config import revision_for_step


CODEX_SDK_VERSION = "0.145.0"
# Bump this contract whenever the host-side provider/transport semantics
# change. Native Codex thread metadata includes its original provider, so an
# old thread must be rebuilt from MAS's local transcript rather than resumed
# under a different transport contract.
CODEX_RUNTIME_VERSION = "0.145.0-mas-http-v5"
CLAUDE_SDK_VERSION = "0.3.218"

_TRANSIENT_REVIEW_ERROR = re.compile(
    r"(?i)(?:\b(?:429|502|503|504|529)\b|bad gateway|service unavailable|gateway timeout|"
    r"upstream_(?:error|request failed)|upstream request failed|stream disconnected|"
    r"connection (?:reset|closed)|temporarily unavailable|SDK runtime stalled: no event|"
    # Anthropic reports capacity pressure as 529/overloaded_error and quota
    # pressure as 429/rate_limit; without these a routine Claude overload ends
    # the whole step instead of retrying the persisted session. The socket-level
    # spellings cover undici/Node transports used by both SDKs.
    r"overloaded_error|rate_limit|too many requests|"
    r"ECONNRESET|ECONNREFUSED|ETIMEDOUT|EPIPE|socket hang up|fetch failed)"
)

# A reviewer is read-only and its completed siblings/candidate are durable, so
# transient gateway failures can be retried much more aggressively without
# repeating model-side effects elsewhere in the workflow.  This is deliberately
# an attempt limit rather than a workflow/step retry limit.
REVIEW_TRANSIENT_MAX_ATTEMPTS = 30
REVIEW_TRANSIENT_MAX_DELAY_SECONDS = 30.0
# The bounded backoff reaches this window before a transient reviewer outage
# can be surfaced as stalled. This is intentionally separate from the SDK's
# own short reconnect attempts.
REVIEW_TRANSIENT_MIN_RETRY_SECONDS = 30.0
REVIEW_OUTPUT_CONTRACT_VERSION = "mas_review_markdown_v1"
ROOT_TRANSIENT_MAX_ATTEMPTS = 30
# A Claude turn can get wedged in a no-progress loop when the CLI receives a
# tool_use whose input JSON it could not parse. The relay sometimes truncates a
# large tool argument mid-stream (observed: a big write_file cut to 29 bytes,
# arriving as {"__unparsedToolInput": {...}} with output_tokens:1,
# stop_reason:null). The CLI rejects it with InputValidationError, feeds that
# back to the model, the model re-emits the same oversized call, and the turn
# spins forever inside ONE turn — no file written, watchdog happy because events
# keep flowing. After this many consecutive unparsed tool_use frames with no
# intervening successful tool result, break the turn so bounded recovery
# (rebuild + chunked-write correction) can engage. Claude-only.
TOOL_INPUT_LOOP_MAX = 3
_TOOL_INPUT_LOOP_MARKER = "MAS tool-input loop"
# Read-only MCP calls normally finish in milliseconds.  Some compatible
# Responses gateways lose the SDK continuation after the MCP server has
# already journalled the result; waiting for the whole model inactivity
# timeout makes every such loss cost five minutes.  This is a continuation
# timeout, not a tool execution or total turn budget.
READ_TOOL_CONTINUATION_TIMEOUT_SECONDS = 30.0
# Ceiling for a SINGLE synchronous MCP tool call that is actively executing
# (tool_started seen, tool_completed not yet). While a tool runs, the SDK emits
# no events, so the model-inactivity window must NOT apply to it: a legitimate
# run_python may run up to its own 600s hard cap (tools.py) with total silence in
# between, and killing it at the 300s inactivity window is a false stall. The
# tool enforces its own timeout, so the watchdog only needs a ceiling ABOVE it to
# still catch a genuinely dead/hung MCP server. 600s cap + margin for
# MCP->host->Python event propagation.
MAX_SYNC_TOOL_SECONDS = 660.0
# Host-side model-inactivity floor. Must stay strictly above the SDK's own
# stream-idle timeout (codex: 300s) plus its short retry window, so a silent
# gateway is detected and retried by the SDK first and the host never interrupts
# a turn the SDK is already recovering. Still well under MAX_SYNC_TOOL_SECONDS so
# a legitimately long tool is unaffected.
SDK_INACTIVITY_FLOOR_SECONDS = 420

# A transport timeout immediately after one of these tools is safe to resume:
# the durable MCP journal contains the complete result and repeating the call
# would only return the same content-addressed read result.
_READ_ONLY_CONTINUATION_TOOLS = {
    "list_files", "read_file", "read_files", "read_file_section", "query_json",
    "artifact_summary", "search_files", "profile_dataset", "query_dataset",
    "web_search", "web_fetch", "scholar_search", "read_document",
    "render_document_page", "extract_document_tables", "ocr_document_page",
}
# Read tools that inject a LARGE vision/binary payload the model must process on
# the next turn. Empirically (managed run srun_fbd51…, MCP log) the model needs
# ~117s to produce its first continuation event after a single render_document_page
# image on a 270k context — far beyond the 30s fast-continuation timeout, which
# was tuned for cheap text reads. Applying the 30s window to these tools misfires:
# it interrupts a healthy-but-slow vision continuation and forces a wasteful
# resume. These use the FULL inactivity window instead; a genuinely lost
# continuation is still recovered via _completed_read_tool_at_stall afterward.
_HEAVY_READ_CONTINUATION_TOOLS = {"render_document_page", "ocr_document_page"}
# The fast 30s continuation watchdog only applies to cheap reads whose result the
# model can consume near-instantly.
_FAST_CONTINUATION_TOOLS = _READ_ONLY_CONTINUATION_TOOLS - _HEAVY_READ_CONTINUATION_TOOLS


def _is_transient_review_error(error: BaseException | str) -> bool:
    return bool(_TRANSIENT_REVIEW_ERROR.search(str(error)))


def _event_tool_name(payload: Any) -> str:
    """Extract the MCP tool name from either runtime's event payload.

    Codex emits ``{"item": {"tool": "read_file"}}``. The Claude SDK forwards its
    raw SDKMessage instead, where a call is a ``tool_use`` content block named
    ``mcp__mas__read_file``. Reading only the Codex shape leaves every Claude
    tool event nameless, which silently disables both the fast-continuation
    watchdog and the lost-read recovery path on that runtime.
    """
    if not isinstance(payload, dict):
        return ""
    item = payload.get("item")
    if isinstance(item, dict):
        name = str(item.get("tool") or item.get("name") or "")
        if name:
            return name.removeprefix("mcp__mas__")
    message = payload.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = str(block.get("name") or "")
                    if name:
                        return name.removeprefix("mcp__mas__")
    return ""


def _completed_read_tool_at_stall(step_run_id: str, error: BaseException | str) -> str | None:
    """Return the durable read tool lost between MCP and the SDK continuation."""
    if "SDK runtime stalled: no event" not in str(error):
        return None
    event = db.one(
        "SELECT re.payload,re.created_at,re.event_type FROM runtime_events re "
        "JOIN agent_session_turns turn ON turn.id=re.turn_id "
        "JOIN agent_sessions session ON session.id=turn.session_id "
        "WHERE session.step_run_id=? AND turn.status='failed' "
        "ORDER BY turn.completed_at DESC,re.id DESC LIMIT 1",
        (step_run_id,),
    )
    if not event or event.get("event_type") not in {"tool_started", "tool_completed"}:
        return None
    try:
        payload = json.loads(str(event.get("payload") or "{}"))
        tool_name = _event_tool_name(payload)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if tool_name not in _READ_ONLY_CONTINUATION_TOOLS:
        return None
    execution = db.one(
        "SELECT id FROM tool_executions WHERE step_run_id=? AND tool_name=? "
        "AND status='completed' AND started_at>=? ORDER BY rowid DESC LIMIT 1",
        (step_run_id, tool_name, event["created_at"]),
    )
    return tool_name if execution else None


def _failed_recoverable_tool_at_stall(
    step_run_id: str, error: BaseException | str,
) -> tuple[str, str] | None:
    """Find a durable business-tool failure after which the SDK went silent."""
    if "SDK runtime stalled: no event" not in str(error):
        return None
    failed_turn = db.one(
        "SELECT started_at FROM agent_session_turns WHERE id=("
        "SELECT turn.id FROM agent_session_turns turn JOIN agent_sessions session "
        "ON session.id=turn.session_id WHERE session.step_run_id=? "
        "AND turn.status='failed' ORDER BY turn.completed_at DESC LIMIT 1)",
        (step_run_id,),
    )
    if not failed_turn:
        return None
    execution = db.one(
        "SELECT tool_name,error_message,result_text FROM tool_executions "
        "WHERE step_run_id=? AND status='failed' AND started_at>=? "
        "ORDER BY rowid DESC LIMIT 1",
        (step_run_id, failed_turn["started_at"]),
    )
    if not execution:
        return None
    tool_name = str(execution.get("tool_name") or "")
    if tool_name not in {"run_python", "write_file", "replace_text", "apply_patch_batch"}:
        return None
    detail = str(execution.get("error_message") or execution.get("result_text") or "tool failed")
    return tool_name, detail[-6000:]


def _event_is_failed_tool_completion(event: dict[str, Any]) -> bool:
    """True when a tool_completed frame reports a CLI-side tool-use error.

    A truncated/unparseable tool call is rejected by the CLI with a
    ``<tool_use_error>InputValidationError...`` result BEFORE the MAS MCP server
    runs, so this never resets the no-progress streak; only a genuinely
    successful tool completion does.
    """
    if event.get("type") != "tool_completed":
        return False
    blob = json.dumps(event.get("payload") or {}, ensure_ascii=False)
    return (
        "tool_use_error" in blob
        or "InputValidationError" in blob
        or "could not be parsed" in blob
    )


def _event_has_unparsed_tool_input(event: dict[str, Any]) -> bool:
    """True when a tool_started frame carries a tool_use the CLI could not parse.

    The Claude SDK wraps an unparseable/truncated tool input as
    ``{"__unparsedToolInput": {...}}`` inside the tool_use ``input``. This is the
    ground-truth signal that a tool call arrived malformed (e.g. a relay
    truncated a large argument mid-stream), independent of any specific tool.
    """
    if event.get("type") != "tool_started":
        return False
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return False
    message = payload.get("message")
    if not isinstance(message, dict):
        return False
    for block in message.get("content") or []:
        if (
            isinstance(block, dict)
            and block.get("type") == "tool_use"
            and isinstance(block.get("input"), dict)
            and "__unparsedToolInput" in block["input"]
        ):
            return True
    return False


async def _interrupt_unresponsive_session(session_id: str | None) -> None:
    if not session_id:
        return
    try:
        await asyncio.wait_for(agent_host.interrupt(session_id), timeout=10.0)
    except Exception:
        # The old Host may itself be unhealthy. The persisted transcript and
        # MCP journal remain authoritative for the replacement turn.
        pass


REVIEW_MARKDOWN_CONTRACT = """Return only Markdown using this exact contract:
# MAS Review
## Summary
<concise overall conclusion>
## Issues
Write `None` when there are no issues. Otherwise repeat this block for every issue:
### Issue P0|P1|P2|P3
- Category: <short category>
- File: <workspace-relative path or N/A>
- Evidence: <specific evidence>
- Suggestion: <specific remediation>
Do not wrap the Markdown in a code fence and do not return JSON."""


def _review_retry_delay(failed_attempt: int) -> float:
    """Bounded exponential backoff with jitter for one failed reviewer turn."""
    base = min(REVIEW_TRANSIENT_MAX_DELAY_SECONDS, float(2 ** min(max(failed_attempt, 0), 5)))
    return base + random.uniform(0.0, min(3.0, base * 0.25))


def _watchdog_wait_seconds(
    in_flight_tool: str | None, pending_read_tool: str | None, inactivity_seconds: float
) -> tuple[float, str]:
    """Pick the next watchdog window without ever time-limiting running work.

    Precedence: an actively-executing tool gets a ceiling ABOVE its own hard cap
    (never killed mid-run); a just-completed cheap read must yield the model's
    next event fast; otherwise the ordinary model-inactivity window applies.
    """
    if in_flight_tool:
        return max(inactivity_seconds, MAX_SYNC_TOOL_SECONDS), f"tool '{in_flight_tool}' still running"
    if pending_read_tool:
        return (
            min(inactivity_seconds, READ_TOOL_CONTINUATION_TIMEOUT_SECONDS),
            f"continuation after read '{pending_read_tool}'",
        )
    return inactivity_seconds, "model inactivity"


async def _run_root_turn_with_reconnect(
    workflow: dict[str, Any],
    step: dict[str, Any],
    prompt: str,
    *,
    role: str,
    allow_completed_candidate_recovery: bool,
) -> dict[str, Any]:
    """Resume one persisted root session through transient gateway outages."""
    workspace = Path(workflow["workspace_dir"])
    manifest = load_skill_manifest(step["skill_name"])
    required_outputs = list(dict.fromkeys([*step["output_files"], *manifest.outputs]))
    last_error: Exception | None = None
    next_prompt = prompt
    # Mutation watermark BEFORE this turn sequence. A terminal-frame/stall
    # salvage is only trusted when this turn actually wrote something past this
    # mark; otherwise a stale declared output from an earlier run would let the
    # salvage path pass a candidate the model never finished (the figure-units
    # loop: read -> stream cut before write -> stale manifest salvaged -> gate
    # fails on missing units -> retry -> repeat).
    mutation_baseline = _mutation_watermark(str(step.get("run_id") or ""))
    for transient_attempt in range(ROOT_TRANSIENT_MAX_ATTEMPTS):
        try:
            return await run_sdk_turn(
                workflow, step, next_prompt, role=role, is_root=True,
            )
        except Exception as exc:
            last_error = exc
            completed_read = _completed_read_tool_at_stall(
                str(step.get("run_id") or ""), exc
            )
            failed_tool = _failed_recoverable_tool_at_stall(
                str(step.get("run_id") or ""), exc
            )
            wrote_this_turn = _mutation_watermark(str(step.get("run_id") or "")) > mutation_baseline
            # A terminal-frame loss OR a pure inactivity stall may be recovered
            # only when the whole declared candidate already exists and every
            # side-effect tool persisted cleanly.  Extending recovery to stalls
            # breaks the "work is done but the gateway never returns the final
            # token" deadlock: the candidate commits and the deterministic gates
            # still validate it.  This is checked before the read/failed-tool
            # resume path so a stale completed-read hint cannot re-loop a turn
            # whose outputs are already complete.
            completed_candidate = (
                allow_completed_candidate_recovery
                and (
                    _recoverable_terminal_stream_disconnect(str(exc))
                    or _is_sdk_inactivity_stall(str(exc))
                )
                # Only salvage if THIS turn advanced the candidate. Without this,
                # a disconnect after read-only work salvages a stale artifact and
                # loops forever on the same deterministic gate failure.
                and wrote_this_turn
                and _required_outputs_exist(workspace, required_outputs)
                and _candidate_ready_for_gates(workspace, step, required_outputs)
                and _candidate_tools_are_safely_persisted(str(step.get("run_id") or ""))
            )
            if completed_candidate or (
                not completed_read and not failed_tool and not _is_transient_review_error(exc)
            ):
                raise
            if completed_read or failed_tool:
                session_row = db.one(
                    "SELECT sdk_session_id FROM agent_sessions WHERE step_run_id=? "
                    "AND role=? AND is_root=1 ORDER BY rowid DESC LIMIT 1",
                    (step.get("run_id"), role),
                ) or {}
                await _interrupt_unresponsive_session(session_row.get("sdk_session_id"))
                if completed_read:
                    next_prompt = (
                        "Resume the interrupted turn from the durable MAS journal. "
                        f"The read-only MCP tool `{completed_read}` already completed successfully; "
                        "reuse its persisted result, do not repeat completed work, and continue with "
                        "the next unfinished action.\n\n" + prompt
                    )
                else:
                    assert failed_tool is not None
                    next_prompt = (
                        "Resume the interrupted turn from the durable MAS journal. "
                        f"The MCP tool `{failed_tool[0]}` completed with this business failure:\n"
                        f"{failed_tool[1]}\n"
                        "Diagnose the model/code/data assumption, revise the candidate using authorized "
                        "tools, and validate again. Do not abandon the step merely because the first "
                        "candidate was infeasible.\n\n" + prompt
                    )
            else:
                # Generic mid-stream transport cut (e.g. the gateway's hard
                # per-request time limit severs a long single generation before
                # response.completed). The persisted session resumes with full
                # context and every prior MCP write is already durable, so tell
                # the model to CONTINUE from where it stopped rather than restart
                # the whole step — otherwise it re-plans from scratch each cut and
                # a large turn may never finish inside one request window.
                session_row = db.one(
                    "SELECT sdk_session_id FROM agent_sessions WHERE step_run_id=? "
                    "AND role=? AND is_root=1 ORDER BY rowid DESC LIMIT 1",
                    (step.get("run_id"), role),
                ) or {}
                await _interrupt_unresponsive_session(session_row.get("sdk_session_id"))
                next_prompt = (
                    "The previous turn was interrupted by a transport timeout before it finished. "
                    "Your earlier tool calls in this session are already persisted in the durable "
                    "MAS journal and workspace — do NOT restart the step or redo completed writes. "
                    "Continue from where you stopped: make the smallest next edit, persist it with a "
                    "tool call promptly, and proceed incrementally.\n\n" + prompt
                )
            if transient_attempt >= ROOT_TRANSIENT_MAX_ATTEMPTS - 1:
                break
            delay = _review_retry_delay(transient_attempt)
            db.add_log(
                workflow["id"], step["skill_name"], "warning",
                f"Root Agent upstream connection is temporarily unavailable; "
                f"retrying the same persisted session in {delay:.1f}s "
                f"({transient_attempt + 2}/{ROOT_TRANSIENT_MAX_ATTEMPTS})",
            )
            await asyncio.sleep(delay)
    assert last_error is not None
    raise last_error


def _agent_host_entry() -> Path:
    configured = os.environ.get("MAS_AGENT_HOST_ENTRY")
    if configured:
        return Path(configured)
    # Source layout: apps/api/amodeling/services -> apps/agent-host.
    # Packaged builds pass MAS_AGENT_HOST_ENTRY explicitly from Electron.
    return Path(__file__).resolve().parents[3] / "agent-host" / "dist" / "index.js"


def _python_command() -> str:
    return str(Path(sys.executable).resolve())


def _effort_payload(config: LLMConfig) -> dict[str, str]:
    """The ``reasoningEffort`` field, or nothing at all.

    Returning an empty dict — rather than an explicit default — keeps the request
    byte-identical to the pre-feature shape for every model name without a depth
    suffix, which matters because OpenAI-compatible relays reject unknown fields.
    """
    # LLMConfig already stripped the suffix from `model`, so re-parsing the name
    # here would find nothing; the level lives on the config.
    effort = clamp_effort(config.reasoning_effort, config.provider_group)
    return {"reasoningEffort": effort} if effort else {}


def _mcp_server_spec(
    workspace: Path,
    skill_name: str,
    outputs: list[str],
    workflow_id: str,
    step_run_id: str,
    definition: SubagentDefinition | None = None,
) -> dict[str, Any]:
    api_dir = Path(__file__).resolve().parents[2]
    bootstrap = (
        "import runpy,sys;"
        f"sys.path.insert(0,{str(api_dir)!r});"
        "runpy.run_module('amodeling.services.mcp_stdio',run_name='__main__')"
    )
    args = [
        "-c", bootstrap, str(workspace), skill_name,
        json.dumps(outputs, ensure_ascii=False),
        workflow_id,
        step_run_id,
    ]
    if definition is not None:
        # Reviewers keep their deliberately narrow declarative tool list, but
        # are also allowed to inspect and diagnose through the shared terminal.
        # This must be passed to the MCP child as well as advertised to the SDK.
        args.append(json.dumps(sorted({*definition.allowed_tools, "run_command"}), ensure_ascii=False))
    return {
        "command": _python_command(),
        "args": args,
        "env": {
            "MAS_DATA_DIR": str(settings.data_dir),
            "MAS_MCP_DEBUG_LOG": str(settings.data_dir / "logs" / f"mcp-{step_run_id}.jsonl"),
            # The figure render tools execute INSIDE this MCP subprocess
            # (render_html_pdf -> figure_render._electron_exe;
            #  render_drawio_pdf -> figure_render._drawio_exe). Forward the two
            # engine locations the desktop set on the backend. Without
            # MAS_ELECTRON_EXE here, _electron_exe() falls back to a dev-only
            # node_modules/.bin/electron path that does not exist in the portable
            # release and raises "未配置 MAS_ELECTRON_EXE" — which is exactly why
            # HTML-to-PDF flowcharts need the desktop-selected render executables.
            # worked. Only forwarded when present, so dev/test runs are unaffected.
            **{
                key: os.environ[key]
                for key in ("MAS_ELECTRON_EXE", "MAS_DRAWIO_EXE")
                if os.environ.get(key)
            },
        },
    }


@dataclass(frozen=True)
class RuntimeSession:
    id: str
    sdk_session_id: str | None
    provider_group: str
    role: str
    is_root: bool


def _native_resume_unavailable(message: str) -> bool:
    value = message.lower()
    resume_terms = ("session", "thread", "conversation", "resume", "previous_response_id")
    missing_terms = (
        "not found", "unknown", "invalid", "expired", "cannot resume",
        "can't resume", "does not exist", "no longer exists",
    )
    return any(term in value for term in resume_terms) and any(
        term in value for term in missing_terms
    )


def _recoverable_terminal_stream_disconnect(message: str) -> bool:
    """Recognize a transport EOF that happened after a useful SDK turn.

    Compatible Responses gateways do not all preserve the final
    ``response.completed`` SSE frame through two streaming proxies.  The
    missing terminal frame must never be treated as success by itself; callers
    may recover only when every declared candidate already exists and all
    persisted side-effect tools completed successfully.  Deterministic gates
    still validate the candidate afterward.
    """
    value = message.lower()
    return (
        "stream disconnected before completion" in value
        or "stream closed before response.completed" in value
    )


def _is_sdk_inactivity_stall(message: str) -> bool:
    """Recognize the watchdog stall raised when the gateway emits no events.

    Unlike a stream EOF, a stall is the gateway going silent for the whole
    inactivity window (commonly on a long final generation that some compatible
    Responses proxies buffer without streaming deltas).  On its own a stall is
    NOT proof of a finished turn, so callers may treat it as recoverable only
    under the same guardrails as a terminal-frame loss: every declared output
    already exists and all persisted side-effect tools completed successfully.
    The deterministic gates still validate the candidate afterward.
    """
    return "sdk runtime stalled: no event" in message.lower()


def _mutation_watermark(step_run_id: str) -> int:
    """Highest rowid of a completed side-effect tool for this step run (0 if none).

    Used to tell whether the CURRENT interrupted turn actually wrote anything,
    versus dying mid-stream after only reads while a STALE declared output from
    an earlier run/attempt still sits in the overlay. Salvaging on stale outputs
    makes the deterministic gate see the old artifact forever (e.g. a manifest
    that still lacks the units the model was about to add), so the run loops:
    fail gate -> retry -> stream dies before the write -> salvage stale -> fail.
    """
    row = db.one(
        "SELECT MAX(rowid) AS value FROM tool_executions WHERE step_run_id=? "
        "AND status='completed' AND tool_name IN "
        "('write_file','replace_text','apply_patch_batch','run_python')",
        (step_run_id,),
    ) or {"value": 0}
    return int(row.get("value") or 0)


# Skills whose prompt tells the root agent to DECLARE completion by writing this
# marker as its final action. A size heuristic cannot tell "finished" from "still
# writing" — a half-written paper can exceed any byte floor — so where a
# declaration protocol exists it is the authority for salvaging a candidate after
# a stall/terminal-frame loss.
_CANDIDATE_READY_MARKERS = {
    "comp-paper-zh": ".mas/run_reports/comp-paper-zh.ready.json",
}


def _candidate_declared_ready(step_run_id: str, skill_name: str) -> bool | None:
    """Did the root agent itself declare the candidate finished this step run?

    Returns None when the skill has no declaration protocol (caller falls back to
    the size heuristic), True when the agent's declaration is the most recent
    mutation, False when it never declared or kept editing afterwards. Requiring
    the marker to be the LATEST mutation is what makes it trustworthy: if the
    agent declared ready and then resumed editing, it was not done after all.
    """
    marker = _CANDIDATE_READY_MARKERS.get(skill_name)
    if not marker:
        return None
    row = db.one(
        "SELECT MAX(rowid) AS value FROM tool_executions WHERE step_run_id=? "
        "AND status='completed' AND tool_name IN ('write_file','replace_text','apply_patch_batch') "
        "AND arguments LIKE ?",
        (step_run_id, f"%{marker}%"),
    ) or {}
    declared_at = int(row.get("value") or 0)
    if declared_at <= 0:
        return False
    return declared_at >= _mutation_watermark(step_run_id)


def _candidate_ready_for_gates(
    workspace: Path, step: dict[str, Any], outputs: list[str]
) -> bool:
    """Whether an interrupted turn's candidate may proceed to the gates.

    Prefers the agent's explicit declaration; falls back to the per-skill output
    floor for skills that have no declaration protocol yet, so their behaviour is
    unchanged.
    """
    declared = _candidate_declared_ready(
        str(step.get("run_id") or ""), str(step.get("skill_name") or "")
    )
    if declared is not None:
        return declared
    return _candidate_looks_substantial(workspace, step, outputs)


def _candidate_looks_substantial(workspace: Path, step: dict[str, Any], outputs: list[str]) -> bool:
    """Per-skill output floor used only where no declaration protocol exists.

    _required_outputs_exist only proves a declared file exists and is non-empty,
    and the paper/code skills now persist INCREMENTALLY (a small skeleton lands
    within seconds so a mid-stream cut cannot lose everything), so that test
    starts passing almost immediately. Without a floor, a later stall would
    salvage a 2 KB skeleton as a complete candidate and fail the gates for
    nothing. This is a backstop, not proof of completion.
    """
    from .quality import MIN_BYTES

    minimum = MIN_BYTES.get(str(step.get("skill_name") or ""), 0)
    if minimum <= 0:
        return True
    total = 0
    for relative in outputs:
        if any(token in relative for token in ("*", "?", "[")):
            total += sum(path.stat().st_size for path in workspace.glob(relative) if path.is_file())
            continue
        target = workspace / relative.rstrip("/")
        if target.is_file():
            total += target.stat().st_size
    return total >= minimum


def _candidate_tools_are_safely_persisted(step_run_id: str) -> bool:
    pending = db.one(
        "SELECT COUNT(*) AS value FROM tool_executions WHERE step_run_id=? "
        "AND status NOT IN ('completed','failed')",
        (step_run_id,),
    ) or {"value": 0}
    failed_mutations = db.one(
        "SELECT COUNT(*) AS value FROM tool_executions WHERE step_run_id=? "
        "AND status='failed' AND tool_name IN "
        "('write_file','replace_text','apply_patch_batch','run_python')",
        (step_run_id,),
    ) or {"value": 0}
    return int(pending["value"] or 0) == 0 and int(failed_mutations["value"] or 0) == 0


class AgentHostClient:
    def __init__(self) -> None:
        self.process: asyncio.subprocess.Process | None = None
        self._requests: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._reader: asyncio.Task[None] | None = None
        self._stderr_reader: asyncio.Task[None] | None = None
        self._stderr_tail: list[str] = []
        self._write_lock = asyncio.Lock()
        # Multiple fixed reviewers can arrive here concurrently. Without a
        # startup lock both calls may spawn a Host, then attach both readers to
        # the second process and leave the first request waiting forever.
        self._process_lock = asyncio.Lock()
        self._capabilities: dict[str, Any] | None = None

    async def _ensure_process(self) -> None:
        if self.process and self.process.returncode is None:
            return
        async with self._process_lock:
            if self.process and self.process.returncode is None:
                return
            entry = _agent_host_entry()
            if not entry.is_file():
                raise RuntimeError("Agent Host is not built; run pnpm build:agent-host")
            process = await asyncio.create_subprocess_exec(
                os.environ.get("MAS_NODE_BINARY", "node"), str(entry),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ},
                # Each stdout line is one JSON event. A tool_completed event
                # embeds the full (double-JSON-escaped, and duplicated into
                # structuredContent) tool result, so a large read_files /
                # query_json result easily exceeds asyncio's 64 KiB default
                # readline buffer. Without this, readline() raises ValueError,
                # the reader task dies, and the entire event stream goes silent
                # while Codex keeps running against the gateway. 256 MiB gives
                # generous headroom over the 64 MiB managed-request body cap.
                limit=256 * 1024 * 1024,
            )
            self.process = process
            # Bind reader tasks to this exact process. Never dereference the
            # mutable ``self.process`` from a task scheduled later.
            self._reader = asyncio.create_task(self._read_stdout(process))
            self._stderr_reader = asyncio.create_task(self._drain_stderr(process))

    async def _read_stdout(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdout
        # A single oversized or malformed line must never kill the reader: if
        # this task dies, every in-flight and future turn stops receiving
        # events while Codex keeps running against the gateway (the UI then
        # freezes mid-tool while upstream logs keep advancing). readline()
        # itself can raise ValueError/LimitOverrunError when a line exceeds the
        # buffer, so the read is guarded too — we skip past the bad line and
        # keep serving the stream instead of tearing it down.
        while True:
            try:
                line = await process.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError) as exc:
                # A line longer than the configured buffer. asyncio's readline()
                # already advances/clears its own buffer before re-raising as
                # ValueError, so we only need to record the drop and keep
                # serving the stream rather than tearing the whole channel down.
                self._stderr_tail.append(f"agent-host stdout line dropped: {exc}")
                del self._stderr_tail[:-50]
                continue
            except Exception as exc:  # transport closed / process gone
                self._stderr_tail.append(f"agent-host stdout reader stopped: {exc}")
                del self._stderr_tail[:-50]
                return
            if not line:
                return
            try:
                event = json.loads(line)
                queue = self._requests.get(str(event.get("requestId") or ""))
                if queue:
                    await queue.put(event)
            except json.JSONDecodeError:
                continue

    async def _drain_stderr(self, process: asyncio.subprocess.Process) -> None:
        """Drain the child pipe so SDK diagnostics can never deadlock the host."""
        assert process.stderr
        while line := await process.stderr.readline():
            value = line.decode(errors="replace").strip()
            if value:
                self._stderr_tail.append(value)
                del self._stderr_tail[:-50]

    async def request(self, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        await self._ensure_process()
        request_id = str(payload.setdefault("requestId", uuid.uuid4().hex))
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._requests[request_id] = queue
        assert self.process and self.process.stdin
        async with self._write_lock:
            self.process.stdin.write(
                (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
            )
            await self.process.stdin.drain()
        try:
            inactivity_seconds = max(
                30.0,
                float(payload.get("inactivityTimeoutMs") or 600_000) / 1000.0,
            )
            pending_read_tool: str | None = None
            in_flight_tool: str | None = None
            while True:
                # Three distinct waits, never a blanket model-inactivity kill of
                # running work:
                #  - a tool is actively executing (started, not completed): allow
                #    its full run under MAX_SYNC_TOOL_SECONDS. The tool enforces
                #    its own timeout; the watchdog only guards a dead MCP server.
                #  - a cheap read just completed: the model's next event must come
                #    fast (30s) or the durable result is resumed.
                #  - otherwise: the ordinary model-inactivity window.
                wait_seconds, wait_reason = _watchdog_wait_seconds(
                    in_flight_tool, pending_read_tool, inactivity_seconds
                )
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=wait_seconds)
                except asyncio.TimeoutError as exc:
                    # Persist a fuller stderr window (not just the last line) so a
                    # stall is diagnosable after the fact instead of NULL.
                    tail = " | ".join(self._stderr_tail[-8:]) if self._stderr_tail else "no diagnostics"
                    detail = f"{wait_reason}; {tail}"
                    raise RuntimeError(
                        f"SDK runtime stalled: no event for {wait_seconds:.0f}s ({detail})"
                    ) from exc
                event_type = str(event.get("type") or "")
                event_payload = event.get("payload") or {}
                tool_name = _event_tool_name(event_payload)
                if event_type == "tool_started":
                    # A tool is now executing; suspend the model-inactivity window
                    # for it (any tool, not just reads) so long synchronous work
                    # like run_python is never killed mid-execution.
                    in_flight_tool = tool_name or "tool"
                    pending_read_tool = None
                elif event_type == "tool_completed":
                    # Claude's tool_result block carries only tool_use_id, never
                    # the name, so fall back to the tool this turn started.
                    completed_tool = tool_name or in_flight_tool or ""
                    in_flight_tool = None
                    # Only cheap reads arm the 30s fast-continuation watchdog. Heavy
                    # image/OCR reads (large vision payloads) legitimately take far
                    # longer for the model's first continuation event, so they fall
                    # through to the full inactivity window instead.
                    pending_read_tool = completed_tool if completed_tool in _FAST_CONTINUATION_TOOLS else None
                elif event_type in {"turn_completed", "turn_failed", "session_interrupted"}:
                    pending_read_tool = None
                    in_flight_tool = None
                elif pending_read_tool:
                    # Any reasoning, assistant text, or next tool request proves
                    # that control returned to the model.
                    pending_read_tool = None
                yield event
                if event.get("type") in {"turn_completed", "turn_failed", "session_interrupted", "capabilities"}:
                    break
        finally:
            self._requests.pop(request_id, None)

    async def interrupt(self, session_id: str) -> None:
        async for _event in self.request({"action": "interrupt", "sessionId": session_id}):
            pass

    async def capabilities(self) -> dict[str, Any]:
        if self._capabilities is not None:
            return self._capabilities
        async for event in self.request({"action": "capabilities"}):
            value = event.get("payload") or {}
            self._capabilities = value if isinstance(value, dict) else {}
        return self._capabilities or {}

    async def close(self) -> None:
        process = self.process
        self.process = None
        if not process or process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
        if self._reader and not self._reader.done():
            self._reader.cancel()
        if self._stderr_reader and not self._stderr_reader.done():
            self._stderr_reader.cancel()
        self._requests.clear()


agent_host = AgentHostClient()


def sdk_provider_base_url(config: LLMConfig) -> str:
    """Return an API base for SDKs that append their own endpoint path.

    The ordinary MAS transport stores a concrete Chat or Responses endpoint.
    Codex SDK passes its value to ``openai_base_url`` and then appends
    ``/responses`` itself, so forwarding the concrete endpoint would produce
    invalid paths such as ``/chat/completions/responses``.
    """
    value = str(config.base_url).strip().rstrip("/")
    if config.provider_group != "openai":
        return value
    parsed = urlparse(value)
    path = parsed.path.rstrip("/")
    for suffix in ("/chat/completions", "/responses"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    if not path:
        path = "/v1"
    return urlunparse(parsed._replace(path=path, params="", query="", fragment=""))


def _successful_tool_completion(event: dict[str, Any], tool_name: str) -> bool:
    if event.get("type") != "tool_completed":
        return False
    event_payload = event.get("payload") or {}
    if tool_name not in json.dumps(event_payload, ensure_ascii=False):
        return False
    item = event_payload.get("item") if isinstance(event_payload, dict) else None
    return not (
        isinstance(item, dict)
        and (item.get("status") == "failed" or bool(item.get("error")))
    )


async def probe_sdk_connection(config: LLMConfig) -> dict[str, Any]:
    capabilities = await agent_host.capabilities()
    runtime_capabilities = capabilities.get(config.provider_group) or {}
    probe_entry = _agent_host_entry().with_name("probe-mcp.js")
    if not probe_entry.is_file():
        raise RuntimeError("SDK probe MCP is not built")
    saw_successful_tool = False
    completed = False
    temporary = tempfile.mkdtemp(prefix="mas-sdk-probe-")
    try:
        payload = {
            "action": "run", "providerGroup": config.provider_group,
            "runtimeVersion": str(runtime_capabilities.get("version") or "unknown"),
            "workingDirectory": temporary, "model": base_model(config.model),
            "baseUrl": sdk_provider_base_url(config), "apiKey": config.api_key,
            "prompt": (
                "Call the mas_probe_echo MCP tool exactly once with sequence 1. "
                "After receiving its result, reply exactly TOOL_OK."
            ),
            "role": "connection_probe", "isRoot": True,
            "mcpServer": {
                "command": os.environ.get("MAS_NODE_BINARY", "node"),
                "args": [str(probe_entry)], "env": {"ELECTRON_RUN_AS_NODE": "1"},
            },
            "mcpToolNames": ["mas_probe_echo"],
            "subagents": [],
        }
        async for event in agent_host.request(payload):
            if _successful_tool_completion(event, "mas_probe_echo"):
                saw_successful_tool = True
            if event.get("type") == "turn_failed":
                message = str((event.get("payload") or {}).get("message") or "SDK tool probe failed")
                raise RuntimeError(message)
            if event.get("type") == "turn_completed":
                completed = True
    finally:
        # Codex/Claude SDK helpers can retain a Windows cwd/file handle for a
        # short period after the terminal event. Probe cleanup must never turn
        # a successful protocol result into a false connection failure.
        try:
            shutil.rmtree(temporary)
        except OSError:
            pass
    if not saw_successful_tool or not completed:
        raise RuntimeError(
            "SDK runtime did not complete the required MCP tool roundtrip; this connection cannot run formal workflows"
        )
    return {
        **runtime_capabilities,
        "provider_group": config.provider_group,
        "tool_roundtrip_supported": True,
        "sdk_protocol_probe_pending": False,
    }


def runtime_enabled(workflow: dict[str, Any]) -> bool:
    runtime = str(workflow.get("agent_runtime") or "")
    provider = str(workflow.get("provider_group") or "openai")
    expected = "claude_sdk" if provider == "claude" else "codex_sdk"
    return runtime == expected


def runtime_requested(workflow: dict[str, Any]) -> bool:
    return runtime_enabled(workflow)


def _session_row(
    workflow: dict[str, Any], step: dict[str, Any], role: str, is_root: bool
) -> dict[str, Any] | None:
    return db.one(
        "SELECT * FROM agent_sessions WHERE workflow_id=? AND step_run_id=? AND role=? "
        "AND is_root=? ORDER BY created_at DESC LIMIT 1",
        (workflow["id"], step.get("run_id"), role, int(is_root)),
    )


def _ensure_session(
    workflow: dict[str, Any], step: dict[str, Any], role: str, is_root: bool,
    config: LLMConfig, parent_session_id: str | None = None,
) -> dict[str, Any]:
    existing = _session_row(workflow, step, role, is_root)
    if existing:
        if (
            config.provider_group == "openai"
            and str(existing.get("runtime_version") or "") != CODEX_RUNTIME_VERSION
        ):
            db.execute(
                "UPDATE agent_sessions SET sdk_session_id=NULL,runtime_version=?,"
                "state='interrupted',resume_count=resume_count+1,updated_at=? WHERE id=?",
                (CODEX_RUNTIME_VERSION, now(), existing["id"]),
            )
            existing = db.one("SELECT * FROM agent_sessions WHERE id=?", (existing["id"],)) or existing
            db.append_event(
                workflow["id"], "sdk_transport_contract_migrated",
                payload={
                    "session_id": existing["id"],
                    "provider_group": "openai",
                    "runtime_version": CODEX_RUNTIME_VERSION,
                },
                workflow_run_id=step.get("workflow_run_id"), step_run_id=step.get("run_id"),
            )
        return existing
    manifest = load_skill_manifest(step["skill_name"])
    policy_material = {
        "read": manifest.read_globs, "write": manifest.write_globs,
        "execute": manifest.execute_globs, "tools": manifest.required_tools,
    }
    policy_hash = hashlib.sha256(
        json.dumps(policy_material, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    session_id = f"session_{uuid.uuid4().hex}"
    timestamp = now()
    runtime_type = "claude_sdk" if config.provider_group == "claude" else "codex_sdk"
    runtime_version = CLAUDE_SDK_VERSION if config.provider_group == "claude" else CODEX_RUNTIME_VERSION
    db.execute(
        """INSERT INTO agent_sessions(
               id,workflow_id,workflow_run_id,step_run_id,provider_group,runtime_type,
               runtime_version,role,is_root,parent_session_id,model_id,skill_name,skill_version,
               policy_hash,context_window,context_window_source,capability_snapshot,state,
               created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'created',?,?)""",
        (
            session_id, workflow["id"], step.get("workflow_run_id"), step.get("run_id"),
            config.provider_group, runtime_type, runtime_version, role, int(is_root), parent_session_id,
            config.model, step["skill_name"], manifest.version, policy_hash, config.context_window,
            config.context_window_source,
            json.dumps(compiled_skill(step["skill_name"], config.provider_group), ensure_ascii=False),
            timestamp, timestamp,
        ),
    )
    return db.one("SELECT * FROM agent_sessions WHERE id=?", (session_id,)) or {}


def _record_event(
    workflow_id: str, session_id: str, turn_id: str | None, event: dict[str, Any]
) -> None:
    payload_raw = event.get("payload") or {}
    # Claude with includePartialMessages emits a per-token `stream_event` partial
    # for every thinking/text delta — thousands per turn (one live step had 2405).
    # They carry no text or tool information beyond the final `assistant` message,
    # and they exist only to drive the inactivity watchdog, which runs INSIDE
    # agent_host.request() UPSTREAM of this consumer — so the heartbeat is
    # unaffected by skipping them here. Persisting each one bloated runtime_events /
    # event_log and spammed the agent panel with thousands of "已输出新内容" lines.
    # Skip DB persistence of pure partial frames. Codex NEVER emits `stream_event`
    # (its assistant_delta is a complete agent_message item), so the codex path is
    # unaffected — the guard keys on the raw provider payload type, not the MAS type.
    if isinstance(payload_raw, dict):
        _ptype = payload_raw.get("type")
        # Also drop the Claude `system/thinking_tokens` token-estimate ping — it is
        # emitted many times per reasoning turn (a second flood alongside
        # stream_event) and carries no durable content. Keep every other system
        # frame (init, api_retry, compact_boundary, hook_response). Codex emits
        # neither stream_event nor system/thinking_tokens, so this guard is inert
        # for the codex path.
        if _ptype == "stream_event" or (
            _ptype == "system" and payload_raw.get("subtype") == "thinking_tokens"
        ):
            return
    event_type = str(event.get("type") or "runtime_event")
    event_origin = str(event.get("origin") or "mas_runtime")
    db.execute(
        "INSERT INTO runtime_events(workflow_id,session_id,turn_id,event_type,event_origin,payload,created_at,step_run_id) "
        "VALUES(?,?,?,?,?,?,?,(SELECT step_run_id FROM agent_sessions WHERE id=?))",
        (
            workflow_id, session_id, turn_id, event_type,
            event_origin,
            json.dumps(event.get("payload") or {}, ensure_ascii=False), now(), session_id,
        ),
    )
    sdk_id = event.get("sessionId")
    if sdk_id:
        db.execute(
            "UPDATE agent_sessions SET sdk_session_id=?,state='running',event_cursor=event_cursor+1,updated_at=? WHERE id=?",
            (str(sdk_id), now(), session_id),
        )
    db.append_event(
        workflow_id,
        event_type,
        payload={
            "session_id": session_id,
            "turn_id": turn_id,
            "origin": event_origin,
            "provider_group": event.get("providerGroup"),
        },
        step_run_id=(db.one("SELECT step_run_id FROM agent_sessions WHERE id=?", (session_id,)) or {}).get("step_run_id"),
    )


async def run_sdk_turn(
    workflow: dict[str, Any], step: dict[str, Any], prompt: str, *, role: str, is_root: bool,
    definition: SubagentDefinition | None = None, parent_session_id: str | None = None,
    _native_resume_retry: bool = False,
) -> dict[str, Any]:
    from .lifecycle import lifecycle

    execution_revision_id = revision_for_step(step)
    config = resolve_llm_config(
        step["skill_name"], role, execution_revision_id=execution_revision_id,
    )
    expected_group = str(workflow.get("provider_group") or "openai")
    if config.provider_group != expected_group:
        raise RuntimeError(
            f"Workflow provider group is {expected_group}, but role {role} is bound to {config.provider_group}"
        )
    capabilities = await agent_host.capabilities()
    runtime_capabilities = capabilities.get(config.provider_group) or {}
    if not isinstance(runtime_capabilities, dict) or not runtime_capabilities.get("mcp"):
        raise RuntimeError(f"{config.provider_group} SDK Runtime does not provide required MCP tools")
    runtime_type = "claude_sdk" if config.provider_group == "claude" else "codex_sdk"
    db.execute(
        "INSERT INTO runtime_capability_snapshots(id,provider_group,runtime_type,runtime_version,capabilities,created_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
        (
            f"cap_{config.provider_group}_{runtime_capabilities.get('version')}",
            config.provider_group, runtime_type, str(runtime_capabilities.get("version") or "unknown"),
            json.dumps(runtime_capabilities, ensure_ascii=False), now(),
        ),
    )
    session = _ensure_session(workflow, step, role, is_root, config, parent_session_id)
    turn_no_row = db.one(
        "SELECT COALESCE(MAX(turn_no),0)+1 AS value FROM agent_session_turns WHERE session_id=?",
        (session["id"],),
    ) or {"value": 1}
    turn_id = f"turn_{uuid.uuid4().hex}"
    input_hash = (
        f"session:{session['id']}:turn:{int(turn_no_row['value'])}:"
        f"step-run:{step.get('run_id') or 'none'}"
    )
    timestamp = now()
    # A replacement turn owns this logical session.  Close any turn left in
    # ``running`` by a lost SDK continuation and reactivate the session before
    # publishing the new turn, so the UI and recovery code never disagree.
    with db._write_lock, db.connect() as conn:
        conn.execute(
            "UPDATE agent_session_turns SET status='interrupted',completed_at=? "
            "WHERE session_id=? AND status='running'",
            (timestamp, session["id"]),
        )
        conn.execute(
            "UPDATE agent_sessions SET state='running',updated_at=? WHERE id=?",
            (timestamp, session["id"]),
        )
        conn.execute(
            """INSERT INTO agent_session_turns(
               id,session_id,turn_no,status,input_hash,started_at,request_id,
               execution_config_revision_id,connection_id,model_id)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                turn_id, session["id"], int(turn_no_row["value"]), "running", input_hash, timestamp,
                turn_id, execution_revision_id, config.connection_id, config.model,
            ),
        )
    if not _native_resume_retry:
        from .continuation import append_message

        append_message(
            str(workflow["id"]), str(step.get("run_id") or ""), turn_id,
            {"role": "user", "content": prompt}, session_id=str(session["id"]),
        )
    manifest = load_skill_manifest(step["skill_name"])
    # SDK native file/shell tools see only an empty per-session directory. The
    # actual overlay is reachable exclusively through the policy-enforcing MCP.
    sdk_cwd = settings.data_dir / "sdk-sessions" / str(session["id"])
    sdk_cwd.mkdir(parents=True, exist_ok=True)
    # Fixed reviewers are scheduled exactly once by ``run_subagent_phase``.
    # Do not expose Claude's Agent tool to the root turn as that would permit
    # the model to start the same reviewer early (and then have the core start
    # it again at the declared phase).  A scheduled Claude reviewer is still a
    # native AgentDefinition through ``agentDefinition`` below.
    subagents: list[dict[str, Any]] = []
    payload: dict[str, Any] = {
        "action": "run", "providerGroup": config.provider_group,
        "runtimeVersion": session["runtime_version"], "sessionId": session.get("sdk_session_id"),
        # A `-max`/`-high`/... suffix is OUR thinking-depth convention, not part of
        # any provider catalogue, so the identifier is stripped before it travels.
        "workingDirectory": str(sdk_cwd), "model": base_model(config.model),
        "baseUrl": sdk_provider_base_url(config), "apiKey": config.api_key, "prompt": prompt,
        # The SDK's own stream-idle timeout is 300s (codex
        # DEFAULT_STREAM_IDLE_TIMEOUT_MS) and it then runs its own stream
        # retries. A host-side window of the SAME 300s (LLMConfig.timeout
        # defaults to 300 on the managed path) makes both fire in the same
        # instant: the host interrupts and rebuilds from transcript while the
        # SDK's own retry is still streaming, so two generations race and the
        # abandoned one keeps billing. Keep the host window strictly outside the
        # SDK's idle+retry envelope so the SDK always owns a stall first.
        "inactivityTimeoutMs": max(SDK_INACTIVITY_FLOOR_SECONDS, int(config.timeout)) * 1000,
        # Custom gateway model names are not expected to exist in the SDK's
        # built-in catalog.  MAS's verified/user/learned profile is the source
        # of truth and is passed explicitly for every OpenAI model alias.
        "contextWindow": int(config.context_window),
        "contextWindowSource": str(config.context_window_source),
        "maxOutputTokens": int(config.max_output_tokens),
        "role": role, "isRoot": is_root,
        # Omitted entirely when no depth was requested, so an unsuffixed model keeps
        # the exact request shape it had before this feature (relays reject unknown
        # fields, so a default must never be invented here).
        **_effort_payload(config),
        "mcpServer": _mcp_server_spec(
            Path(workflow["workspace_dir"]), step["skill_name"], list(step["output_files"]),
            str(workflow["id"]), str(step.get("run_id") or ""), definition
        ),
        "mcpToolNames": sorted({*definition.allowed_tools, "run_command"}) if definition is not None else list(
            policy_for_step(step["skill_name"], step.get("output_files") or ()).allowed_tools
        ),
        "subagents": subagents,
    }
    if definition is not None:
        if config.provider_group == "claude":
            payload["agentDefinition"] = {
                "id": definition.id, "displayName": definition.display_name,
                "description": definition.instructions or definition.display_name,
                "instructions": definition.instructions or f"Perform the {definition.display_name} role read-only.",
                "allowedTools": sorted({*definition.allowed_tools, "run_command"}),
                "readOnly": True,
            }
    final: dict[str, Any] = {}
    text_parts: list[str] = []
    result_text: str = ""
    reported_usage: dict[str, Any] = {}
    model_ticket = lifecycle.before_model(
        workflow["id"], name=f"{config.provider_group}:{role}", step_run_id=step.get("run_id")
    )
    db.append_event(
        workflow["id"],
        "subagent_declared" if not is_root else "root_agent_declared",
        payload={
            "session_id": session["id"], "role": role,
            "runtime_kind": (
                "claude_native_subagent" if not is_root and config.provider_group == "claude"
                else "codex_declared_thread" if not is_root else session["runtime_type"]
            ),
            "origin": "sdk_native" if not is_root and config.provider_group == "claude" else "mas_runtime",
        },
        workflow_run_id=step.get("workflow_run_id"), step_run_id=step.get("run_id"),
    )
    model_span_closed = False
    unparsed_tool_streak = 0
    try:
        async for event in agent_host.request(payload):
            _record_event(workflow["id"], session["id"], turn_id, event)
            final = event
            payload_value = event.get("payload") or {}
            # No-progress loop guard (Claude only). Count consecutive tool calls the
            # CLI could not parse; reset only on a genuinely successful tool result.
            # Past the threshold the turn is wedged, so interrupt the live session and
            # raise a distinct error that bounded recovery below rebuilds fresh with
            # chunked-write guidance.
            if config.provider_group == "claude":
                if _event_has_unparsed_tool_input(event):
                    unparsed_tool_streak += 1
                    if unparsed_tool_streak >= TOOL_INPUT_LOOP_MAX:
                        await _interrupt_unresponsive_session(session.get("sdk_session_id"))
                        raise RuntimeError(
                            f"{_TOOL_INPUT_LOOP_MARKER}: {unparsed_tool_streak} consecutive "
                            "tool calls arrived with unparseable input (likely a truncated "
                            "large tool argument); breaking the turn for fresh-rebuild recovery"
                        )
                elif event.get("type") == "tool_completed" and not _event_is_failed_tool_completion(event):
                    # A genuinely successful tool result is real progress. Note the
                    # SAME truncated assistant frame also surfaces as assistant_delta,
                    # so resetting on assistant_delta would defeat the counter — only
                    # a clean tool completion clears the streak.
                    unparsed_tool_streak = 0
            if event.get("type") == "usage_reported" and isinstance(payload_value, dict):
                reported_usage = payload_value
            if event.get("type") == "assistant_delta":
                if isinstance(payload_value, dict):
                    item = payload_value.get("item")
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        text_parts.append(item["text"])
                    message = payload_value.get("message")
                    if isinstance(message, dict):
                        for block in message.get("content") or []:
                            if isinstance(block, dict) and isinstance(block.get("text"), str):
                                text_parts.append(block["text"])
            if event.get("type") == "turn_completed" and isinstance(payload_value, dict):
                # Claude emits the FINAL text twice: once as the terminal `assistant`
                # message (captured above via assistant_delta) and once here as
                # `result`. Appending both doubled every Claude turn's text, which
                # silently broke reviewers — a doubled "## Issues\nNone" no longer
                # matches the None fast-path nor has a `### Issue` heading, so
                # _parse_review returned None and the workflow hard-crashed on the
                # review contract. Keep `result` only as a FALLBACK (used when the
                # stream produced no assistant text). Codex has no `result` string,
                # so its behavior is unchanged.
                if isinstance(payload_value.get("result"), str):
                    result_text = payload_value["result"]
                structured = payload_value.get("structured_output")
                if structured is not None:
                    text_parts.append(json.dumps(structured, ensure_ascii=False))
            if event.get("type") == "turn_failed":
                pv = event.get("payload") or {}
                detail = str(pv.get("message") or "").strip()
                # Codex reports its failure text in `payload.message` (error event)
                # or `payload.error.message` (turn.failed); reading `message` matches
                # the long-standing behavior, so leave the codex path byte-identical.
                # ONLY Claude needs the richer fallback: its `result` frame carries no
                # `message`, and the real cause (e.g. a relay "Upstream request
                # failed") arrives as the errored turn's assistant text or in
                # subtype/api_error_status. Build the richest message available so the
                # transient classifier can match and recovery/retry engages instead of
                # a generic "SDK turn failed".
                if not detail and config.provider_group == "claude":
                    api_status = pv.get("api_error_status")
                    detail = " ".join(
                        part for part in (
                            str(pv.get("subtype") or ""),
                            f"api_error_status={api_status}" if api_status is not None else "",
                            "\n".join(text_parts).strip(),
                        ) if part
                    ).strip()
                raise RuntimeError(detail or "SDK turn failed")
        output_hash = f"runtime-event:{int(session.get('event_cursor') or 0)}"
        db.execute(
            "UPDATE agent_session_turns SET status='completed',output_hash=?,usage=?,completed_at=? WHERE id=?",
            (output_hash, json.dumps(reported_usage, ensure_ascii=False), now(), turn_id),
        )
        db.execute(
            "UPDATE agent_sessions SET state='active',updated_at=? WHERE id=?", (now(), session["id"]),
        )
        text = "\n".join(text_parts).strip() or result_text.strip()
        if text:
            from .continuation import append_message

            append_message(
                str(workflow["id"]), str(step.get("run_id") or ""), turn_id,
                {"role": "assistant", "content": text}, usage=reported_usage,
                session_id=str(session["id"]),
            )
        lifecycle.after_model(
            model_ticket,
            status="completed",
            counters={"runtime_events": int(session.get("event_cursor") or 0)},
            evidence={"turn_id": turn_id, "usage": reported_usage},
        )
        model_span_closed = True
        return {"session": session, "event": final, "turn_id": turn_id, "text": text}
    except Exception as exc:
        stalled = "SDK runtime stalled:" in str(exc)
        db.execute(
            "UPDATE agent_session_turns SET status='failed',completed_at=? WHERE id=?", (now(), turn_id),
        )
        db.execute(
            "UPDATE agent_sessions SET state=?,updated_at=? WHERE id=?",
            ("stalled" if stalled else "interrupted", now(), session["id"]),
        )
        if stalled:
            db.append_event(
                workflow["id"], "agent_stalled",
                payload={"session_id": session["id"], "role": role, "reason": str(exc)},
                workflow_run_id=step.get("workflow_run_id"), step_run_id=step.get("run_id"),
            )
        if not model_span_closed:
            lifecycle.after_model(model_ticket, status="failed", evidence={"turn_id": turn_id})
        learned = context_limit_from_error(str(exc))
        if learned and config.connection_id not in {"managed", ""}:
            db.execute(
                "UPDATE connection_profiles SET learned_context_window=?,context_window_source='learned' WHERE id=?",
                (min(learned, config.context_window), config.connection_id),
            )
        # A Claude native `resume` against a relay gateway is unreliable: the CLI
        # replays the local transcript but sends NO real request upstream — the
        # retried turn shows input_tokens=0 / duration_api_ms=0 and the upstream
        # never sees it, so every transient retry is a 2-minute no-op. Codex's
        # thread.resumeThread does not have this problem, so keep it on native
        # resume; only Claude must rebuild fresh on a transient upstream error.
        claude_resume_is_noop = (
            config.provider_group == "claude"
            and _is_transient_review_error(str(exc))
        )
        # A wedged tool-input loop (relay truncated a large tool argument). Rebuild
        # fresh and steer the model to write in small chunks so the argument never
        # gets large enough to be truncated again. Claude-only; bounded once by
        # _native_resume_retry so a still-looping rebuilt turn fails cleanly instead
        # of spinning forever.
        tool_input_loop = (
            config.provider_group == "claude"
            and _TOOL_INPUT_LOOP_MARKER in str(exc)
        )
        if (
            session.get("sdk_session_id")
            and not _native_resume_retry
            and (
                _native_resume_unavailable(str(exc))
                or stalled
                or claude_resume_is_noop
                or tool_input_loop
            )
        ):
            # Rebuild a FRESH thread from the durable local transcript instead of
            # resuming the native session. Three cases need this:
            #  - the gateway reports the session/thread is gone (_native_resume_
            #    unavailable), or
            #  - the turn STALLED: an inactivity stall means we already aborted the
            #    in-flight thread, and resuming that aborted Responses thread yields
            #    a broken event stream — the model keeps running MCP tools but its
            #    SDK events never stream back, so the watchdog goes blind and burns
            #    a full window every retry (observed: resumed turns had MCP tool
            #    executions but ZERO runtime_events). A fresh startThread from the
            #    transcript streams cleanly (as the first turn did), so recovery can
            #    actually see progress. Guarded by _native_resume_retry so a rebuilt
            #    turn never rebuilds again in a loop.
            #  - a Claude transient upstream error on a RESUMED session: native
            #    resume sends nothing upstream (0 tokens), so retrying the resume is
            #    futile; rebuild fresh so the retry actually reaches the model.
            from .continuation import reconstruction_brief

            db.execute(
                "UPDATE agent_sessions SET sdk_session_id=NULL,state='interrupted',"
                "resume_count=resume_count+1,updated_at=? WHERE id=?",
                (now(), session["id"]),
            )
            brief = reconstruction_brief(
                str(workflow["id"]), str(step.get("run_id") or ""),
                session_id=str(session["id"]),
            )
            db.append_event(
                workflow["id"], "session_rebuilt_from_local_events",
                payload={
                    "session_id": session["id"], "role": role, "failed_turn_id": turn_id,
                    "reason": (
                        "tool_input_loop" if tool_input_loop
                        else "inactivity_stall" if stalled
                        else "claude_resume_noop" if claude_resume_is_noop
                        else "native_resume_unavailable"
                    ),
                },
                workflow_run_id=step.get("workflow_run_id"), step_run_id=step.get("run_id"),
            )
            # When the failure was a truncated large tool argument, prepend an
            # explicit chunked-write correction so the rebuilt turn does not simply
            # re-emit the same oversized call and re-trigger the loop.
            correction = (
                (
                    "IMPORTANT — your previous attempts failed because a large tool "
                    "argument was truncated in transit and rejected as unparseable. "
                    "Do NOT write a big file in one call. Instead: first create the "
                    "file with a short `write_file` (skeleton/first section only), then "
                    "append each remaining section with a separate small `replace_text` "
                    "or `apply_patch_batch` call. Keep every single tool argument small.\n\n"
                )
                if tool_input_loop
                else ""
            )
            return await run_sdk_turn(
                workflow, step, f"{brief}\n\n{correction}Current requested action:\n{prompt}",
                role=role, is_root=is_root, definition=definition,
                parent_session_id=parent_session_id, _native_resume_retry=True,
            )
        if stalled:
            # Convert an inactivity timeout into the workflow engine's recoverable
            # state. Import here to avoid coupling the SDK adapter at module load.
            from .workflow_engine import WorkflowStalledError

            raise WorkflowStalledError(str(exc)) from exc
        raise


def _required_outputs_exist(workspace: Path, outputs: list[str]) -> bool:
    for relative in outputs:
        if any(token in relative for token in ("*", "?", "[")):
            if not any(path.is_file() and path.stat().st_size > 0 for path in workspace.glob(relative)):
                return False
            continue
        target = workspace / relative.rstrip("/")
        if relative.endswith("/"):
            if not target.is_dir() or not any(target.iterdir()):
                return False
        elif not target.is_file() or target.stat().st_size <= 0:
            return False
    return True


def _root_prompt(workflow: dict[str, Any], step: dict[str, Any]) -> str:
    compiled = compiled_skill(step["skill_name"], str(workflow.get("provider_group") or "openai"))
    from .skill_triggers import capability_brief

    capabilities = capability_brief(workflow, step)
    pending_row = db.one(
        "SELECT pending_action FROM step_runs WHERE id=?", (step.get("run_id"),)
    ) if step.get("run_id") else None
    pending_action = str((pending_row or {}).get("pending_action") or "").strip()
    revision = db.one(
        "SELECT * FROM step_revisions WHERE workflow_id=? AND step_name=? "
        "AND status IN ('pending','running') ORDER BY revision_no DESC LIMIT 1",
        (workflow["id"], step["skill_name"]),
    )
    revision_instruction = ""
    if revision and revision.get("action") == "auto_compile_repair":
        # The compiler rejected the last build for a content reason the
        # deterministic preprocessor could not fix. Fix the LaTeX source
        # incrementally — do NOT rewrite the paper — targeting exactly the
        # compiler's findings. The next compile pass is the verification, so no
        # revision-evidence JSON is required here.
        revision_instruction = (
            "\nThe compiled paper was REJECTED by the delivery gate for issues the automatic "
            "typesetting pass could not fix. You must fix the LaTeX SOURCE so it compiles clean, "
            "editing incrementally — do not rewrite finished sections or discard valid content.\n"
            "Address exactly these compiler findings, then finish:\n"
            f"{str(revision.get('feedback') or '').strip()}\n"
            "The full compiler report is available at `paper/COMPILE_REPORT.md` in the workspace — "
            "read it first for the exact error locations before editing.\n"
            "Typical fixes: split or transpose an over-wide table (or move it to an appendix and "
            "reference it), break an unbreakable long token/inline set, replace a missing figure "
            "reference or regenerate the figure, define or remove an undefined \\ref/\\cite, and "
            "trim content that overflows the page/quota. Preserve every verified number and citation. "
            "No revision-evidence file is needed; the recompile verifies your fix.\n"
        )
    elif revision:
        feedback_items = db.all(
            "SELECT feedback_text FROM checkpoint_feedback WHERE revision_id=? ORDER BY item_order",
            (revision["id"],),
        )
        feedback_values = [str(item.get("feedback_text") or "").strip() for item in feedback_items]
        revision_instruction = (
            "\nThe user explicitly requested a revision at the human checkpoint. "
            "Treat every item below as required, change the candidate as needed, and do not "
            "reuse the pre-feedback candidate as final.\n"
            f"Revision ID: {revision['id']}\n"
            f"Feedback items: {json.dumps(feedback_values, ensure_ascii=False)}\n"
            f"Before finishing, write `.mas/revisions/{revision['id']}.json` containing the same "
            "revision_id and one item per exact feedback string. Each item must contain status "
            "(satisfied, infeasible, or unresolved), reason, and non-empty workspace-relative "
            "file/line or execution evidence. A status other than satisfied keeps the revision open.\n"
        )
    recovery_instruction = (
        "\nResumable business issue to resolve before completion:\n" + pending_action
        if pending_action else ""
    )
    quota_instruction = _run_quota_brief(workflow, step)
    return (
        "You are the sole write-authorized root agent for this AModeling workflow step. "
        "Use only the MAS MCP tools. Do not use native shell, file, or network tools. "
        "Write all required candidate artifacts into the provided overlay workspace. "
        "A turn ending does not complete the step: deterministic gates run afterward.\n\n"
        f"Workflow: {workflow['title']}\nTemplate: {workflow['template']}\n"
        f"Required outputs: {json.dumps(step['output_files'], ensure_ascii=False)}\n"
        f"Stage policy: {json.dumps({key: compiled[key] for key in ('required_tools','read_globs','write_globs','execute_globs','failure_conditions')}, ensure_ascii=False)}\n\n"
        f"{capabilities}{quota_instruction}{recovery_instruction}{revision_instruction}\n\n"
        f"Skill instructions:\n{compiled['instructions']}"
    )


def _run_quota_brief(workflow: dict[str, Any], step: dict[str, Any]) -> str:
    """Inject THIS run's real, user-chosen quotas + custom requirements.

    Skill bodies used to hardcode "15-20 pages"; now the page range, figure/table
    minimums and the user's free-text requirements are surfaced per run so the
    agent writes to what the user actually selected instead of a baked-in number.
    Only shown to the writer/analysis/modeling steps that can act on it.
    """
    skill = str(step.get("skill_name") or "")
    is_figure = skill.startswith("paper-figure")
    if not (skill.startswith("comp-paper") or is_figure or skill in {"comp-prob-analysis", "comp-modeling", "comp-code"}):
        return ""
    params = workflow.get("params") or {}
    parts: list[str] = []
    if skill.startswith("comp-paper"):
        min_pages = params.get("main_matter_min_pages")
        max_pages = params.get("main_matter_max_pages", params.get("max_pages"))
        if min_pages and max_pages:
            parts.append(
                f"正文页数目标：{min_pages}–{max_pages} 页（附录不计入）。这是本次运行的用户设定，"
                "以此为准，不要沿用技能文本中的任何固定页数。"
            )
        min_figures = params.get("min_figures")
        min_tables = params.get("min_tables")
        if min_figures:
            parts.append(f"至少 {min_figures} 张有效数据图（每张需 JSON 数据来源）。")
        if min_tables:
            parts.append(f"至少 {min_tables} 张有效数据表（每张需标题、单位或 N/A、来源、标签、正文引用）。")
    elif is_figure:
        # The figure agent must produce AT LEAST the run's data-figure quota, or the
        # downstream document_quota gate ("cited data figures: X; required: N") loops
        # forever. Skill bodies used to hardcode "5"; surface the user's real number.
        min_figures = params.get("min_figures")
        if min_figures:
            parts.append(
                f"本次运行要求正文至少 {min_figures} 张有效数据图，因此本步骤必须生成并在 "
                f"figures/manifest.json 登记**不少于 {min_figures} 张**逻辑数据图（每张带非空 "
                "source_json_paths、真实文件、稳定 figure_id），另加至少 1 张带可编辑源的流程/架构图。"
                "不要沿用技能文本里的固定数字（如“5 张”）——以此处的数量为准，宁多勿少。"
            )
    # Custom requirements: previously only written to a file the agent had to
    # discover. Surface a bounded excerpt directly so it is never missed.
    requirements = str(params.get("custom_requirements") or "").strip()
    if requirements:
        excerpt = requirements[:1500]
        parts.append("用户额外要求（务必满足）：\n" + excerpt)
    if not parts:
        return ""
    return "\n本次运行的交付配额与要求：\n- " + "\n- ".join(parts) + "\n"


def _definition_hash(skill_name: str, definition: SubagentDefinition) -> str:
    material = {"skill": skill_name, **definition.__dict__}
    return hashlib.sha256(json.dumps(material, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _effective_subagent_phase(definition: SubagentDefinition) -> str:
    # Only true data/availability preflight runs before candidate generation.
    # Historical ``post_candidate`` declarations are normalized to post-gate so
    # expensive reviewers never inspect a draft that failed cheap deterministic gates.
    return "pre_candidate" if definition.phase == "pre_candidate" else "post_gate"


def sync_subagent_definitions(skill_name: str) -> list[dict[str, Any]]:
    manifest = load_skill_manifest(skill_name)
    rows: list[dict[str, Any]] = []
    for definition in manifest.subagents:
        # Definitions are immutable per Skill version. A role whose definition
        # is unchanged across two Skill releases must still receive a distinct
        # primary key, otherwise the new (skill, version, role) row collides
        # with the historical row's id before the composite upsert can run.
        identity = hashlib.sha256(
            f"{skill_name}\0{manifest.version}\0{_definition_hash(skill_name, definition)}".encode()
        ).hexdigest()
        definition_id = f"subdef_{identity[:24]}"
        db.execute(
            """INSERT INTO subagent_definitions(
                   id,skill_name,skill_version,role,display_name,phase,required,read_only,
                   allowed_tools,output_schema,definition_hash,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(skill_name,skill_version,role) DO UPDATE SET
                   display_name=excluded.display_name,phase=excluded.phase,required=excluded.required,
                   read_only=excluded.read_only,allowed_tools=excluded.allowed_tools,
                   output_schema=excluded.output_schema,definition_hash=excluded.definition_hash""",
            (
                definition_id, skill_name, manifest.version, definition.id, definition.display_name,
                _effective_subagent_phase(definition), int(definition.required), int(definition.read_only),
                json.dumps(definition.allowed_tools, ensure_ascii=False), definition.output_format,
                _definition_hash(skill_name, definition), now(),
            ),
        )
        row = db.one(
            "SELECT * FROM subagent_definitions WHERE skill_name=? AND skill_version=? AND role=?",
            (skill_name, manifest.version, definition.id),
        )
        if row:
            rows.append(row)
    return rows


def _readable_input_digest(workflow: dict[str, Any], step: dict[str, Any]) -> str:
    workspace = Path(workflow["workspace_dir"])
    policy = policy_for_step(step["skill_name"], step["output_files"])
    return workspace_catalog.input_version_key(str(workflow["id"]), workspace, policy)


def _subagent_input_hash(
    workflow: dict[str, Any], step: dict[str, Any], definition: SubagentDefinition,
    readable_digest: str, root_session_id: str,
) -> str:
    root_turn = db.one(
        "SELECT MAX(turn_no) AS id FROM agent_session_turns WHERE session_id=? "
        "AND status='completed'",
        (root_session_id,),
    ) or {}
    tool_execution = db.one(
        "SELECT MAX(rowid) AS id FROM tool_executions WHERE step_run_id=? AND status='completed' "
        "AND tool_name IN ('write_file','replace_text','apply_patch_batch','run_python')",
        (step.get("run_id"),),
    ) or {}
    material = {
        "workflow": workflow["id"], "step_run": step.get("run_id"),
        "role": definition.id, "definition": _definition_hash(step["skill_name"], definition),
        "readable_digest": readable_digest,
        "context_window": (workflow.get("runtime_snapshot") or {}).get("context_window"),
        "root_turn_version": int(root_turn.get("id") or 0),
        "tool_execution_version": int(tool_execution.get("id") or 0),
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def _parse_review(text: str) -> dict[str, Any] | None:
    """Parse the fixed human-readable review contract into internal records.

    JSON remains readable only for already-persisted legacy cache entries. New
    reviewer turns are instructed to emit Markdown and are never sent an API
    Structured Outputs schema.
    """
    source = text.strip()
    if not source:
        return None
    try:
        legacy = json.loads(source)
    except json.JSONDecodeError:
        legacy = None
    if isinstance(legacy, dict) and isinstance(legacy.get("issues"), list):
        return legacy

    # A model sometimes repeats the whole review (two "# MAS Review" blocks). Cut
    # to the first block so a duplicate tail cannot be swallowed into the Issues
    # body (which would fail both the None fast-path and the ### Issue parse).
    repeat = re.search(r"(?im)^#\s+MAS Review\s*$", source)
    if repeat:
        second = re.search(r"(?im)^#\s+MAS Review\s*$", source[repeat.end():])
        if second:
            source = source[: repeat.end() + second.start()].strip()
    summary_match = re.search(
        r"(?ims)^##\s+Summary\s*$\s*(.*?)(?=^##\s+Issues\s*$)", source
    )
    # Stop the Issues body at a repeated top-level header so a duplicated review
    # (or trailing repeat of Summary/Issues) is not captured into issues_body.
    issues_match = re.search(
        r"(?ims)^##\s+Issues\s*$\s*(.*?)(?=^#\s+MAS Review\s*$|^##\s+Summary\s*$|\Z)",
        source,
    )
    if not summary_match or not issues_match:
        return None
    summary = summary_match.group(1).strip()
    issues_body = issues_match.group(1).strip()
    if not summary:
        return None
    if re.fullmatch(r"(?is)(?:none|no issues)[.!\s]*", issues_body):
        return {"summary": summary, "issues": [], "review_markdown": source}

    headings = list(re.finditer(r"(?im)^###\s+Issue\s+(P[0-3])\s*$", issues_body))
    if not headings:
        return None
    issues: list[dict[str, Any]] = []
    for index, heading in enumerate(headings):
        block = issues_body[heading.end() : headings[index + 1].start() if index + 1 < len(headings) else None]
        fields: dict[str, str] = {}
        for key in ("Category", "File", "Evidence", "Suggestion"):
            match = re.search(
                rf"(?ims)^-\s*{key}:\s*(.*?)(?=^-\s*(?:Category|File|Evidence|Suggestion):|\Z)",
                block,
            )
            if match:
                fields[key] = match.group(1).strip()
        if any(not fields.get(key) for key in ("Category", "File", "Evidence", "Suggestion")):
            return None
        file_path = fields["File"]
        issues.append(
            {
                "severity": heading.group(1).upper(),
                "category": fields["Category"],
                "file_path": None if file_path.lower() in {"n/a", "none", "null"} else file_path,
                "evidence": fields["Evidence"],
                "suggestion": fields["Suggestion"],
            }
        )
    return {"summary": summary, "issues": issues, "review_markdown": source}


def _store_review_issues(
    workflow_id: str, result: dict[str, Any], source_run_id: str
) -> None:
    for raw in result.get("issues") or []:
        if not isinstance(raw, dict):
            continue
        severity = str(raw.get("severity") or "P2")
        if severity not in {"P0", "P1", "P2", "P3"}:
            severity = "P2"
        db.execute(
            """INSERT INTO quality_issues(
                   id,workflow_id,round,category,severity,status,file_path,evidence,
                   suggestion,created_at)
               VALUES(?,?,0,?,?,'open',?,?,?,?)""",
            (
                f"issue_{uuid.uuid4().hex}", workflow_id,
                str(raw.get("category") or "sdk_review"), severity,
                str(raw.get("file_path") or "") or None,
                str(raw.get("evidence") or f"Review {source_run_id} reported an issue"),
                str(raw.get("suggestion") or ""), now(),
            ),
        )


def _persist_review_markdown(
    workflow_id: str,
    step_run_id: str | None,
    role: str,
    run_id: str,
    markdown: str,
) -> str:
    """Persist the human-readable review outside the formal artifact tree.

    Reviewers remain read-only: this is a deterministic-core journal write to
    ``.mas/reviews`` rather than an MCP workspace write.  The immutable report
    survives pause/restart and can be rendered directly by the UI, while the
    normalized issue records continue to drive gates and repair.
    """
    row = db.one("SELECT workspace_dir FROM workflows WHERE id=?", (workflow_id,))
    if not row or not row.get("workspace_dir"):
        raise RuntimeError(f"Workflow {workflow_id} has no persisted workspace")
    safe_role = re.sub(r"[^A-Za-z0-9_.-]+", "_", role).strip("._") or "reviewer"
    safe_run = re.sub(r"[^A-Za-z0-9_.-]+", "_", run_id).strip("._") or uuid.uuid4().hex
    safe_step = re.sub(r"[^A-Za-z0-9_.-]+", "_", step_run_id or "unbound").strip("._")
    relative = Path(".mas") / "reviews" / safe_step / f"{safe_role}.{safe_run}.md"
    target = Path(str(row["workspace_dir"])) / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(markdown.rstrip() + "\n", encoding="utf-8")
    os.replace(temporary, target)
    return relative.as_posix()


async def run_subagent_phase(
    workflow: dict[str, Any], step: dict[str, Any], phase: str, root_session_id: str
) -> list[dict[str, Any]]:
    manifest = load_skill_manifest(step["skill_name"])
    sync_subagent_definitions(step["skill_name"])
    # Fast mode runs only "core" reviewers (hard-defect: citation, layout, code,
    # numerical, model); it drops "enhanced" polish reviewers (scientific,
    # competition, assumption). Strict mode runs everything. This is what makes
    # fast mode genuinely cheaper — the UI's promise — instead of merely
    # downgrading two findings.
    fast_mode = str((workflow.get("params") or {}).get("validation_mode", "strict")).lower() == "fast"
    definitions = [
        item for item in manifest.subagents
        if _effective_subagent_phase(item) == phase
        and not (fast_mode and getattr(item, "tier", "core") == "enhanced")
    ]
    if not definitions:
        return []
    # A process/database failure after the model returned may leave only the
    # journal row marked running. A new phase invocation owns recovery, so
    # retire those stale rows before scheduling the missing reviewers.
    db.execute(
        "UPDATE subagent_runs SET status='interrupted',completed_at=? "
        "WHERE step_run_id=? AND phase=? AND status='running'",
        (now(), step.get("run_id"), phase),
    )
    # Each reviewer pass supersedes all previously-open quality findings for
    # this workflow.  Without this, re-runs accumulate stale 'open' rows that
    # never clear, making the quality badge permanently non-zero even when the
    # underlying issues have been fixed.  Findings from this pass are inserted
    # atomically below inside each run_one transaction.
    db.execute(
        "UPDATE quality_issues SET status='superseded',resolved_at=? "
        "WHERE workflow_id=? AND status='open'",
        (now(), workflow["id"]),
    )
    readable_digest = await asyncio.to_thread(_readable_input_digest, workflow, step)

    async def run_one(definition: SubagentDefinition) -> dict[str, Any]:
        input_hash = _subagent_input_hash(
            workflow, step, definition, readable_digest, root_session_id
        )
        definition_row = db.one(
            "SELECT * FROM subagent_definitions WHERE skill_name=? AND skill_version=? AND role=?",
            (step["skill_name"], manifest.version, definition.id),
        ) or {}
        cache_key = hashlib.sha256(
            f"{definition_row.get('id')}\0{input_hash}\0{workflow.get('provider_group')}"
            f"\0{REVIEW_OUTPUT_CONTRACT_VERSION}".encode()
        ).hexdigest()
        cached = db.one("SELECT * FROM subagent_result_cache WHERE cache_key=?", (cache_key,))
        run_id = f"subrun_{uuid.uuid4().hex}"
        runtime_kind = (
            "claude_native_subagent" if workflow.get("provider_group") == "claude"
            else "codex_declared_thread"
        )
        if cached:
            db.execute(
                """INSERT INTO subagent_runs(
                       id,workflow_id,step_run_id,root_session_id,definition_id,provider_group,
                       runtime_kind,role,phase,status,input_hash,output_data,output_hash,issue_count,
                       created_at,completed_at)
                   VALUES(?,?,?,?,?,?,?,?,?,'completed',?,?,?,?,?,?)""",
                (
                    run_id, workflow["id"], step.get("run_id"), root_session_id,
                    definition_row.get("id"), workflow.get("provider_group"), runtime_kind,
                    definition.id, phase, input_hash, cached["output_data"], cached["output_hash"],
                    len(json.loads(cached["output_data"]).get("issues") or []), now(), now(),
                ),
            )
            db.execute("UPDATE subagent_result_cache SET last_used_at=? WHERE cache_key=?", (now(), cache_key))
            db.append_event(
                workflow["id"], "subagent_completed",
                payload={
                    "run_id": run_id, "role": definition.id, "runtime_kind": runtime_kind,
                    "phase": phase, "cache_reused": True,
                    "issue_count": len(json.loads(cached["output_data"]).get("issues") or []),
                },
                workflow_run_id=step.get("workflow_run_id"), step_run_id=step.get("run_id"),
            )
            return json.loads(cached["output_data"])
        db.execute(
            """INSERT INTO subagent_runs(
                   id,workflow_id,step_run_id,root_session_id,definition_id,provider_group,
                   runtime_kind,role,phase,status,input_hash,created_at,started_at)
               VALUES(?,?,?,?,?,?,?,?,?,'running',?,?,?)""",
            (
                run_id, workflow["id"], step.get("run_id"), root_session_id,
                definition_row.get("id"), workflow.get("provider_group"), runtime_kind,
                definition.id, phase, input_hash, now(), now(),
            ),
        )
        db.append_event(
            workflow["id"], "subagent_started",
            payload={"run_id": run_id, "role": definition.id, "runtime_kind": runtime_kind, "phase": phase},
            workflow_run_id=step.get("workflow_run_id"), step_run_id=step.get("run_id"),
        )
        prompt = (
            f"You are the fixed read-only {definition.display_name} subagent. "
            "Use only the allowed MAS MCP tools. Do not write, execute processes, or invoke another agent. "
            "Pass only workspace-relative paths from the candidate artifact list to MCP tools; "
            "never pass an SDK session directory or an absolute path. "
            "Use query_json only for a .json artifact; use read_file_section for source or Markdown. "
            "Report concise evidence-based issues. "
            "Do not report outputs from the current step as missing during a pre_candidate review.\n"
            # Evidence discipline: the reviewers were observed re-raising false
            # positives that block the run. Two disciplines eliminate the common
            # ones without weakening real findings:
            "Before raising an issue, verify it against the CURRENT file content you actually read: "
            "(1) A statement only executes at import time if it sits at column 0 (module top level). "
            "Code indented inside a `def`/`class` body only runs when that function is called — "
            "do NOT claim a function-body statement 'runs unconditionally' or 'runs outside `if __name__==\"__main__\"`'. "
            "(2) Before claiming something is missing, not implemented, or unguarded, read the whole relevant "
            "region (including the file's end) and cite the exact current line; if the code already satisfies "
            "the concern, do not raise it. Cite line numbers from the version you just read.\n"
            f"Candidate artifacts to inspect: {json.dumps(step['output_files'], ensure_ascii=False)}\n"
            f"Role-specific review instructions: {definition.instructions or definition.display_name}\n\n"
            f"{REVIEW_MARKDOWN_CONTRACT}"
        )
        response: dict[str, Any] | None = None
        last_error: Exception | None = None
        # Retry only the read-only reviewer turn. Never repeat root generation,
        # deterministic gates, or a completed sibling reviewer. Managed
        # gateways can have a prolonged transient 502/503/504 window even
        # though the candidate itself is already valid. Keep retrying only this
        # reviewer; completed siblings and all earlier work remain untouched.
        for transient_attempt in range(REVIEW_TRANSIENT_MAX_ATTEMPTS):
            try:
                response = await run_sdk_turn(
                    workflow, step, prompt, role=definition.id, is_root=False,
                    definition=definition, parent_session_id=root_session_id,
                )
                break
            except Exception as exc:
                last_error = exc
                completed_read = _completed_read_tool_at_stall(
                    str(step.get("run_id") or ""), exc
                )
                if completed_read:
                    session_row = db.one(
                        "SELECT sdk_session_id FROM agent_sessions WHERE step_run_id=? "
                        "AND role=? AND is_root=0 ORDER BY rowid DESC LIMIT 1",
                        (step.get("run_id"), definition.id),
                    ) or {}
                    await _interrupt_unresponsive_session(session_row.get("sdk_session_id"))
                    prompt = (
                        "Resume this read-only review from the durable MAS journal. "
                        f"The MCP tool `{completed_read}` already completed; reuse its persisted "
                        "result and finish the evidence-based review.\n\n" + prompt
                    )
                if (
                    not completed_read and not _is_transient_review_error(exc)
                    or transient_attempt >= REVIEW_TRANSIENT_MAX_ATTEMPTS - 1
                ):
                    break
                delay = _review_retry_delay(transient_attempt)
                db.add_log(
                    workflow["id"], step["skill_name"], "warning",
                    f"审查 Agent {definition.display_name} 的上游连接暂时失败；"
                    f"{delay:.1f} 秒后仅重试该审查"
                    f"（{transient_attempt + 2}/{REVIEW_TRANSIENT_MAX_ATTEMPTS}）",
                )
                await asyncio.sleep(delay)
        if response is None:
            db.execute(
                "UPDATE subagent_runs SET status='interrupted',completed_at=? WHERE id=?",
                (now(), run_id),
            )
            if last_error is not None and _is_transient_review_error(last_error):
                from .workflow_engine import WorkflowStalledError

                raise WorkflowStalledError(
                    f"审查 Agent {definition.display_name} 的上游服务暂时不可用；候选产物和已完成审查已保留，可稍后继续"
                ) from last_error
            assert last_error is not None
            raise last_error
        try:
            review_markdown = str(response.get("text") or "").strip()
            result = _parse_review(review_markdown)
            if result is None:
                # Preserve the same reviewer session and ask only for a formatting
                # repair. Do not repeat the evidence-gathering review or any sibling.
                format_prompt = (
                    "Reformat your immediately previous review without adding, deleting, or changing any finding.\n\n"
                    f"{REVIEW_MARKDOWN_CONTRACT}"
                )
                # The reformat is a raw turn too, so a transient upstream blip here
                # must not kill the reviewer on one shot either — retry the same
                # session with backoff, uniform with the main reviewer/root loops.
                for fmt_attempt in range(REVIEW_TRANSIENT_MAX_ATTEMPTS):
                    try:
                        response = await run_sdk_turn(
                            workflow, step, format_prompt, role=definition.id, is_root=False,
                            definition=definition, parent_session_id=root_session_id,
                        )
                        break
                    except Exception as exc:  # noqa: BLE001
                        if (
                            not _is_transient_review_error(exc)
                            or fmt_attempt >= REVIEW_TRANSIENT_MAX_ATTEMPTS - 1
                        ):
                            raise
                        await asyncio.sleep(_review_retry_delay(fmt_attempt))
                review_markdown = str(response.get("text") or "").strip()
                result = _parse_review(review_markdown)
            if result is None:
                raise RuntimeError(
                    f"Review Agent {definition.display_name} returned Markdown outside the MAS review contract"
                )
            # The original Markdown is both journaled as a real .md file and kept in
            # the transcript/cache. Normalized fields continue to drive gates and UI.
            result["review_markdown"] = review_markdown
            result["review_markdown_path"] = _persist_review_markdown(
                str(workflow["id"]), step.get("run_id"), definition.id, run_id, review_markdown
            )
            output_data = json.dumps(result, ensure_ascii=False)
            output_hash = hashlib.sha256(output_data.encode()).hexdigest()
            issue_count = len(result.get("issues") or [])
            completed_at = now()
            # Issues, completed run state and cache become visible atomically.
            # A process crash can leave only an orphan Markdown journal, never
            # half-applied issues that are duplicated on resume.
            with db.connect() as conn:
                for index, raw in enumerate(result.get("issues") or []):
                    if not isinstance(raw, dict):
                        continue
                    severity = str(raw.get("severity") or "P2")
                    if severity not in {"P0", "P1", "P2", "P3"}:
                        severity = "P2"
                    issue_id = "issue_" + hashlib.sha256(
                        f"{run_id}\0{index}".encode()
                    ).hexdigest()[:32]
                    conn.execute(
                        """INSERT OR IGNORE INTO quality_issues(
                               id,workflow_id,round,category,severity,status,file_path,evidence,
                               suggestion,created_at)
                           VALUES(?,?,0,?,?,'open',?,?,?,?)""",
                        (
                            issue_id, workflow["id"], str(raw.get("category") or "sdk_review"),
                            severity, str(raw.get("file_path") or "") or None,
                            str(raw.get("evidence") or f"Review {run_id} reported an issue"),
                            str(raw.get("suggestion") or ""), completed_at,
                        ),
                    )
                conn.execute(
                    "UPDATE subagent_runs SET session_id=?,status='completed',output_data=?,"
                    "output_hash=?,issue_count=?,completed_at=? WHERE id=?",
                    (response["session"]["id"], output_data, output_hash, issue_count, completed_at, run_id),
                )
                conn.execute(
                    """INSERT INTO subagent_result_cache(
                           cache_key,definition_id,input_hash,output_data,output_hash,created_at,last_used_at)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(cache_key) DO UPDATE SET
                           output_data=excluded.output_data,output_hash=excluded.output_hash,
                           last_used_at=excluded.last_used_at""",
                    (cache_key, definition_row["id"], input_hash, output_data, output_hash,
                     completed_at, completed_at),
                )
            db.append_event(
                workflow["id"], "subagent_completed",
                payload={"run_id": run_id, "role": definition.id, "runtime_kind": runtime_kind, "issue_count": issue_count},
                workflow_run_id=step.get("workflow_run_id"), step_run_id=step.get("run_id"),
            )
            return result
        except Exception:
            db.execute(
                "UPDATE subagent_runs SET session_id=?,status='interrupted',completed_at=? "
                "WHERE id=? AND status='running'",
                ((response.get("session") or {}).get("id"), now(), run_id),
            )
            raise

    # Both managed and user-owned gateways may execute fixed read-only
    # reviewers concurrently. Independent jittered retry schedules prevent a
    # shared transient outage from turning into synchronized retry bursts.
    return list(await asyncio.gather(*(run_one(definition) for definition in definitions)))


def _authoritative_receipt(step: dict[str, Any]) -> dict[str, Any] | None:
    if step["skill_name"] != "comp-code":
        return None
    run_id = step.get("run_id")
    # (a) Synchronous run_python (≤600s) — the original authoritative path.
    execution = db.one(
        "SELECT * FROM tool_executions WHERE step_run_id=? AND tool_name='run_python' "
        "AND status='completed' ORDER BY rowid DESC LIMIT 1",
        (run_id,),
    )
    if execution:
        arguments = json.loads(execution.get("arguments") or "{}")
        if str(arguments.get("path") or "").replace("\\", "/").removeprefix("./") == "code/main.py":
            return {
                "schema_version": 1, "execution_kind": "run_python",
                "tool_execution_id": execution["id"],
                "entrypoint": "code/main.py", "args": [str(item) for item in arguments.get("args") or []],
                "exit_code": 0, "clean_workspace": True, "changed_paths": [],
                "mutation_revision": 0, "result_hash": execution.get("result_hash") or "",
            }
    # (b) Background job (start_python_job/poll_python_job) — REQUIRED for long
    # solves that exceed the 600s sync cap (the tool itself says "长任务请用
    # start_python_job"). For comp-code these run in the SAME isolated clean root
    # as run_clean_python (python_jobs enforces it), so a job that reached
    # status='completed' with exit_code==0 running code/main.py is EQUALLY
    # authoritative. Without this, a legitimately-executed long main.py can never
    # satisfy the gate. Correlate: start_python_job(path=code/main.py) -> job_id,
    # then the latest poll_python_job(job_id) whose result is completed+exit 0.
    main_jobs: set[str] = set()
    for row in db.all(
        "SELECT id,arguments,result_text FROM tool_executions WHERE step_run_id=? AND tool_name='start_python_job' "
        "AND status='completed'",
        (run_id,),
    ):
        try:
            a = json.loads(row.get("arguments") or "{}")
            r = json.loads(row.get("result_text") or "{}")
        except json.JSONDecodeError:
            continue
        if str(a.get("path") or "").replace("\\", "/").removeprefix("./") == "code/main.py" and r.get("job_id"):
            main_jobs.add(str(r["job_id"]))
    if not main_jobs:
        return None
    poll = None
    for row in db.all(
        "SELECT * FROM tool_executions WHERE step_run_id=? AND tool_name='poll_python_job' "
        "AND status='completed' ORDER BY rowid DESC",
        (run_id,),
    ):
        try:
            r = json.loads(row.get("result_text") or "{}")
        except json.JSONDecodeError:
            continue
        if str(r.get("job_id")) in main_jobs and r.get("status") == "completed" and r.get("exit_code") == 0:
            poll = row
            break
    if poll is None:
        return None
    return {
        "schema_version": 1, "execution_kind": "background_job",
        "tool_execution_id": poll["id"],
        "entrypoint": "code/main.py", "args": [],
        "exit_code": 0, "clean_workspace": True, "changed_paths": [],
        "mutation_revision": 0, "result_hash": poll.get("result_hash") or "",
    }


async def run_sdk_skill(workflow: dict[str, Any], step: dict[str, Any]) -> None:
    manifest = load_skill_manifest(step["skill_name"])
    root_role = manifest.role
    workspace = Path(workflow["workspace_dir"])
    required_outputs = list(dict.fromkeys([*step["output_files"], *manifest.outputs]))
    retained_run = db.one(
        "SELECT last_safe_point FROM step_runs WHERE id=?",
        (step.get("run_id"),),
    ) or {}
    reuse_validated_candidate = (
        str(retained_run.get("last_safe_point") or "")
        in {"semantic_quality", "post_review_repair_validated", "before_commit"}
        and _required_outputs_exist(workspace, required_outputs)
        and _candidate_tools_are_safely_persisted(str(step.get("run_id") or ""))
    )
    active_revision = db.one(
        "SELECT id FROM step_revisions WHERE workflow_id=? AND step_name=? "
        "AND status IN ('pending','running') ORDER BY revision_no DESC LIMIT 1",
        (workflow["id"], step["skill_name"]),
    )
    # A checkpoint revision invalidates the pre-feedback candidate even when
    # that candidate already crossed the semantic safe point.
    if active_revision:
        reuse_validated_candidate = False
    if step["skill_name"] == "comp-code" and _authoritative_receipt(step) is None:
        reuse_validated_candidate = False

    if reuse_validated_candidate:
        # The engine will still re-run the cached deterministic gates and the
        # unfinished reviewer phase.  What must not happen after a restart is
        # another root turn rewriting a candidate that already crossed a
        # persisted semantic-quality safe point.
        db.append_event(
            workflow["id"], "validated_candidate_reused",
            payload={
                "step_name": step["skill_name"],
                "step_run_id": step.get("run_id"),
                "safe_point": retained_run.get("last_safe_point"),
            },
            workflow_run_id=step.get("workflow_run_id"),
            step_run_id=step.get("run_id"),
        )
        db.add_log(
            workflow["id"], step["skill_name"], "progress",
            "已复用通过语义门禁的候选产物，直接续接未完成的审查，不再重跑根 Agent",
        )
        receipt = _authoritative_receipt(step)
        if receipt is not None:
            step["_authoritative_execution"] = receipt
        return

    root_config = resolve_llm_config(
        step["skill_name"], root_role, execution_revision_id=revision_for_step(step),
    )
    root_session = _ensure_session(workflow, step, root_role, True, root_config)
    if root_session.get("sdk_session_id"):
        db.execute(
            "UPDATE agent_sessions SET resume_count=resume_count+1,updated_at=? WHERE id=?",
            (now(), root_session["id"]),
        )
        db.append_event(
            workflow["id"], "session_resumed",
            payload={"session_id": root_session["id"], "sdk_session_id": root_session["sdk_session_id"], "role": root_role},
            workflow_run_id=step.get("workflow_run_id"), step_run_id=step.get("run_id"),
        )
    await run_subagent_phase(workflow, step, "pre_candidate", root_session["id"])
    # Skill-level mutation baseline: the outer salvage below must not accept a
    # stale declared output left by an earlier run/attempt when this session's
    # turns never actually wrote anything (same figure-units loop guard as the
    # inner reconnect helper, applied one level up).
    skill_mutation_baseline = _mutation_watermark(str(step.get("run_id") or ""))
    try:
        await _run_root_turn_with_reconnect(
            workflow, step, _root_prompt(workflow, step), role=root_role,
            allow_completed_candidate_recovery=True,
        )
    except RuntimeError as exc:
        terminal_frame_lost = _recoverable_terminal_stream_disconnect(str(exc))
        inactivity_stall = _is_sdk_inactivity_stall(str(exc))
        recoverable = (
            (terminal_frame_lost or inactivity_stall)
            and _mutation_watermark(str(step.get("run_id") or "")) > skill_mutation_baseline
            and _required_outputs_exist(workspace, required_outputs)
            and _candidate_ready_for_gates(workspace, step, required_outputs)
            and _candidate_tools_are_safely_persisted(str(step.get("run_id") or ""))
        )
        if not recoverable:
            raise
        # The candidate is not committed here.  It proceeds through exactly
        # the same permission, schema, numerical, reviewer and quality gates as
        # a turn that received its terminal SSE frame.
        db.append_event(
            workflow["id"], "sdk_terminal_frame_recovered",
            payload={
                "step_name": step["skill_name"],
                "step_run_id": step.get("run_id"),
                "reason": "inactivity_stall_candidate_complete"
                if inactivity_stall and not terminal_frame_lost
                else "candidate_and_tool_journal_complete",
            },
            workflow_run_id=step.get("workflow_run_id"), step_run_id=step.get("run_id"),
        )
        db.add_log(
            workflow["id"], step["skill_name"], "progress",
            "模型流在终止帧前断开，但候选产物与工具日志均已完整落库；继续执行确定性质量门禁"
            if terminal_frame_lost
            else "网关在最终生成阶段静默超时，但候选产物与工具日志均已完整落库；继续执行确定性质量门禁",
        )
    if not _required_outputs_exist(workspace, required_outputs):
        raise RuntimeError("SDK root turn ended before all required candidate outputs were created")
    receipt = _authoritative_receipt(step)
    if step["skill_name"] == "comp-code" and receipt is None:
        raise RuntimeError("SDK code step did not produce a single authoritative code/main.py execution receipt")
    if receipt is not None:
        step["_authoritative_execution"] = receipt


async def run_post_gate_subagents(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    if not runtime_enabled(workflow):
        return {"ran": False, "repaired": False, "issue_count": 0}
    try:
        manifest = load_skill_manifest(step["skill_name"])
    except KeyError:
        # Deterministic system-policy steps (comp-compile-*, docx-format-check,
        # docx-export) have no skill manifest and declare no SDK reviewers — they
        # are validated entirely by the deterministic delivery gate. Post-gate
        # review is a no-op for them. (A genuine SDK skill always has its manifest
        # loaded successfully in run_sdk_skill before reaching this point, so a
        # missing manifest here can only be a manifest-less system step.)
        return {"ran": False, "repaired": False, "issue_count": 0}
    if not any(_effective_subagent_phase(definition) == "post_gate" for definition in manifest.subagents):
        return {"ran": False, "repaired": False, "issue_count": 0}
    root = _session_row(workflow, step, manifest.role, True)
    if not root:
        raise RuntimeError("SDK root session is missing before post-gate review")
    results = await run_subagent_phase(workflow, step, "post_gate", root["id"])
    blocking = [
        issue
        for result in results
        for issue in result.get("issues") or []
        if isinstance(issue, dict) and issue.get("severity") in {"P0", "P1"}
    ]
    if blocking:
        before = db.one(
            "SELECT MAX(rowid) AS value FROM tool_executions WHERE step_run_id=? "
            "AND tool_name IN ('write_file','replace_text','apply_patch_batch','run_python')",
            (step.get("run_id"),),
        ) or {}
        # The implementer may EITHER fix an evidence-supported issue OR rebut a
        # finding it judges to be a false positive. A rebuttal is a legitimate
        # outcome, not a stall: reviewers are advisory and can misread code
        # (e.g. treat a function-body statement as import-time execution). This
        # is what lets the sub-agents resolve disagreements themselves instead
        # of forcing a bad edit or parking the run on a human.
        repair_prompt = (
            "The fixed post-gate reviewers reported the following P0/P1 issues. "
            "For EACH issue, do exactly one of:\n"
            "  (a) FIX it via authorized MAS MCP tools if the evidence holds against the CURRENT file; or\n"
            "  (b) REBUT it if it is a false positive — verify against the current file content and state, "
            "with concrete file:line evidence from the version you just read, why the concern does not apply "
            "(e.g. the cited statement is inside a function body and only runs when called under "
            "`if __name__==\"__main__\"`). \n"
            "Repair only evidence-supported issues; never rewrite correct or unaffected artifacts just to "
            "satisfy a misreading. Reply with a short per-issue disposition (fixed / rebutted + evidence).\n"
            + json.dumps(blocking, ensure_ascii=False)
        )
        await _run_root_turn_with_reconnect(
            workflow, step, repair_prompt, role=manifest.role,
            allow_completed_candidate_recovery=False,
        )
        if (
            step["skill_name"] == "auto-paper-improvement-loop"
            and (Path(workflow["workspace_dir"]) / "paper" / "main.tex").is_file()
        ):
            from .deterministic import compile_latex

            params = workflow.get("params") or {}
            await compile_latex(
                Path(workflow["workspace_dir"]),
                english=str(params.get("language") or "zh") == "en",
                max_pages=int(params.get("max_pages") or 0) or None,
                quota_params=params,
            )
        after = db.one(
            "SELECT MAX(rowid) AS value FROM tool_executions WHERE step_run_id=? "
            "AND tool_name IN ('write_file','replace_text','apply_patch_batch','run_python')",
            (step.get("run_id"),),
        ) or {}
        # Did the implementer actually change an artifact this round?
        fixed = int(after.get("value") or 0) > int(before.get("value") or 0)
        # Only require a fresh authoritative receipt when code was actually
        # changed. A pure rebuttal (no edit) legitimately keeps the existing,
        # already-validated candidate receipt — forcing a new one would make an
        # evidence-based rebuttal impossible and re-introduce the false-positive
        # deadlock.
        if fixed:
            receipt = _authoritative_receipt(step)
            if step["skill_name"] == "comp-code" and receipt is None:
                raise RuntimeError(
                    "Post-review code repair did not produce a new authoritative execution receipt"
                )
            if receipt is not None:
                step["_authoritative_execution"] = receipt
        # Fingerprint the STABLE identity of each blocking issue
        # (severity + category + file), not the LLM-authored evidence/suggestion
        # prose. Reviewers reword the same finding every round, so hashing the
        # full text produced a different fingerprint each time. With a stable
        # identity, the caller detects a re-raised finding and — combined with a
        # bounded round budget — proceeds autonomously (fail-open) rather than
        # looping forever or parking on a human.
        identity = sorted(
            f"{str(issue.get('severity') or '').strip()}|"
            f"{str(issue.get('category') or '').strip().casefold()}|"
            f"{str(issue.get('file_path') or '').strip().casefold()}"
            for issue in blocking
        )
        issue_fingerprint = hashlib.sha256(
            json.dumps(identity, ensure_ascii=False).encode()
        ).hexdigest()
        return {
            "ran": True, "repaired": True, "fixed": fixed,
            "issue_count": len(blocking),
            "blocking": blocking,
            "issue_fingerprint": issue_fingerprint,
        }
    return {
        "ran": True,
        "repaired": False,
        "issue_count": sum(len(result.get("issues") or []) for result in results),
    }
