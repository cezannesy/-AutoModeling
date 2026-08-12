export type ProviderGroup = 'openai' | 'claude'
export type EventOrigin = 'sdk_native' | 'mas_runtime' | 'deterministic_core'

export interface McpServerSpec {
  command: string
  args: string[]
  env?: Record<string, string>
}

export interface AgentDefinition {
  id: string
  displayName: string
  description: string
  instructions: string
  allowedTools: string[]
  readOnly: boolean
}

export interface RunRequest {
  requestId: string
  action: 'run'
  providerGroup: ProviderGroup
  runtimeVersion: string
  sessionId?: string
  workingDirectory: string
  model: string
  baseUrl?: string
  apiKey?: string
  prompt: string
  role: string
  isRoot: boolean
  mcpServer?: McpServerSpec
  mcpToolNames?: string[]
  subagents?: AgentDefinition[]
  agentDefinition?: AgentDefinition
  /** Per-event inactivity timeout enforced by the MAS host, not a total turn budget. */
  inactivityTimeoutMs?: number
  /** MAS capability profile; authoritative for custom gateway model aliases. */
  contextWindow?: number
  contextWindowSource?: string
  maxOutputTokens?: number
  /**
   * Thinking depth, already clamped by MAS to a level THIS provider group
   * implements (`max` is Claude-only, `minimal` is Codex-only). Absent means the
   * caller requested no depth, so neither runtime sends an effort parameter and
   * the provider's own default applies.
   */
  reasoningEffort?: 'minimal' | 'low' | 'medium' | 'high' | 'xhigh' | 'max'
}

export interface InterruptRequest {
  requestId: string
  action: 'interrupt'
  sessionId: string
}

export interface CapabilityRequest {
  requestId: string
  action: 'capabilities'
}

export type HostRequest = RunRequest | InterruptRequest | CapabilityRequest

export interface RuntimeEvent {
  requestId: string
  type: string
  origin: EventOrigin
  providerGroup?: ProviderGroup
  sessionId?: string
  payload: Record<string, unknown>
}

export interface AgentRuntime {
  run(request: RunRequest, emit: (event: RuntimeEvent) => void): Promise<void>
  interrupt(sessionId: string): Promise<void>
  capabilities(): Record<string, unknown>
}
