import type { AgentMessage, AgentRoleBinding, Artifact, CitationRecord, CompetitionTemplate, ConnectionProfile, DependencyReport, DraftArtifactInventory, EditorProposal, LatexPackageRequest, QualityIssue, ResourceProfile, RuntimeAgentSession, StepBinding, SubagentRun, Workflow, WorkflowLog, WorkflowView } from './types'

const jsonHeaders = { 'Content-Type': 'application/json' }

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, init)
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`
    try {
      const body = await response.json()
      detail = typeof body.detail === 'string' ? body.detail : body.detail?.message ?? JSON.stringify(body.detail ?? body)
    } catch {
      // preserve status detail
    }
    throw new Error(detail)
  }
  return response.json() as Promise<T>
}

export interface WorkflowLogQuery {
  limit?: number
  order?: 'asc' | 'desc'
  beforeId?: number
  afterId?: number
  signal?: AbortSignal
}

export const api = {
  health: () => request<{ ok: boolean; name: string; version: string }>('/api/health'),
  templates: async () => (await request<{ templates: CompetitionTemplate[] }>('/api/templates')).templates,
  workflows: async () => (await request<{ workflows: Workflow[] }>('/api/workflows')).workflows,
  workflow: (id: string) => request<Workflow>(`/api/workflows/${id}`),
  workflowView: (id: string, signal?: AbortSignal) => request<WorkflowView>(`/api/v2/workflows/${id}/view`, signal ? { signal } : undefined),
  createWorkflow: (body: object) => request<Workflow>('/api/workflows', { method: 'POST', headers: jsonHeaders, body: JSON.stringify(body) }),
  importWorkflow: (file: File) => { const body = new FormData(); body.append('file', file); return request<Workflow>('/api/workflows/import', { method: 'POST', body }) },
  action: (id: string, action: string) => request<{ ok: boolean }>(`/api/workflows/${id}/${action}`, { method: 'POST' }),
  rerun: (id: string, skill: string) => request<{ ok: boolean }>(`/api/workflows/${id}/steps/${encodeURIComponent(skill)}/rerun`, { method: 'POST' }),
  deleteWorkflow: (id: string) => request<{ ok: boolean }>(`/api/workflows/${id}`, { method: 'DELETE' }),
  logs: async (id: string, query: WorkflowLogQuery = {}) => {
    const params = new URLSearchParams({
      limit: String(query.limit ?? 1000),
      order: query.order ?? 'asc',
    })
    if (query.beforeId !== undefined) params.set('before_id', String(query.beforeId))
    if (query.afterId !== undefined) params.set('after_id', String(query.afterId))
    return (await request<{ logs: WorkflowLog[] }>(`/api/workflows/${id}/logs?${params}`, query.signal ? { signal: query.signal } : undefined)).logs
  },
  checkpoint: (id: string) => request<{ checkpoint: null | { step_name: string; checkpoint_type: string; data: Record<string, unknown> } }>(`/api/workflows/${id}/checkpoints/current`),
  resolveCheckpoint: (id: string, action: string, data: object = {}) => request<{ ok: boolean }>(`/api/workflows/${id}/checkpoints/resolve`, { method: 'POST', headers: jsonHeaders, body: JSON.stringify({ action, data }) }),
  artifacts: async (id: string, signal?: AbortSignal) => (await request<{ artifacts: Artifact[] }>(`/api/workflows/${id}/artifacts`, signal ? { signal } : undefined)).artifacts,
  draftArtifacts: (id: string, signal?: AbortSignal) => request<DraftArtifactInventory>(`/api/workflows/${id}/artifacts/drafts`, signal ? { signal } : undefined),
  draftArtifactText: async (id: string, stepRunId: string, path: string) => {
    const response = await fetch(`/api/workflows/${id}/artifacts/drafts/${encodeURIComponent(stepRunId)}/${path.split('/').map(encodeURIComponent).join('/')}`)
    if (!response.ok) throw new Error(`${response.status} ${response.statusText}`)
    return response.text()
  },
  artifactText: async (id: string, path: string) => {
    const response = await fetch(`/api/workflows/${id}/artifacts/${path.split('/').map(encodeURIComponent).join('/')}`)
    if (!response.ok) throw new Error(`${response.status} ${response.statusText}`)
    return response.text()
  },
  updateArtifact: (id: string, path: string, content: string) => request<{ ok: boolean }>(`/api/workflows/${id}/artifacts/${path.split('/').map(encodeURIComponent).join('/')}`, { method: 'PUT', headers: jsonHeaders, body: JSON.stringify({ content }) }),
  editorFile: (id: string, path: string) => request<{ path: string; content: string; content_hash: string }>(`/api/editor/${id}/file?path=${encodeURIComponent(path)}`),
  saveEditorFile: (id: string, path: string, content: string, originalHash: string) => request<{ ok: boolean; content_hash: string; invalidated_steps: string[] }>(`/api/editor/${id}/file`, { method: 'PUT', headers: jsonHeaders, body: JSON.stringify({ path, content, original_hash: originalHash }) }),
  upload: async (id: string, files: File[], targetDir = 'user_data') => {
    const data = new FormData()
    for (const file of files) data.append('files', file)
    data.append('target_dir', targetDir)
    return request<{ ok: boolean; files: object[] }>(`/api/workflows/${id}/artifacts/upload`, { method: 'POST', body: data })
  },
  connections: async () => (await request<{ connections: ConnectionProfile[] }>('/api/connections')).connections,
  createConnection: (body: object) => request<ConnectionProfile>('/api/connections', { method: 'POST', headers: jsonHeaders, body: JSON.stringify(body) }),
  updateConnection: (id: string, body: object) => request<ConnectionProfile>(`/api/connections/${id}`, { method: 'PUT', headers: jsonHeaders, body: JSON.stringify(body) }),
  testConnection: (id: string, model_id?: string) => request<{ ok: boolean; message: string }>(`/api/connections/${id}/test`, { method: 'POST', headers: jsonHeaders, body: JSON.stringify({ model_id }) }),
  probeConnection: (id: string, model_id?: string) => request<Record<string, unknown>>(`/api/connections/${id}/probe`, { method: 'POST', headers: jsonHeaders, body: JSON.stringify({ model_id }) }),
  connectionCapabilities: (id: string, model_id?: string) => request<{ connection_id: string; model: string; endpoint: string; capabilities: Record<string, unknown> }>(`/api/connections/${id}/capabilities${model_id ? `?model_id=${encodeURIComponent(model_id)}` : ''}`),
  resetConnectionCapabilities: (id: string, model_id?: string) => request<{ ok: boolean }>(`/api/connections/${id}/capabilities${model_id ? `?model_id=${encodeURIComponent(model_id)}` : ''}`, { method: 'DELETE' }),
  bindings: async () => (await request<{ bindings: StepBinding[] }>('/api/connections/bindings/all')).bindings,
  putBinding: (binding: StepBinding) => request<StepBinding>(`/api/connections/bindings/${encodeURIComponent(binding.skill_name)}`, { method: 'PUT', headers: jsonHeaders, body: JSON.stringify(binding) }),
  roleBindings: async () => (await request<{ bindings: AgentRoleBinding[] }>('/api/connections/role-bindings/all')).bindings,
  putRoleBinding: (binding: AgentRoleBinding) => request<AgentRoleBinding>(`/api/connections/role-bindings/${encodeURIComponent(binding.skill_name)}/${encodeURIComponent(binding.role)}`, { method: 'PUT', headers: jsonHeaders, body: JSON.stringify(binding) }),
  resourceProfile: () => request<ResourceProfile>('/api/settings/resource-profile'),
  putResourceProfile: (profile: ResourceProfile['configured']) => request<ResourceProfile>('/api/settings/resource-profile', { method: 'PUT', headers: jsonHeaders, body: JSON.stringify({ profile }) }),
  dependencies: () => request<DependencyReport>('/api/settings/dependencies'),
  settings: async () => (await request<{ settings: Record<string, string> }>('/api/settings')).settings,
  putSettings: (settings: Record<string, string>) => request<{ ok: boolean }>('/api/settings', { method: 'PUT', headers: jsonHeaders, body: JSON.stringify({ settings }) }),
  agents: (id: string, messageLimit = 20) => request<{ messages: AgentMessage[]; runtime_sessions?: RuntimeAgentSession[]; subagent_runs?: SubagentRun[] }>(`/api/workflows/${id}/agents?message_limit=${messageLimit}`),
  quality: async (id: string) => (await request<{ issues: QualityIssue[] }>(`/api/workflows/${id}/quality`)).issues,
  citations: async (id: string) => (await request<{ citations: CitationRecord[] }>(`/api/workflows/${id}/citations`)).citations,
  resolveCitation: (id: string, citationKey: string, action: 'confirm' | 'delete' | 'retry') => request<CitationRecord>(`/api/workflows/${id}/citations/${encodeURIComponent(citationKey)}/resolve`, { method: 'POST', headers: jsonHeaders, body: JSON.stringify({ action }) }),
  editorAI: (id: string, body: object) => request<EditorProposal>(`/api/editor/${id}/ai`, { method: 'POST', headers: jsonHeaders, body: JSON.stringify(body) }),
  editorProposals: async (id: string) => (await request<{ proposals: EditorProposal[] }>(`/api/editor/${id}/proposals`)).proposals,
  applyEditorProposal: (id: string, proposalId: string) => request<{ ok: boolean; applied: boolean; path: string; validation: { status: string; blocking: boolean; summary: string; checks: Record<string, unknown>[] } }>(`/api/editor/${id}/proposals/${proposalId}/apply`, { method: 'POST' }),
  rejectEditorProposal: (id: string, proposalId: string) => request<{ ok: boolean }>(`/api/editor/${id}/proposals/${proposalId}/reject`, { method: 'POST' }),
  undoEditor: (id: string, path: string) => request<{ ok: boolean; path: string }>(`/api/editor/${id}/undo?path=${encodeURIComponent(path)}`, { method: 'POST' }),
  compilePaper: (id: string) => request<{ ok: boolean; pdf: string }>(`/api/editor/${id}/compile`, { method: 'POST' }),
  latexPackages: (id: string) => request<{ requests: LatexPackageRequest[]; pending: LatexPackageRequest[] }>(`/api/editor/${id}/latex/missing-packages`),
  installLatexPackages: (id: string, requestIds: string[]) => request<{ ok: boolean; installed: LatexPackageRequest[]; pdf: string }>(`/api/editor/${id}/latex/install-packages`, { method: 'POST', headers: jsonHeaders, body: JSON.stringify({ request_ids: requestIds, confirmed: true }) }),
}
