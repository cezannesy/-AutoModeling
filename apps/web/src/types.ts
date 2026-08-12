export type WorkflowStatus = 'pending' | 'running' | 'paused' | 'stalled' | 'completed' | 'failed'
export type StepStatus = 'pending' | 'running' | 'waiting_checkpoint' | 'stalled' | 'completed' | 'failed' | 'skipped'

export interface StepDef {
  id?: number
  skill_name: string
  display_name: string
  output_files: string[]
  primary_output?: string
  step_order?: number
  status?: StepStatus
  has_checkpoint?: boolean
  checkpoint_type?: string | null
  started_at?: string | null
  completed_at?: string | null
  error_message?: string | null
}

export interface CompetitionTemplate {
  id: string
  name: string
  short_name: string
  language: 'zh' | 'en'
  max_pages: number
  legacy_max_pages?: number
  default_max_pages?: number
  template_class: string
  month: string
  icon: string
  rules: string[]
  steps: StepDef[]
  default_params?: Record<string, unknown>
  params_schema?: Record<string, unknown>
}

export interface Workflow {
  id: string
  template: string
  title: string
  params: Record<string, unknown>
  status: WorkflowStatus
  current_step: string | null
  workspace_dir: string
  enable_checkpoints: boolean
  provider_group?: 'openai' | 'claude'
  agent_runtime?: 'codex_sdk' | 'claude_sdk'
  runtime_snapshot?: Record<string, unknown>
  created_at: string
  updated_at: string
  steps: StepDef[]
}

export interface WorkflowView {
  workflow: Workflow
  checkpoint: null | { id?: number; step_name: string; checkpoint_type: string; data: Record<string, unknown>; created_at?: string }
  counts: {
    agent_sessions: number
    running_agents: number
    open_quality: number
    unresolved_citations: number
    artifacts: number
  }
  last_activity_at: string | null
  execution_config?: null | {
    workflow_run_id: string
    execution_config_revision_id: string
    revision: number
    provider_group: 'openai' | 'claude'
    model_catalog_version: string
    pricing_policy_version?: string | null
    step_agent_bindings: Record<string, { model_id?: string; connection_id?: string | null }>
    created_at: string
  }
}

export interface WorkflowLog {
  id: number
  workflow_id: string
  step_name: string | null
  level: 'info' | 'warn' | 'warning' | 'error' | 'progress'
  message: string
  created_at: string
}

export interface Artifact {
  name: string
  path: string
  dir: string
  size: number
  modified_at: number
}

export interface DraftArtifactInventory {
  step_run_id: string | null
  step_name: string | null
  status: 'running' | 'interrupted' | null
  artifacts: Artifact[]
}

export interface ConnectionProfile {
  id: string
  kind: 'user'
  provider_group: 'openai' | 'claude'
  name: string
  base_url: string
  default_model: string
  custom_headers: Record<string, string>
  timeout: number
  context_window: number
  context_window_source: 'group_default' | 'detected' | 'user' | 'learned'
  tool_reserve_tokens: number
  verified_context_window?: number | null
  learned_context_window?: number | null
  runtime_capabilities: Record<string, unknown>
  max_concurrency: number
  requests_per_minute: number
  tokens_per_minute: number
  protocol_mode: 'auto' | 'chat_native_parallel' | 'chat_native_serial' | 'responses_http' | 'legacy_functions' | 'json_text' | 'pure_text'
  has_api_key: boolean
}

export interface StepBinding {
  skill_name: string
  connection_id: string
  model_id: string | null
  temperature: number
  max_output_tokens: number
}

export interface AgentRoleBinding extends StepBinding {
  role: string
}

export interface ResourceProfile {
  configured: 'auto' | 'compat_8gb' | 'performance_16gb'
  effective: 'compat_8gb' | 'performance_16gb'
  memory_gb: number
  agent_concurrency: number
  local_process_concurrency: number
  process_memory_mb: number
}

export interface DependencyCommand {
  id: string
  name: string
  available: boolean
  path: string | null
  source: 'PATH' | 'environment' | 'missing'
}

export interface DependencyReport {
  python: { available: boolean; path: string | null; source: string; version: string }
  commands: DependencyCommand[]
  python_packages: { module: string; package: string; available: boolean }[]
  path_entries: number
}

export interface AgentMessage {
  id: number
  role: string
  message_type: string
  content: string
  created_at: string
}

export interface RuntimeAgentSession {
  id: string
  step_run_id?: string | null
  provider_group: 'openai' | 'claude'
  runtime_type: 'codex_sdk' | 'claude_sdk'
  runtime_version: string
  role: string
  is_root: boolean
  model_id: string
  skill_name: string
  state: string
  event_cursor: number
  usage?: Record<string, number>
  created_at: string
  updated_at: string
}

export interface SubagentRun {
  id: string
  step_run_id?: string | null
  provider_group: 'openai' | 'claude'
  runtime_kind: 'codex_declared_thread' | 'claude_native_subagent'
  role: string
  phase: string
  status: string
  issue_count: number
  cache_reused: boolean
  usage?: Record<string, number>
  created_at: string
  started_at?: string | null
  completed_at?: string | null
}

export interface QualityIssue {
  id: string
  round: number
  category: string
  severity: 'P0' | 'P1' | 'P2' | 'P3'
  status: 'open' | 'resolved' | 'accepted'
  file_path?: string | null
  line_number?: number | null
  evidence: string
  suggestion?: string | null
}

export interface CitationRecord {
  id: string
  citation_key: string
  title?: string | null
  authors: string[]
  year?: number | null
  doi?: string | null
  status: 'pending' | 'verified' | 'unverified' | 'unavailable' | 'deleted'
  sources: string[]
  evidence: Record<string, unknown>
  user_confirmed: boolean
}

export interface EditorProposal {
  id: string
  workflow_id: string
  file_path: string
  mode: string
  instruction: string
  explanation: string
  status: 'pending' | 'applied' | 'rejected' | 'answered'
  proposed_content: string | null
  diff: string
  created_at: string
  applied_at?: string | null
}

export interface LatexPackageRequest {
  id: string
  workflow_id: string
  missing_file: string
  package_id?: string | null
  package_version?: string | null
  package_type?: string | null
  status: 'detected' | 'installing' | 'installed' | 'failed' | 'unresolved'
  repository_url?: string | null
  archive_sha256?: string | null
  audit_path?: string | null
  error_message?: string | null
  installable: boolean
  installed_files: { path: string; sha256: string; size: number; disposition?: 'installed_extension' | 'existing_environment' }[]
}
