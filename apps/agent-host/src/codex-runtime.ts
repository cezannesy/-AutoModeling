import { Codex, type ThreadEvent } from '@openai/codex-sdk'
import { mkdirSync } from 'node:fs'
import path from 'node:path'
import type { AgentRuntime, RunRequest, RuntimeEvent } from './types.js'

const abortControllers = new Map<string, AbortController>()

function safeProcessEnv(): Record<string, string> {
  const allowed = ['PATH', 'Path', 'HOME', 'USERPROFILE', 'TEMP', 'TMP', 'SYSTEMROOT', 'WINDIR', 'APPDATA', 'LOCALAPPDATA', 'CODEX_HOME']
  return Object.fromEntries(allowed.flatMap((key) => process.env[key] ? [[key, process.env[key] as string]] : []))
}

function eventName(event: ThreadEvent): string {
  if (event.type === 'thread.started') return 'session_started'
  if (event.type === 'turn.started') return 'turn_started'
  if (event.type === 'turn.completed') return 'turn_completed'
  if (event.type === 'turn.failed' || event.type === 'error') return 'turn_failed'
  if (event.type === 'item.started' && event.item.type === 'mcp_tool_call') return 'tool_started'
  if (event.type === 'item.completed' && event.item.type === 'mcp_tool_call') return 'tool_completed'
  if (event.type === 'item.completed' && event.item.type === 'file_change') return 'artifact_changed'
  if (event.type.startsWith('item.')) {
    const item = event.item
    if (item.type === 'agent_message') return 'assistant_delta'
    if (item.type === 'reasoning') return 'reasoning_summary'
  }
  return 'runtime_event'
}

export function isolatedCodexHome(workingDirectory: string): string {
  return path.join(workingDirectory, '.mas', 'codex-home')
}

export function codexRunOptions(signal: AbortSignal): { signal: AbortSignal } {
  // MAS workflow turns deliberately avoid API-level Structured Outputs.
  // Reviewer Markdown is parsed and validated by the deterministic core.
  return { signal }
}

export function codexThreadOptions(
  request: Pick<RunRequest, 'model' | 'workingDirectory' | 'reasoningEffort'>,
) {
  return {
    model: request.model,
    workingDirectory: request.workingDirectory,
    sandboxMode: 'read-only' as const,
    approvalPolicy: 'never' as const,
    networkAccessEnabled: false,
    skipGitRepoCheck: true,
    // Spread so an absent depth leaves the options object exactly as it was
    // before this feature. MAS has already clamped the level to Codex's set,
    // which has no `max`.
    ...(request.reasoningEffort && request.reasoningEffort !== 'max'
      ? { modelReasoningEffort: request.reasoningEffort }
      : {}),
  }
}

export function codexRuntimeConfig(
  baseUrl: string,
  mcpServer?: RunRequest['mcpServer'],
  _mcpToolNames: string[] = [],
  capabilityProfile?: Pick<RunRequest, 'contextWindow' | 'maxOutputTokens'>,
): Record<string, string | number | boolean | Record<string, unknown>> {
  const config: Record<string, string | number | boolean | Record<string, unknown>> = {
    // Do not use the built-in OpenAI provider for an OpenAI-compatible
    // gateway.  Its WebSocket capability can override the removed feature
    // flags even when `openai_base_url` points at an HTTP-only local bridge.
    // A dedicated provider makes the transport capability explicit.
    model_provider: 'mas_http',
    model_providers: {
      mas_http: {
        name: 'MAS OpenAI-compatible HTTP',
        base_url: baseUrl,
        env_key: 'CODEX_API_KEY',
        wire_api: 'responses',
        requires_openai_auth: false,
        supports_websockets: false,
      },
    },
    features: {
      plugins: false,
      // External MCP registration is routed through the stable Apps
      // capability in Codex 0.145. Plugins remain disabled, and the server
      // whitelist below keeps the runtime isolated from desktop catalogs.
      apps: true,
      responses_websockets: false,
      responses_websockets_v2: false,
    },
  }
  // Codex's built-in model catalog cannot know arbitrary gateway aliases.
  // Pin the verified MAS profile so fallback model metadata cannot silently
  // change context compaction behavior. This applies to every custom name,
  // not a hard-coded model allow-list.
  if (capabilityProfile?.contextWindow && capabilityProfile.contextWindow > 0) {
    config.model_context_window = Math.trunc(capabilityProfile.contextWindow)
    config.model_auto_compact_token_limit = Math.trunc(capabilityProfile.contextWindow * 0.75)
  }
  if (capabilityProfile?.maxOutputTokens && capabilityProfile.maxOutputTokens > 0) {
    config.model_max_output_tokens = Math.trunc(capabilityProfile.maxOutputTokens)
  }
  if (mcpServer) {
    config.mcp_servers = {
      mas: {
        command: mcpServer.command,
        args: mcpServer.args,
        env: mcpServer.env ?? {},
        enabled: true,
        required: true,
        // Codex otherwise asks for an interactive per-tool confirmation.
        // The SDK host runs with approvalPolicy=never, so that prompt is
        // reported as "user cancelled MCP tool call". This approves only the
        // policy-scoped MAS server; Python still enforces every role/stage
        // permission and persists each side effect.
        default_tools_approval_mode: 'approve',
      },
    }
  }
  return config
}

export class CodexRuntime implements AgentRuntime {
  capabilities() {
    return {
      runtime: 'codex_sdk', version: '0.145.0-mas-http-v5', resume: true, streaming: true,
      nativeSubagents: false, declaredSubagentThreads: true, mcp: true,
      defaultContextWindow: 270000,
    }
  }

  async run(request: RunRequest, emit: (event: RuntimeEvent) => void) {
    if (!request.baseUrl) throw new Error('Codex SDK requires an OpenAI-compatible provider base URL')
    const config = codexRuntimeConfig(
      request.baseUrl, request.mcpServer, request.mcpToolNames, request,
    )
    // Never inherit the desktop user's Codex plugins, skills, hooks, or MCP
    // catalog.  The workflow runtime must expose only the policy-scoped MAS
    // MCP server supplied with this request.
    const codexHome = isolatedCodexHome(request.workingDirectory)
    mkdirSync(codexHome, { recursive: true })
    const codexEnv = { ...safeProcessEnv(), CODEX_HOME: codexHome }
    const client = new Codex({
      apiKey: request.apiKey,
      config: config as ConstructorParameters<typeof Codex>[0] extends { config?: infer T } ? T : never,
      env: codexEnv,
    })
    const threadOptions = codexThreadOptions(request)
    const thread = request.sessionId
      ? client.resumeThread(request.sessionId, threadOptions)
      : client.startThread(threadOptions)
    const controller = new AbortController()
    const localKey = request.sessionId || request.requestId
    abortControllers.set(localKey, controller)
    const streamed = await thread.runStreamed(
      request.prompt,
      codexRunOptions(controller.signal),
    )
    try {
      for await (const event of streamed.events) {
        const sessionId = event.type === 'thread.started' ? event.thread_id : thread.id ?? request.sessionId
        if (event.type === 'thread.started') {
          abortControllers.delete(localKey)
          abortControllers.set(event.thread_id, controller)
        }
        if (event.type === 'turn.completed') {
          emit({
            requestId: request.requestId, type: 'usage_reported', origin: 'mas_runtime',
            providerGroup: 'openai', sessionId: sessionId ?? undefined,
            payload: event.usage as unknown as Record<string, unknown>,
          })
        }
        emit({
          requestId: request.requestId, type: eventName(event), origin: 'mas_runtime',
          providerGroup: 'openai', sessionId: sessionId ?? undefined,
          payload: event as unknown as Record<string, unknown>,
        })
        // A policy-scoped MCP tool may legitimately reject an operation, for
        // example when an exact patch is stale because an earlier edit already
        // changed the target text.  Codex receives the failed tool result and
        // can re-read/retry it in the same turn.  Escalating every failed tool
        // result here used to abort the SDK turn and incorrectly fail the whole
        // StepRun.  Transport/process failures still arrive as `turn.failed`
        // or `error` events and remain terminal.
      }
    } finally {
      abortControllers.delete(thread.id ?? localKey)
    }
  }

  async interrupt(sessionId: string) {
    abortControllers.get(sessionId)?.abort()
  }
}
