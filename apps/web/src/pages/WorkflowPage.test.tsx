import { act, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '../api'
import type { Workflow } from '../types'
import { WorkflowPage } from './WorkflowPage'

vi.mock('../api', () => ({
  api: {
    workflow: vi.fn(), workflowView: vi.fn(), logs: vi.fn(), artifacts: vi.fn(), draftArtifacts: vi.fn(), checkpoint: vi.fn(),
    agents: vi.fn(), quality: vi.fn(), citations: vi.fn(), resolveCheckpoint: vi.fn(),
    action: vi.fn(), rerun: vi.fn(), upload: vi.fn(), resolveCitation: vi.fn(),
  },
}))

let socket: SocketStub
class SocketStub {
  onmessage: ((event?: MessageEvent) => void) | null = null
  constructor() { socket = this }
  close() {}
}

describe('workflow log scrolling', () => {
  afterEach(() => { vi.restoreAllMocks(); vi.clearAllMocks() })

  it('does not move the document when live logs refresh', async () => {
    vi.stubGlobal('WebSocket', SocketStub)
    const workflow: Workflow = {
      id: 'wf', template: 'comp_cumcm', title: '测试', params: {}, status: 'running',
      current_step: null, workspace_dir: 'x', enable_checkpoints: false,
      created_at: '', updated_at: '', steps: [],
    }
    vi.mocked(api.workflow).mockResolvedValue(workflow)
    vi.mocked(api.workflowView).mockResolvedValue({ workflow, checkpoint: null, counts: { agent_sessions: 0, running_agents: 0, open_quality: 0, unresolved_citations: 0, artifacts: 0 }, last_activity_at: null })
    vi.mocked(api.logs).mockResolvedValue([{ id: 1, workflow_id: 'wf', step_name: null, level: 'info', message: '日志', created_at: '' }])
    vi.mocked(api.artifacts).mockResolvedValue([])
    vi.mocked(api.draftArtifacts).mockResolvedValue({ step_run_id: null, step_name: null, status: null, artifacts: [] })
    vi.mocked(api.checkpoint).mockResolvedValue({ checkpoint: null })
    vi.mocked(api.agents).mockResolvedValue({ messages: [] })
    vi.mocked(api.quality).mockResolvedValue([])
    vi.mocked(api.citations).mockResolvedValue([])
    const scrollIntoView = vi.fn()
    Element.prototype.scrollIntoView = scrollIntoView

    render(<MemoryRouter initialEntries={['/workflows/wf']}><Routes><Route path="/workflows/:id" element={<WorkflowPage />} /></Routes></MemoryRouter>)
    await screen.findByText('日志')
    const panel = screen.getByText('日志').closest('.log-panel') as HTMLDivElement
    Object.defineProperties(panel, { scrollHeight: { value: 1000 }, clientHeight: { value: 300 }, scrollTop: { value: 200, writable: true } })
    fireEvent.scroll(panel)
    await act(async () => {
      vi.mocked(api.logs).mockResolvedValue([{ id: 2, workflow_id: 'wf', step_name: null, level: 'info', message: '新日志', created_at: '' }])
      socket.onmessage?.()
    })

    await screen.findByText('新日志')
    expect(scrollIntoView).not.toHaveBeenCalled()
    expect(panel.scrollTop).toBe(200)
    expect(screen.getByRole('button', { name: '1 条新日志，返回顶部' })).toBeInTheDocument()
    expect(api.logs).toHaveBeenCalledWith('wf', expect.objectContaining({ limit: 50, order: 'desc' }))
  })

  it('renders the newest log first', async () => {
    vi.stubGlobal('WebSocket', SocketStub)
    mockWorkflowPage({ checkpoint: null })
    vi.mocked(api.logs).mockResolvedValue([
      { id: 2, workflow_id: 'wf', step_name: null, level: 'info', message: '较新日志', created_at: '' },
      { id: 1, workflow_id: 'wf', step_name: null, level: 'info', message: '较早日志', created_at: '' },
    ])

    const { container } = renderWorkflowPage()
    await screen.findByText('较新日志')
    const messages = Array.from(container.querySelectorAll('.log-line pre')).map((node) => node.textContent)
    expect(messages).toEqual(['较新日志', '较早日志'])
  })
})

describe('draft artifact visibility', () => {
  afterEach(() => { vi.restoreAllMocks(); vi.clearAllMocks() })

  it('shows running draft artifacts separately from committed artifacts', async () => {
    vi.stubGlobal('WebSocket', SocketStub)
    mockWorkflowPage({ checkpoint: null })
    vi.mocked(api.artifacts).mockResolvedValue([
      { name: 'MODELING_REPORT.md', path: 'MODELING_REPORT.md', dir: '', size: 1024, modified_at: 1 },
    ])
    vi.mocked(api.draftArtifacts).mockResolvedValue({
      step_run_id: 'srun-1', step_name: 'comp-code', status: 'running', artifacts: [
        { name: 'main.py', path: 'code/main.py', dir: 'code', size: 26935, modified_at: 2 },
        { name: 'RESULTS.md', path: 'RESULTS.md', dir: '', size: 4559, modified_at: 2 },
      ],
    })

    const { container } = renderWorkflowPage()

    expect(await screen.findByText('运行中草稿（未提交）')).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: '正式产物文件 1' })).toBeInTheDocument()
    expect(container.querySelectorAll('.draft-artifacts .artifact-row')).toHaveLength(2)
    expect(screen.getByText('main.py')).toBeInTheDocument()
    expect(screen.getByText('通过确定性质量门禁并原子提交后才会进入正式产物')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /main\.py/ })).toHaveAttribute('href', '/editor/wf?file=code%2Fmain.py&draft=srun-1')
  })

  it('keeps draft candidates visible across a websocket refresh (coalesced loadArtifacts)', async () => {
    // Regression: loadArtifacts was refactored to coalesce overlapping calls and
    // honor the abort signal so an out-of-order/stale fetch cannot blank the
    // 文件候选区. Drive a WS 'draft' event and confirm the populated area survives
    // the refresh cycle (exercises the new promise-chain path).
    vi.stubGlobal('WebSocket', SocketStub)
    mockWorkflowPage({ checkpoint: null })
    vi.mocked(api.artifacts).mockResolvedValue([])
    vi.mocked(api.draftArtifacts).mockResolvedValue({
      step_run_id: 'srun-1', step_name: 'comp-code', status: 'running', artifacts: [
        { name: 'main.py', path: 'code/main.py', dir: 'code', size: 26935, modified_at: 2 },
      ],
    })

    // Scope every assertion to THIS render's container: the suite has no
    // testing-library cleanup() between tests, so screen.* would also see a prior
    // test's leaked DOM.
    const { container } = renderWorkflowPage()
    await screen.findAllByText('运行中草稿（未提交）')
    expect(container.querySelector('.draft-artifacts-title strong')?.textContent).toBe('运行中草稿（未提交）')
    expect(container.querySelectorAll('.draft-artifacts .artifact-row')).toHaveLength(1)

    // A burst of draft events (the scenario that used to clobber the area)
    await act(async () => {
      socket.onmessage?.({ data: JSON.stringify({ entity: 'draft', event_id: 1 }) } as MessageEvent)
      socket.onmessage?.({ data: JSON.stringify({ entity: 'draft', event_id: 2 }) } as MessageEvent)
      await new Promise((resolve) => setTimeout(resolve, 250))
    })

    expect(container.querySelector('.draft-artifacts-title strong')?.textContent).toBe('运行中草稿（未提交）')
    expect(container.querySelectorAll('.draft-artifacts .artifact-row')).toHaveLength(1)
  })

  it('keeps uncommitted drafts visible when the workflow is paused', async () => {
    vi.stubGlobal('WebSocket', SocketStub)
    mockWorkflowPage({ checkpoint: null })
    const workflow: Workflow = {
      id: 'wf', template: 'comp_cumcm', title: '测试', params: {}, status: 'paused',
      current_step: 'comp-code', workspace_dir: 'x', enable_checkpoints: true,
      created_at: '', updated_at: '', steps: [{ skill_name: 'comp-code', display_name: '编程实现', output_files: [], status: 'running' }],
    }
    vi.mocked(api.workflow).mockResolvedValue(workflow)
    vi.mocked(api.workflowView).mockResolvedValue({ workflow, checkpoint: null, counts: { agent_sessions: 0, running_agents: 0, open_quality: 0, unresolved_citations: 0, artifacts: 1 }, last_activity_at: null })
    vi.mocked(api.artifacts).mockResolvedValue([
      { name: 'MODELING_REPORT.md', path: 'MODELING_REPORT.md', dir: '', size: 1024, modified_at: 1 },
    ])
    vi.mocked(api.draftArtifacts).mockResolvedValue({
      step_run_id: 'srun-1', step_name: 'comp-code', status: 'interrupted', artifacts: [
        { name: 'main.py', path: 'code/main.py', dir: 'code', size: 26935, modified_at: 2 },
      ],
    })

    const { container } = renderWorkflowPage()

    expect(await screen.findByText('暂停草稿（未提交）')).toBeInTheDocument()
    expect(container.querySelector('.artifacts-heading h2')?.textContent).toBe('正式产物文件 1')
    expect(container.querySelector('.draft-artifacts .artifact-row span')?.textContent).toBe('main.py')
  })
})

describe('project folder action', () => {
  afterEach(() => { vi.restoreAllMocks(); vi.clearAllMocks(); delete window.amodeling })

  it('shows an actionable error when Electron cannot open the workspace', async () => {
    vi.stubGlobal('WebSocket', SocketStub)
    mockWorkflowPage({ checkpoint: null })
    const openProjectFolder = vi.fn().mockRejectedValue(new Error('无法读取工作流目录（HTTP 401）'))
    window.amodeling = {
      workflow: {
        openProjectFolder,
      },
    } as unknown as NonNullable<typeof window.amodeling>
    renderWorkflowPage()

    fireEvent.click(await screen.findByRole('button', { name: '打开项目文件夹' }))
    expect(await screen.findByText('无法读取工作流目录（HTTP 401）')).toBeInTheDocument()
    expect(openProjectFolder).toHaveBeenCalledWith('wf')
  })
})

describe('checkpoint feedback actions', () => {
  afterEach(() => { vi.restoreAllMocks(); vi.clearAllMocks() })

  it('changes the primary action to revise when feedback is present', async () => {
    vi.stubGlobal('WebSocket', SocketStub)
    mockWorkflowPage({ checkpoint: { step_name: 'comp-code', checkpoint_type: 'human', data: {} } })
    vi.mocked(api.resolveCheckpoint).mockResolvedValue({ ok: true })
    renderWorkflowPage()

    const textarea = await screen.findByPlaceholderText('输入反馈后，主按钮会提交反馈并重做当前步骤')
    expect(screen.getByRole('button', { name: '批准继续' })).toBeInTheDocument()
    fireEvent.change(textarea, { target: { value: '一级站数量应不超过 15 个' } })
    const revise = screen.getByRole('button', { name: '提交反馈并重做' })
    fireEvent.click(revise)

    expect(api.resolveCheckpoint).toHaveBeenCalledWith('wf', 'revise', { feedback: '一级站数量应不超过 15 个' })
  })

  it('requires confirmation before ignoring entered feedback', async () => {
    vi.stubGlobal('WebSocket', SocketStub)
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    mockWorkflowPage({ checkpoint: { step_name: 'comp-code', checkpoint_type: 'human', data: {} } })
    vi.mocked(api.resolveCheckpoint).mockResolvedValue({ ok: true })
    renderWorkflowPage()

    fireEvent.change(await screen.findByRole('textbox'), { target: { value: '请重算结果' } })
    fireEvent.click(screen.getByRole('button', { name: '忽略反馈并批准' }))
    expect(confirm).toHaveBeenCalled()
    expect(api.resolveCheckpoint).not.toHaveBeenCalled()

    confirm.mockReturnValue(true)
    fireEvent.click(screen.getByRole('button', { name: '忽略反馈并批准' }))
    expect(api.resolveCheckpoint).toHaveBeenCalledWith('wf', 'approve', { comment: '请重算结果', ignored_feedback: true })
  })

  it('shows citation actions directly in a citation checkpoint', async () => {
    vi.stubGlobal('WebSocket', SocketStub)
    const workflow: Workflow = {
      id: 'wf', template: 'comp_cumcm', title: '测试', params: {}, status: 'running',
      current_step: 'comp-compile-zh', workspace_dir: 'x', enable_checkpoints: true,
      created_at: '', updated_at: '', steps: [{ skill_name: 'comp-compile-zh', display_name: '编译与合规检查', output_files: [], status: 'waiting_checkpoint' }],
    }
    vi.mocked(api.workflow).mockResolvedValue(workflow)
    vi.mocked(api.workflowView).mockResolvedValue({ workflow, checkpoint: { step_name: 'comp-compile-zh', checkpoint_type: 'citation_verification', data: {} }, counts: { agent_sessions: 0, running_agents: 0, open_quality: 0, unresolved_citations: 1, artifacts: 0 }, last_activity_at: null })
    vi.mocked(api.logs).mockResolvedValue([])
    vi.mocked(api.artifacts).mockResolvedValue([])
    vi.mocked(api.draftArtifacts).mockResolvedValue({ step_run_id: null, step_name: null, status: null, artifacts: [] })
    vi.mocked(api.quality).mockResolvedValue([])
    vi.mocked(api.citations).mockResolvedValue([{ id: 'citation-1', citation_key: 'needs-review', title: '待确认文献', authors: [], year: 2024, doi: '10.1000/test', status: 'unverified', sources: ['crossref'], evidence: {}, user_confirmed: false }])
    vi.mocked(api.resolveCitation).mockResolvedValue({} as never)

    renderWorkflowPage()

    expect(await screen.findByText('[needs-review] 待确认文献')).toBeInTheDocument()
    fireEvent.click(screen.getAllByRole('button', { name: '人工确认' })[0])
    expect(api.resolveCitation).toHaveBeenCalledWith('wf', 'needs-review', 'confirm')
  })
})

function mockWorkflowPage({ checkpoint }: { checkpoint: null | { step_name: string; checkpoint_type: string; data: Record<string, unknown> } }) {
  const workflow: Workflow = {
    id: 'wf', template: 'comp_cumcm', title: '测试', params: {}, status: 'running',
    current_step: 'comp-code', workspace_dir: 'x', enable_checkpoints: true,
    created_at: '', updated_at: '', steps: [{ skill_name: 'comp-code', display_name: '编程实现', output_files: [], status: checkpoint ? 'waiting_checkpoint' : 'running' }],
  }
  vi.mocked(api.workflow).mockResolvedValue(workflow)
  vi.mocked(api.workflowView).mockResolvedValue({ workflow, checkpoint, counts: { agent_sessions: 0, running_agents: 0, open_quality: 0, unresolved_citations: 0, artifacts: 0 }, last_activity_at: null })
  vi.mocked(api.logs).mockResolvedValue([])
  vi.mocked(api.artifacts).mockResolvedValue([])
  vi.mocked(api.draftArtifacts).mockResolvedValue({ step_run_id: null, step_name: null, status: null, artifacts: [] })
  vi.mocked(api.checkpoint).mockResolvedValue({ checkpoint })
  vi.mocked(api.agents).mockResolvedValue({ messages: [] })
  vi.mocked(api.quality).mockResolvedValue([])
  vi.mocked(api.citations).mockResolvedValue([])
}

function renderWorkflowPage() {
  return render(<MemoryRouter initialEntries={['/workflows/wf']}><Routes><Route path="/workflows/:id" element={<WorkflowPage />} /></Routes></MemoryRouter>)
}
