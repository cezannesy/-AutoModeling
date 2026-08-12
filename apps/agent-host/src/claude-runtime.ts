import { query, type AgentDefinition as ClaudeAgentDefinition, type SDKMessage } from '@anthropic-ai/claude-agent-sdk'
import { mkdirSync } from 'node:fs'
import { join } from 'node:path'
import type { AgentRuntime, RunRequest, RuntimeEvent } from './types.js'

const abortControllers = new Map<string, AbortController>()

function safeProcessEnv(): Record<string, string> {
  const allowed = ['PATH', 'Path', 'HOME', 'USERPROFILE', 'TEMP', 'TMP', 'SYSTEMROOT', 'WINDIR', 'APPDATA', 'LOCALAPPDATA']
  return Object.fromEntries(allowed.flatMap((key) => process.env[key] ? [[key, process.env[key] as string]] : []))
}

export function claudeClientTimeoutMs(inactivityTimeoutMs?: number): string {
  // Every CLI-side request timeout must sit ABOVE the MAS inactivity watchdog so
  // the watchdog (stall detection + fresh-rebuild recovery) trips first and stays
  // the single authority. Falls back to a safe 600s window if the host did not
  // supply one. Returns a string because the CLI reads it from the environment.
  const watchdogMs = inactivityTimeoutMs && inactivityTimeoutMs > 0 ? inactivityTimeoutMs : 600_000
  return String(watchdogMs + 120_000)
}

function messageType(message: SDKMessage): string {
  if (message.type === 'system') {
    // ONLY subtype 'init' is a real session start. The Claude Agent SDK reuses
    // type:'system' for many non-start frames — api_retry (relay 503 retries),
    // thinking_tokens (a high-frequency token-estimate ping), hook_response,
    // compact_boundary, etc. Mapping all of them to 'session_started' flooded the
    // agent panel with "SDK 会话已启动" and hid real events. Label the two we act
    // on distinctly and bucket the rest as generic runtime_event.
    const subtype = (message as { subtype?: string }).subtype
    if (subtype === 'init') return 'session_started'
    if (subtype === 'api_retry') return 'api_retry'
    return 'runtime_event'
  }
  if (message.type === 'assistant') return 'assistant_delta'
  if (message.type === 'result') {
    // A result carries an `is_error` flag SEPARATE from subtype. A relay that
    // fails mid-turn (e.g. "Upstream request failed") produces subtype:'success'
    // WITH is_error:true. Keying on subtype alone mislabeled that as a completed
    // turn, so MAS believed the step succeeded, lost the real upstream error, and
    // then hard-failed with a misleading "root turn ended before required outputs".
    // Treat any errored result as a failed turn so the accurate error propagates
    // and transient recovery/retry can engage.
    const errored = (message as { is_error?: boolean }).is_error === true
    return message.subtype === 'success' && !errored ? 'turn_completed' : 'turn_failed'
  }
  if (message.type === 'stream_event') return 'assistant_delta'
  return 'runtime_event'
}

function toolEvents(message: SDKMessage): Array<'tool_started' | 'tool_completed'> {
  if (message.type === 'assistant') {
    return message.message.content.some((block) => block.type === 'tool_use') ? ['tool_started'] : []
  }
  if (message.type === 'user') {
    const content = message.message.content
    if (Array.isArray(content) && content.some((block) => typeof block === 'object' && block !== null && block.type === 'tool_result')) {
      return ['tool_completed']
    }
  }
  return []
}

export class ClaudeRuntime implements AgentRuntime {
  capabilities() {
    return {
      runtime: 'claude_agent_sdk', version: '0.3.218', resume: true, streaming: true,
      nativeSubagents: true, declaredSubagentThreads: false, mcp: true,
      defaultContextWindow: 1000000,
    }
  }

  async run(request: RunRequest, emit: (event: RuntimeEvent) => void) {
    const controller = new AbortController()
    abortControllers.set(request.sessionId || request.requestId, controller)
    // Reviewers and other subagents inherit the root's model, so they inherit its
    // thinking depth too — a `-max` run must not quietly review itself at the
    // provider default.
    const agentEffort: Pick<ClaudeAgentDefinition, 'effort'> =
      request.reasoningEffort && request.reasoningEffort !== 'minimal'
        ? { effort: request.reasoningEffort }
        : {}
    const agents: Record<string, ClaudeAgentDefinition> = {}
    for (const definition of request.subagents ?? []) {
      agents[definition.id] = {
        description: definition.description,
        prompt: definition.instructions,
        tools: definition.allowedTools.map((tool) => `mcp__mas__${tool}`),
        model: request.model,
        ...agentEffort,
      }
    }
    if (request.agentDefinition) {
      agents[request.agentDefinition.id] = {
        description: request.agentDefinition.description,
        prompt: request.agentDefinition.instructions,
        tools: request.agentDefinition.allowedTools.map((tool) => `mcp__mas__${tool}`),
        model: request.model,
        ...agentEffort,
      }
    }
    const mcpServers = request.mcpServer
      ? { mas: { type: 'stdio' as const, command: request.mcpServer.command, args: request.mcpServer.args, env: request.mcpServer.env, alwaysLoad: true } }
      : undefined
    const isOfficialAnthropic = (() => {
      try { return new URL(request.baseUrl ?? 'https://api.anthropic.com').hostname === 'api.anthropic.com' }
      catch { return false }
    })()
    const providerAuth = isOfficialAnthropic
      ? { ANTHROPIC_API_KEY: request.apiKey }
      : { ANTHROPIC_AUTH_TOKEN: request.apiKey }
    // Clean, app-owned config dir (mirrors codex-runtime's isolatedCodexHome) so
    // the spawned CLI never reads the user's ~/.claude plugins/hooks/marketplaces.
    const claudeConfigDir = join(request.workingDirectory, '.mas', 'claude-config')
    mkdirSync(claudeConfigDir, { recursive: true })
    // CLIENT-SIDE TIMEOUT AUTHORITY. The Claude Code CLI enforces its OWN
    // request timeouts — a stream-idle timeout (no SSE byte for N ms), a
    // slow-first-byte timeout, and a total API timeout. Their defaults are far
    // shorter than the MAS inactivity watchdog. Observed live: a long modeler
    // generation streamed tool calls fine, then produced NO forwarded bytes for
    // ~120s (many OpenAI-compatible relays buffer Anthropic extended-thinking
    // deltas instead of streaming them), so the CLI's own idle timeout aborted
    // the turn with "API Error: Upstream request failed" (api_error_status:null)
    // long before the 420s+ MAS watchdog could act. Raise every CLI timeout
    // ABOVE the MAS watchdog window so the watchdog — which owns stall detection
    // and fresh-rebuild recovery — always trips first and stays the single
    // authority. These are Claude-only (codex-runtime has its own semantics) and
    // only ever RAISE limits. The floor mirrors SDK_INACTIVITY_FLOOR_SECONDS.
    const clientTimeoutMs = claudeClientTimeoutMs(request.inactivityTimeoutMs)
    // MAS has already clamped the level to Claude's set, which has no `minimal`.
    // Spread so an unsuffixed model keeps the exact options it had before.
    const effort =
      request.reasoningEffort && request.reasoningEffort !== 'minimal'
        ? { effort: request.reasoningEffort }
        : {}
    const stream = query({
      prompt: request.prompt,
      options: {
        cwd: request.workingDirectory,
        model: request.model,
        ...effort,
        resume: request.sessionId,
        abortController: controller,
        includePartialMessages: true,
        tools: [],
        allowedTools: request.mcpServer
          ? [
              ...(request.mcpToolNames ?? []).map((tool) => `mcp__mas__${tool}`),
              ...(request.subagents?.length ? ['Agent'] : []),
            ]
          : [],
        disallowedTools: ['Bash', 'Read', 'Write', 'Edit', 'Glob', 'Grep', 'WebFetch', 'WebSearch'],
        permissionMode: 'bypassPermissions',
        allowDangerouslySkipPermissions: true,
        agents,
        agent: request.agentDefinition?.id,
        mcpServers,
        // Formal MAS turns must not begin while a stdio MCP server is still
        // pending; otherwise the model receives an empty tool list and may
        // incorrectly appear to be incapable of tool use.
        strictMcpConfig: true,
        // ISOLATION: the packaged agent must be hermetic and NOT inherit the end
        // user's (or developer's) personal Claude Code environment. Default
        // settingSources = ["user","project","local"], which loads
        // ~/.claude/settings.json — including its enabledPlugins and SessionStart
        // hooks. On this machine that pulled in the ARS academic-research-skills
        // plugin whose SessionStart hook crashed the spawned CLI ("Claude Code
        // process exited with code 1"). An empty list loads no filesystem
        // settings, so no third-party plugin/hook can run inside a MAS turn.
        settingSources: [],
        env: {
          ...safeProcessEnv(),
          ANTHROPIC_BASE_URL: request.baseUrl,
          ...providerAuth,
          CLAUDE_AGENT_SDK_CLIENT_APP: 'amodeling/0.1.0',
          // Point the CLI at a clean, app-owned config dir instead of ~/.claude,
          // so it never discovers the user's installed plugins, marketplaces, or
          // history. Belt-and-suspenders with settingSources:[].
          CLAUDE_CONFIG_DIR: claudeConfigDir,
          // Keep every CLI-side request timeout above the MAS watchdog window so
          // a long or relay-buffered generation is never severed by the CLI
          // before the watchdog's stall detection + rebuild recovery can engage.
          CLAUDE_STREAM_IDLE_TIMEOUT_MS: clientTimeoutMs,
          CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS: clientTimeoutMs,
          CLAUDE_SLOW_FIRST_BYTE_MS: clientTimeoutMs,
          API_TIMEOUT_MS: clientTimeoutMs,
        },
      },
    })
    try {
      for await (const message of stream) {
        const sessionId = 'session_id' in message ? message.session_id : request.sessionId
        if (sessionId) {
          abortControllers.delete(request.sessionId || request.requestId)
          abortControllers.set(sessionId, controller)
        }
        if (message.type === 'result') {
          emit({
            requestId: request.requestId, type: 'usage_reported', origin: 'sdk_native',
            providerGroup: 'claude', sessionId: message.session_id,
            payload: message.usage as unknown as Record<string, unknown>,
          })
        }
        for (const type of toolEvents(message)) {
          emit({
            requestId: request.requestId, type, origin: 'sdk_native',
            providerGroup: 'claude', sessionId,
            payload: message as unknown as Record<string, unknown>,
          })
        }
        emit({
          requestId: request.requestId, type: messageType(message), origin: 'sdk_native',
          providerGroup: 'claude', sessionId,
          payload: message as unknown as Record<string, unknown>,
        })
      }
    } finally {
      abortControllers.delete(request.sessionId || request.requestId)
    }
  }

  async interrupt(sessionId: string) {
    abortControllers.get(sessionId)?.abort()
  }
}
