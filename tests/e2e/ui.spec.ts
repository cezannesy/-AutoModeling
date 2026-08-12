import { expect, test, type Page, type Route } from '@playwright/test'

const WORKFLOW_ID = 'wf-e2e'
const WORKFLOW_PATH = `/workflow/${WORKFLOW_ID}`

type Checkpoint = { step_name: string; checkpoint_type: string; data: Record<string, unknown> }

interface MockState {
  workflow: Record<string, unknown> & { steps: Array<Record<string, unknown>> }
  checkpoint: Checkpoint | null
  includeLatestLog: boolean
  checkpointActions: Array<{ action: string; data: Record<string, unknown> }>
  rerunSkills: string[]
  citationActions: Array<{ key: string; action: string }>
  editorRequests: Array<Record<string, unknown>>
  requestedArtifactPaths: string[]
  requestedDownloads: string[]
  editorContent: string
  citationStatus: 'pending' | 'verified'
}

function makeState(): MockState {
  return {
    workflow: {
      id: WORKFLOW_ID,
      template: 'comp_cumcm',
      title: '2024 国赛 C 题严格复现',
      params: { output_format: 'pdf', validation_mode: 'strict' },
      status: 'running',
      current_step: 'comp-code',
      workspace_dir: 'C:/AModeling/workspaces/wf-e2e',
      enable_checkpoints: true,
      created_at: '2026-07-23T08:00:00+08:00',
      updated_at: '2026-07-23T09:30:00+08:00',
      steps: [
        step('comp-prob-analysis', '赛题分析', 'completed', true),
        step('comp-modeling', '建模求解', 'completed', true),
        step('comp-code', '编程实现', 'waiting_checkpoint', true),
        step('paper-figure', '数据图表', 'pending'),
        step('paper-figure-html', '流程与架构图绘制', 'pending'),
        step('comp-paper-zh', '竞赛论文撰写', 'pending', true),
        step('comp-compile-zh', '编译与合规检查', 'pending'),
        step('auto-paper-improvement-loop', '论文自动改进', 'pending'),
      ],
    },
    checkpoint: { step_name: 'comp-code', checkpoint_type: 'human', data: { expires_in: 600 } },
    includeLatestLog: false,
    checkpointActions: [],
    rerunSkills: [],
    citationActions: [],
    editorRequests: [],
    requestedArtifactPaths: [],
    requestedDownloads: [],
    editorContent: '\\section{模型建立}\n当前总成本为 29087.8183 万元。\n',
    citationStatus: 'pending',
  }
}

function step(skill_name: string, display_name: string, status: string, has_checkpoint = false) {
  return {
    skill_name,
    display_name,
    status,
    has_checkpoint,
    output_files: [],
    started_at: status === 'pending' ? null : '2026-07-23T08:10:00+08:00',
    completed_at: status === 'completed' ? '2026-07-23T08:20:00+08:00' : null,
  }
}

function mockLogs(includeLatest: boolean) {
  const ids = Array.from({ length: 60 }, (_, index) => 80 - index)
  if (includeLatest) ids.unshift(81)
  return ids.map((id) => ({
    id,
    workflow_id: WORKFLOW_ID,
    step_name: id % 4 === 0 ? 'comp-code' : id % 3 === 0 ? 'comp-modeling' : null,
    level: id === 67 ? 'warning' : 'info',
    message: id === 81 ? '发现 1 条新日志，保持当前阅读位置。' : `执行记录 ${String(id).padStart(2, '0')}：已核验输入、工具结果与产物哈希。`,
    created_at: `2026-07-23T09:${String(id % 60).padStart(2, '0')}:00+08:00`,
  }))
}

const artifacts = [
  { name: 'main.py', path: 'code/main.py', dir: 'code', size: 15342, modified_at: 1 },
  { name: 'all_results.json', path: 'figures/all_results.json', dir: 'figures', size: 6240, modified_at: 2 },
  { name: 'main.tex', path: 'paper/main.tex', dir: 'paper', size: 42880, modified_at: 3 },
  { name: 'main.pdf', path: 'paper/main.pdf', dir: 'paper', size: 734003, modified_at: 4 },
  { name: 'raw output.bin', path: 'results/raw output.bin', dir: 'results', size: 4096, modified_at: 5 },
]

const agentState = {
  tasks: [
    { id: 'task-root', workflow_id: WORKFLOW_ID, step_name: 'comp-code', role: 'root', kind: 'writer', status: 'running', attempt: 1, created_at: '2026-07-23T09:20:00+08:00' },
    { id: 'task-review', workflow_id: WORKFLOW_ID, step_name: 'comp-code', role: 'scientific_numeric', kind: 'reviewer', status: 'completed', attempt: 1, created_at: '2026-07-23T09:18:00+08:00' },
  ],
  messages: [
    { id: 1, task_id: 'task-review', role: 'scientific_numeric', message_type: 'review', content: '数值与 all_results.json 一致，建议保留敏感性分析。', created_at: '2026-07-23T09:19:00+08:00' },
    { id: 2, task_id: 'task-root', role: 'root', message_type: 'progress', content: '正在执行干净镜像复跑。', created_at: '2026-07-23T09:21:00+08:00' },
  ],
}

const qualityIssues = [
  { id: 'issue-1', round: 1, category: 'numeric_traceability', severity: 'P1', status: 'open', file_path: 'paper/main.tex', line_number: 128, evidence: '论文表 4 的费用单位缺失。', suggestion: '补充“万元”并重新核对 JSON。' },
]

function citations(state: MockState) {
  return [
    { id: 'cite-1', citation_key: 'zhang2024', title: '农作物种植策略优化研究', authors: ['张三'], year: 2024, doi: null, status: state.citationStatus, sources: state.citationStatus === 'verified' ? ['user_confirmation'] : ['Crossref'], evidence: {}, user_confirmed: state.citationStatus === 'verified' },
    { id: 'cite-2', citation_key: 'doi-ok', title: 'Robust Crop Planning', authors: ['J. Smith'], year: 2023, doi: '10.1000/crop.2023.1', status: 'verified', sources: ['Crossref', 'OpenAlex'], evidence: {}, user_confirmed: false },
  ]
}

async function installMockSocket(page: Page) {
  await page.addInitScript(() => {
    const sockets: Array<{ closed: boolean; onmessage: null | (() => void) }> = []
    class TestWebSocket {
      closed = false
      onmessage: null | (() => void) = null
      constructor() { sockets.push(this) }
      close() { this.closed = true }
    }
    Object.defineProperty(window, 'WebSocket', { configurable: true, value: TestWebSocket })
    Object.defineProperty(window, '__emitWorkflowSocket', {
      configurable: true,
      value: () => sockets.filter((socket) => !socket.closed).forEach((socket) => socket.onmessage?.()),
    })
  })
}

async function installApiMock(page: Page, state: MockState) {
  await page.route('**/api/**', async (route) => handleApi(route, state))
}

async function handleApi(route: Route, state: MockState) {
  const request = route.request()
  const url = new URL(request.url())
  const path = decodeURIComponent(url.pathname)
  const method = request.method()
  const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

  if (path === '/api/health') return json({ ok: true, name: 'AModeling', version: '0.1.0' })
  if (path === '/api/templates') return json({ templates: [] })
  if (path === '/api/workflows' && method === 'GET') return json({ workflows: [state.workflow] })
  if (path === `/api/workflows/${WORKFLOW_ID}` && method === 'GET') return json(state.workflow)
  if (path === `/api/workflows/${WORKFLOW_ID}/logs`) return json({ logs: mockLogs(state.includeLatestLog) })
  if (path === `/api/workflows/${WORKFLOW_ID}/artifacts` && method === 'GET') return json({ artifacts })
  if (path === `/api/workflows/${WORKFLOW_ID}/checkpoints/current`) return json({ checkpoint: state.checkpoint })
  if (path === `/api/workflows/${WORKFLOW_ID}/agents`) return json(agentState)
  if (path === `/api/workflows/${WORKFLOW_ID}/quality`) return json({ issues: qualityIssues })
  if (path === `/api/workflows/${WORKFLOW_ID}/citations`) return json({ citations: citations(state) })

  if (path === `/api/workflows/${WORKFLOW_ID}/checkpoints/resolve` && method === 'POST') {
    state.checkpointActions.push(request.postDataJSON())
    return json({ ok: true })
  }
  const rerunMatch = path.match(new RegExp(`^/api/workflows/${WORKFLOW_ID}/steps/(.+)/rerun$`))
  if (rerunMatch && method === 'POST') {
    state.rerunSkills.push(rerunMatch[1])
    return json({ ok: true })
  }
  const actionMatch = path.match(new RegExp(`^/api/workflows/${WORKFLOW_ID}/(start|pause|resume|restart)$`))
  if (actionMatch && method === 'POST') return json({ ok: true })
  const citationMatch = path.match(new RegExp(`^/api/workflows/${WORKFLOW_ID}/citations/(.+)/resolve$`))
  if (citationMatch && method === 'POST') {
    const body = request.postDataJSON() as { action: string }
    state.citationActions.push({ key: citationMatch[1], action: body.action })
    if (citationMatch[1] === 'zhang2024' && body.action === 'confirm') state.citationStatus = 'verified'
    return json(citations(state).find((item) => item.citation_key === citationMatch[1]))
  }

  if (path === `/api/editor/${WORKFLOW_ID}/file` && method === 'GET') {
    return json({ path: url.searchParams.get('path'), content: state.editorContent, content_hash: 'hash-original' })
  }
  if (path === `/api/editor/${WORKFLOW_ID}/file` && method === 'PUT') {
    const body = request.postDataJSON() as Record<string, unknown>
    state.editorRequests.push({ endpoint: 'save', ...body })
    state.editorContent = String(body.content ?? state.editorContent)
    return json({ ok: true, content_hash: 'hash-saved', invalidated_steps: ['comp-compile-zh'] })
  }
  if (path === `/api/editor/${WORKFLOW_ID}/ai` && method === 'POST') {
    const body = request.postDataJSON() as Record<string, unknown>
    state.editorRequests.push({ endpoint: 'ai', ...body })
    return json({
      id: 'proposal-1', workflow_id: WORKFLOW_ID, file_path: String(body.path), mode: String(body.mode), instruction: String(body.instruction),
      explanation: '已根据数值血缘补充单位，应用前请检查 diff。', status: 'pending',
      proposed_content: '\\section{模型建立}\n当前总成本为 29087.8183 万元，来源见 all_results.json。\n',
      diff: '@@ -1,2 +1,2 @@\n \\section{模型建立}\n-当前总成本为 29087.8183 万元。\n+当前总成本为 29087.8183 万元，来源见 all_results.json。',
      created_at: '2026-07-23T09:40:00+08:00',
    })
  }
  if (path === `/api/editor/${WORKFLOW_ID}/proposals/proposal-1/apply` && method === 'POST') {
    state.editorContent = '\\section{模型建立}\n当前总成本为 29087.8183 万元，来源见 all_results.json。\n'
    state.editorRequests.push({ endpoint: 'apply', proposal_id: 'proposal-1' })
    return json({ ok: true, applied: true, path: 'paper/main.tex', validation: { status: 'passed', blocking: false, summary: '预处理与编译检查通过', checks: [] } })
  }
  if (path === `/api/editor/${WORKFLOW_ID}/proposals/proposal-1/reject` && method === 'POST') return json({ ok: true })
  if (path === `/api/editor/${WORKFLOW_ID}/undo` && method === 'POST') return json({ ok: true, path: url.searchParams.get('path') })

  if (path.startsWith(`/api/workflows/${WORKFLOW_ID}/artifacts/`) && method === 'GET') {
    const artifactPath = path.slice(`/api/workflows/${WORKFLOW_ID}/artifacts/`.length)
    state.requestedArtifactPaths.push(artifactPath)
    if (artifactPath === 'paper/main.pdf') {
      return route.fulfill({ status: 200, contentType: 'application/pdf', body: '%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n%%EOF' })
    }
    return route.fulfill({ status: 200, contentType: 'application/octet-stream', body: 'artifact-data' })
  }
  if (path === `/api/editor/${WORKFLOW_ID}/download` && method === 'GET') {
    const requestedPath = url.searchParams.get('path') ?? ''
    state.requestedDownloads.push(requestedPath)
    const filename = requestedPath.split('/').at(-1) || 'download.bin'
    return route.fulfill({
      status: 200,
      contentType: requestedPath.endsWith('.pdf') ? 'application/pdf' : 'application/octet-stream',
      headers: { 'Content-Disposition': `attachment; filename="${filename}"` },
      body: requestedPath.endsWith('.pdf') ? '%PDF-1.4\n%%EOF' : 'binary-result',
    })
  }

  return json({ detail: `Unexpected mocked API request: ${method} ${path}` }, 501)
}

async function acceptDisclaimer(page: Page) {
  const dialog = page.getByRole('dialog', { name: '使用须知与责任声明' })
  await expect(dialog).toBeVisible()
  await dialog.getByRole('checkbox').check()
  await dialog.getByRole('button', { name: '同意并进入' }).click()
  await expect(dialog).toBeHidden()
}

async function openWorkflow(page: Page, state: MockState) {
  await installMockSocket(page)
  await installApiMock(page, state)
  await page.goto(WORKFLOW_PATH)
  await acceptDisclaimer(page)
  await expect(page.getByRole('heading', { name: '2024 国赛 C 题严格复现' })).toBeVisible()
}

async function assertNoHorizontalOverflow(page: Page) {
  const result = await page.evaluate(() => {
    const root = document.documentElement
    const rightEdge = root.clientWidth + 1
    const offenders = Array.from(document.querySelectorAll<HTMLElement>('body *'))
      .filter((element) => {
        const style = getComputedStyle(element)
        if (
          style.position === 'fixed' || style.display === 'none' || element.closest('.monaco-editor') ||
          element.matches('.monaco-aria-container, .monaco-alert, .monaco-status')
        ) return false
        const rect = element.getBoundingClientRect()
        return rect.width > 0 && (rect.right > rightEdge || rect.left < -1)
      })
      .slice(0, 8)
      .map((element) => `${element.tagName.toLowerCase()}.${element.className}`)
    return { clientWidth: root.clientWidth, scrollWidth: root.scrollWidth, offenders }
  })
  expect(result, `horizontal overflow: ${JSON.stringify(result)}`).toEqual({
    clientWidth: result.clientWidth,
    scrollWidth: result.clientWidth,
    offenders: [],
  })
}

test('每次启动均显示完整且阻塞的免责声明', async ({ page }) => {
  const state = makeState()
  await installMockSocket(page)
  await installApiMock(page, state)
  await page.goto(WORKFLOW_PATH)

  const dialog = page.getByRole('dialog', { name: '使用须知与责任声明' })
  await expect(dialog).toBeVisible()
  await expect(dialog.locator('.disclaimer-clauses li')).toHaveCount(9)
  await expect(dialog.getByText('本工具为 AI 辅助科研工具', { exact: false })).toBeVisible()
  await expect(dialog.getByText('第三方 API', { exact: false })).toBeVisible()
  await expect(dialog.getByRole('button', { name: '同意并进入' })).toBeDisabled()
  await acceptDisclaimer(page)

  await page.reload()
  await expect(page.getByRole('dialog', { name: '使用须知与责任声明' })).toBeVisible()
})

test('实时日志倒序显示且刷新时保持可见锚点', async ({ page }) => {
  const state = makeState()
  await openWorkflow(page, state)
  const panel = page.locator('.log-panel')
  await expect(panel.locator('.log-line').first()).toHaveAttribute('data-log-id', '80')
  await expect(panel.locator('.log-line').nth(1)).toHaveAttribute('data-log-id', '79')

  const anchor = await panel.evaluate((element) => {
    element.scrollTop = 720
    element.dispatchEvent(new Event('scroll', { bubbles: true }))
    const panelTop = element.getBoundingClientRect().top
    const line = Array.from(element.querySelectorAll<HTMLElement>('.log-line')).find((item) => item.getBoundingClientRect().bottom > panelTop + 8)
    if (!line) throw new Error('No visible log anchor')
    return { id: line.dataset.logId!, offset: line.getBoundingClientRect().top - panelTop }
  })

  state.includeLatestLog = true
  await page.evaluate(() => (window as Window & { __emitWorkflowSocket?: () => void }).__emitWorkflowSocket?.())
  await expect(page.getByRole('button', { name: '1 条新日志，返回顶部' })).toBeVisible()
  await expect(panel.locator('.log-line').first()).toHaveAttribute('data-log-id', '81')
  const offsetAfter = await panel.locator(`[data-log-id="${anchor.id}"]`).evaluate((element) => {
    const panelElement = element.closest('.log-panel')!
    return element.getBoundingClientRect().top - panelElement.getBoundingClientRect().top
  })
  expect(Math.abs(offsetAfter - anchor.offset)).toBeLessThanOrEqual(2)

  await page.getByRole('button', { name: '1 条新日志，返回顶部' }).click()
  expect(await panel.evaluate((element) => element.scrollTop)).toBeLessThanOrEqual(1)
})

test('检查点反馈使用 revise，停止与已完成步骤重跑均命中明确接口', async ({ page }) => {
  const state = makeState()
  await openWorkflow(page, state)
  await page.getByPlaceholder('输入反馈后，主按钮会提交反馈并重做当前步骤').fill('一级站数量应不超过 15 个，并重新运行敏感性分析。')
  await page.getByRole('button', { name: '提交反馈并重做' }).click()
  await expect.poll(() => state.checkpointActions.length).toBe(1)
  expect(state.checkpointActions[0]).toEqual({ action: 'revise', data: { feedback: '一级站数量应不超过 15 个，并重新运行敏感性分析。' } })

  page.once('dialog', (dialog) => dialog.accept())
  await page.getByRole('button', { name: '停止' }).click()
  await expect.poll(() => state.checkpointActions.length).toBe(2)
  expect(state.checkpointActions[1]).toEqual({ action: 'stop', data: {} })

  await page.getByRole('button', { name: '重跑此步' }).first().click()
  await expect.poll(() => state.rerunSkills).toContain('comp-prob-analysis')
})

test('Agent 面板与质量引用面板展示可追踪状态并处理引用', async ({ page }) => {
  const state = makeState()
  await openWorkflow(page, state)

  await page.getByRole('button', { name: /Agents/ }).click()
  await expect(page.locator('.agent-task strong', { hasText: 'scientific_numeric' })).toBeVisible()
  await expect(page.locator('.agent-task strong', { hasText: 'root' })).toBeVisible()
  await page.getByText('最近 Agent 消息').click()
  await expect(page.getByText('正在执行干净镜像复跑。')).toBeVisible()

  await page.getByRole('button', { name: /质量与引用/ }).click()
  await expect(page.getByText('论文表 4 的费用单位缺失。')).toBeVisible()
  await expect(page.getByText('[zhang2024] 农作物种植策略优化研究')).toBeVisible()
  await page.getByRole('button', { name: '人工确认' }).click()
  await expect.poll(() => state.citationActions).toEqual([{ key: 'zhang2024', action: 'confirm' }])
  await expect(page.getByText('verified', { exact: true }).first()).toBeVisible()
})

test('编辑器 AI 先展示 diff，再通过受控提案接口应用', async ({ page }) => {
  const state = makeState()
  const externalRequests: string[] = []
  page.on('request', (request) => {
    const url = new URL(request.url())
    if (url.protocol.startsWith('http') && url.hostname !== '127.0.0.1' && url.hostname !== 'localhost') externalRequests.push(request.url())
  })
  await page.route('https://cdn.jsdelivr.net/**', (route) => route.abort())
  await installApiMock(page, state)
  await page.goto(`/editor/${WORKFLOW_ID}?file=${encodeURIComponent('paper/main.tex')}`)
  await acceptDisclaimer(page)
  await expect(page.getByRole('heading', { name: 'AI 编辑助手' })).toBeVisible()
  await expect(page.locator('.monaco-editor')).toBeVisible()
  expect(externalRequests).toEqual([])

  await page.getByLabel('操作').selectOption('rewrite')
  await page.getByPlaceholder('描述需要检查或修改的内容').fill('补充结果数值来源与单位。')
  await page.getByRole('button', { name: '提交' }).click()
  await expect(page.getByText('AI 结果')).toBeVisible()
  await expect(page.locator('.proposal-diff')).toContainText('+当前总成本为 29087.8183 万元，来源见 all_results.json。')
  expect(state.editorRequests.find((item) => item.endpoint === 'ai')).toMatchObject({ path: 'paper/main.tex', mode: 'rewrite', instruction: '补充结果数值来源与单位。' })

  await page.getByRole('button', { name: '应用' }).click()
  await expect.poll(() => state.editorRequests.some((item) => item.endpoint === 'apply')).toBe(true)
  await expect(page.locator('.assistant-message')).toHaveText('预处理与编译检查通过')
  await expect(page.locator('.proposal-heading')).toContainText('applied')
  await assertNoHorizontalOverflow(page)
})

test('编辑器以真实产物路径预览 PDF 并下载 PDF 与二进制文件', async ({ page }) => {
  const state = makeState()
  await installApiMock(page, state)
  await page.goto(`/editor/${WORKFLOW_ID}?file=${encodeURIComponent('paper/main.pdf')}`)
  await acceptDisclaimer(page)

  const pdfFrame = page.getByTitle('PDF preview: paper/main.pdf')
  await expect(pdfFrame).toHaveAttribute('src', `/api/workflows/${WORKFLOW_ID}/artifacts/paper/main.pdf`)
  await expect.poll(() => state.requestedArtifactPaths).toContain('paper/main.pdf')
  const pdfDownloadPromise = page.waitForEvent('download')
  await page.locator('.binary-preview-bar').getByRole('link', { name: '下载' }).click()
  expect((await pdfDownloadPromise).suggestedFilename()).toBe('main.pdf')

  await page.getByRole('button', { name: /results\/raw output\.bin/ }).click()
  await expect(page.getByText('results/raw output.bin', { exact: true }).last()).toBeVisible()
  const binaryDownloadPromise = page.waitForEvent('download')
  await page.getByRole('link', { name: '下载文件' }).click()
  expect((await binaryDownloadPromise).suggestedFilename()).toBe('raw output.bin')
  expect(state.requestedDownloads).toEqual(['paper/main.pdf', 'results/raw output.bin'])
  await assertNoHorizontalOverflow(page)
})

test('工作流工作台在 Windows 100/125/150% 缩放下无横向溢出并匹配截图', async ({ page }) => {
  const state = makeState()
  await openWorkflow(page, state)
  await page.getByRole('button', { name: /Agents/ }).click()
  await assertNoHorizontalOverflow(page)
  await page.evaluate(() => window.scrollTo(0, 0))
  await expect(page).toHaveScreenshot('workflow-command-surface.png', {
    fullPage: true,
    animations: 'disabled',
    caret: 'hide',
  })
})
