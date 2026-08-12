import { Activity, Bot, Check, ChevronDown, Download, Edit3, File, FolderOpen, Pause, Play, RefreshCw, RotateCcw, ShieldCheck, Square, Trash2, Upload } from 'lucide-react'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { api } from '../api'
import { StatusBadge } from '../components/StatusBadge'
import type { AgentMessage, Artifact, CitationRecord, DraftArtifactInventory, QualityIssue, RuntimeAgentSession, SubagentRun, Workflow, WorkflowLog, WorkflowView } from '../types'

type OutputTab = 'logs' | 'agents' | 'quality'
type Checkpoint = { step_name: string; checkpoint_type: string; data: Record<string, unknown> }
const LOG_PAGE_SIZE = 50

export function WorkflowPage() {
  const { id = '' } = useParams()
  const [workflow, setWorkflow] = useState<Workflow | null>(null)
  const [logs, setLogs] = useState<WorkflowLog[]>([])
  const [artifacts, setArtifacts] = useState<Artifact[]>([])
  const [draftArtifacts, setDraftArtifacts] = useState<DraftArtifactInventory>({ step_run_id: null, step_name: null, status: null, artifacts: [] })
  const [checkpoint, setCheckpoint] = useState<Checkpoint | null>(null)
  const [messages, setMessages] = useState<AgentMessage[]>([])
  const [runtimeSessions, setRuntimeSessions] = useState<RuntimeAgentSession[]>([])
  const [subagentRuns, setSubagentRuns] = useState<SubagentRun[]>([])
  const [issues, setIssues] = useState<QualityIssue[]>([])
  const [citations, setCitations] = useState<CitationRecord[]>([])
  const [summaryCounts, setSummaryCounts] = useState({ running_agents: 0, open_quality: 0, unresolved_citations: 0, artifacts: 0 })
  const [executionConfig, setExecutionConfig] = useState<WorkflowView['execution_config']>(null)
  const [tab, setTab] = useState<OutputTab>('logs')
  const [feedback, setFeedback] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [newLogCount, setNewLogCount] = useState(0)
  const [hasOlderLogs, setHasOlderLogs] = useState(true)
  const [loadingOlderLogs, setLoadingOlderLogs] = useState(false)
  const logPanel = useRef<HTMLDivElement>(null)
  const logsRef = useRef<WorkflowLog[]>([])
  const isAtLogTop = useRef(true)
  const loadingOlderLogsRef = useRef(false)
  const pendingLogAdjustment = useRef<{ scrollHeight: number; scrollTop: number } | null>(null)
  const fileRef = useRef<HTMLInputElement>(null)
  const generationRef = useRef(0)
  const abortRef = useRef<AbortController | null>(null)
  const criticalInFlight = useRef<Promise<void> | null>(null)
  const criticalDirty = useRef(false)
  const artifactsInFlight = useRef<Promise<void> | null>(null)
  const artifactsDirty = useRef(false)
  const eventTimer = useRef<number | null>(null)
  const pendingEntities = useRef(new Set<string>())
  const tabRef = useRef<OutputTab>('logs')
  const lastEventIdRef = useRef(0)

  const refreshCritical = useCallback((): Promise<void> => {
    if (!id) return Promise.resolve()
    if (criticalInFlight.current) {
      criticalDirty.current = true
      return criticalInFlight.current
    }
    const generation = generationRef.current
    const signal = abortRef.current?.signal
    const request = api.workflowView(id, signal).then((view) => {
      if (generation !== generationRef.current || signal?.aborted) return
      setWorkflow(view.workflow)
      setCheckpoint(view.checkpoint)
      setSummaryCounts(view.counts)
      setExecutionConfig(view.execution_config ?? null)
      setError(null)
    }).catch((cause) => {
      if (generation === generationRef.current && !signal?.aborted) {
        setError(cause instanceof Error ? cause.message : '加载工作流失败')
      }
    }).finally(() => {
      criticalInFlight.current = null
      if (criticalDirty.current && generation === generationRef.current && !signal?.aborted) {
        criticalDirty.current = false
        void refreshCritical()
      }
    })
    criticalInFlight.current = request
    return request
  }, [id])

  const loadLatestLogs = useCallback(async (initial = false) => {
    if (!id) return
    const generation = generationRef.current
    const previousLogs = logsRef.current
    const previousNewestId = previousLogs[0]?.id
    try {
      const nextLogs = await api.logs(id, {
        limit: LOG_PAGE_SIZE,
        order: 'desc',
        afterId: initial ? undefined : previousNewestId,
        signal: abortRef.current?.signal,
      })
      if (generation !== generationRef.current) return
      const addedAtTop = previousNewestId === undefined ? 0 : nextLogs.filter((item) => item.id > previousNewestId).length
      if (addedAtTop > 0 && !isAtLogTop.current) {
        const panel = logPanel.current
        if (panel && !pendingLogAdjustment.current) pendingLogAdjustment.current = { scrollHeight: panel.scrollHeight, scrollTop: panel.scrollTop }
        setNewLogCount((count) => count + addedAtTop)
      } else if (isAtLogTop.current) setNewLogCount(0)
      const mergedLogs = mergeLogsDescending(previousLogs, nextLogs)
      logsRef.current = mergedLogs
      setLogs(mergedLogs)
      if (initial) setHasOlderLogs(nextLogs.length === LOG_PAGE_SIZE)
    } catch (cause) {
      if (generation === generationRef.current && !abortRef.current?.signal.aborted) setError(cause instanceof Error ? cause.message : '加载日志失败')
    }
  }, [id])

  const loadArtifacts = useCallback((): Promise<void> => {
    if (!id) return Promise.resolve()
    // Coalesce overlapping calls (WS bursts fire this repeatedly). Without a
    // last-write-wins guard, an out-of-order resolve of a stale/empty snapshot
    // could clobber populated draft candidates and blank the 文件候选区 until the
    // next event. Mirror refreshCritical: one in-flight request, re-run if dirty,
    // and honor the abort signal so a superseded call cannot commit its result.
    if (artifactsInFlight.current) {
      artifactsDirty.current = true
      return artifactsInFlight.current
    }
    const generation = generationRef.current
    const signal = abortRef.current?.signal
    const request = Promise.all([api.artifacts(id, signal), api.draftArtifacts(id, signal)])
      .then(([formal, drafts]) => {
        if (generation !== generationRef.current || signal?.aborted) return
        setArtifacts(formal); setDraftArtifacts(drafts)
      })
      .catch((cause) => {
        if (generation === generationRef.current && !signal?.aborted) {
          setError(cause instanceof Error ? cause.message : '加载产物失败')
        }
      })
      .finally(() => {
        artifactsInFlight.current = null
        if (artifactsDirty.current && generation === generationRef.current && !signal?.aborted) {
          artifactsDirty.current = false
          void loadArtifacts()
        }
      })
    artifactsInFlight.current = request
    return request
  }, [id])

  const loadAgents = useCallback(async () => {
    if (!id) return
    const generation = generationRef.current
    try {
      const state = await api.agents(id, 100)
      if (generation === generationRef.current) {
        setMessages(state.messages)
        setRuntimeSessions(state.runtime_sessions ?? []); setSubagentRuns(state.subagent_runs ?? [])
      }
    } catch (cause) {
      if (generation === generationRef.current) setError(cause instanceof Error ? cause.message : '加载 Agent 失败')
    }
  }, [id])

  const loadQuality = useCallback(async () => {
    if (!id) return
    const generation = generationRef.current
    try {
      const [nextIssues, nextCitations] = await Promise.all([api.quality(id), api.citations(id)])
      if (generation === generationRef.current) { setIssues(nextIssues); setCitations(nextCitations) }
    } catch (cause) {
      if (generation === generationRef.current) setError(cause instanceof Error ? cause.message : '加载质量与引用失败')
    }
  }, [id])

  useEffect(() => {
    generationRef.current += 1
    abortRef.current?.abort()
    abortRef.current = new AbortController()
    logsRef.current = []
    isAtLogTop.current = true
    pendingLogAdjustment.current = null
    setLogs([])
    setNewLogCount(0)
    setHasOlderLogs(true)
    setWorkflow(null)
    void refreshCritical()
    void loadLatestLogs(true)
    void loadArtifacts()
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    let socket: WebSocket | null = null
    let reconnectTimer: number | null = null
    let reconnectAttempt = 0
    let disposed = false
    let fallbackTimer: number | null = null
    const flushEvents = () => {
      eventTimer.current = null
      const entities = new Set(pendingEntities.current)
      pendingEntities.current.clear()
      void refreshCritical()
      void loadLatestLogs(false)
      if ([...entities].some((item) => /artifact|draft|step|workflow/.test(item))) void loadArtifacts()
      if (tabRef.current === 'agents' && [...entities].some((item) => /agent|tool|step/.test(item))) void loadAgents()
      if (tabRef.current === 'quality' && [...entities].some((item) => /quality|citation|step/.test(item))) void loadQuality()
    }
    const connectSocket = () => {
      if (disposed) return
      socket?.close()
      socket = new WebSocket(`${protocol}//${window.location.host}/ws/${id}?cursor=${lastEventIdRef.current}`)
      socket.onmessage = (event?: MessageEvent) => {
        let entity = 'workflow'
        try {
          const payload = JSON.parse(String(event?.data ?? '{}')) as { entity?: string; type?: string; event_id?: number }
          if (typeof payload.event_id === 'number') {
            if (payload.type !== 'connected' && payload.event_id <= lastEventIdRef.current) return
            lastEventIdRef.current = Math.max(lastEventIdRef.current, payload.event_id)
          }
          entity = payload.entity ?? payload.type ?? entity
        } catch { /* reconcile lightweight state */ }
        if (entity === 'connected' || entity === 'connection') return
        pendingEntities.current.add(String(entity))
        if (eventTimer.current === null) eventTimer.current = window.setTimeout(flushEvents, 200)
      }
      socket.onopen = () => {
        reconnectAttempt = 0
        if (fallbackTimer !== null) { window.clearInterval(fallbackTimer); fallbackTimer = null }
      }
      socket.onclose = () => {
        if (disposed) return
        if (fallbackTimer === null) fallbackTimer = window.setInterval(() => { void refreshCritical(); void loadLatestLogs(false); void loadArtifacts() }, 20_000)
        const delay = Math.min(30_000, 500 * (2 ** reconnectAttempt))
        reconnectAttempt += 1
        reconnectTimer = window.setTimeout(connectSocket, delay)
      }
    }
    lastEventIdRef.current = 0
    connectSocket()
    return () => {
      disposed = true
      abortRef.current?.abort()
      if (eventTimer.current !== null) window.clearTimeout(eventTimer.current)
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer)
      if (fallbackTimer !== null) window.clearInterval(fallbackTimer)
      pendingEntities.current.clear()
      socket?.close()
    }
  }, [id, loadAgents, loadArtifacts, loadLatestLogs, loadQuality, refreshCritical])

  useEffect(() => {
    tabRef.current = tab
    if (tab === 'agents') void loadAgents()
    if (tab === 'quality') void loadQuality()
  }, [tab, loadAgents, loadQuality])
  useEffect(() => {
    // Citation checkpoints are actionable state, not merely a counter in a
    // deferred tab.  Fetch their ledger immediately so the banner itself can
    // offer retry/confirm/delete actions.
    if (checkpoint?.checkpoint_type === 'citation_verification') void loadQuality()
  }, [checkpoint?.checkpoint_type, loadQuality])
  useLayoutEffect(() => {
    const panel = logPanel.current
    const adjustment = pendingLogAdjustment.current
    if (tab === 'logs' && panel && adjustment) {
      panel.scrollTop = adjustment.scrollTop + (panel.scrollHeight - adjustment.scrollHeight)
      pendingLogAdjustment.current = null
    }
  }, [logs, tab])

  async function loadOlderLogs() {
    const oldestId = logsRef.current.at(-1)?.id
    if (!id || oldestId === undefined || !hasOlderLogs || loadingOlderLogsRef.current) return
    loadingOlderLogsRef.current = true
    setLoadingOlderLogs(true)
    try {
      const older = await api.logs(id, { limit: LOG_PAGE_SIZE, order: 'desc', beforeId: oldestId })
      const mergedLogs = mergeLogsDescending(logsRef.current, older)
      logsRef.current = mergedLogs
      setLogs(mergedLogs)
      setHasOlderLogs(older.length === LOG_PAGE_SIZE)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '加载历史日志失败')
    } finally {
      loadingOlderLogsRef.current = false
      setLoadingOlderLogs(false)
    }
  }

  function jumpToLatestLog() {
    if (logPanel.current) logPanel.current.scrollTop = 0
    isAtLogTop.current = true
    setNewLogCount(0)
  }

  const progress = useMemo(() => {
    if (!workflow?.steps.length) return 0
    return Math.round(workflow.steps.filter((step) => step.status === 'completed' || step.status === 'skipped').length / workflow.steps.length * 100)
  }, [workflow])
  const unresolvedCitations = citations.filter((item) => !['verified', 'deleted'].includes(item.status))
  const openIssues = issues.filter((item) => item.status === 'open')
  const unresolvedCitationCount = Math.max(unresolvedCitations.length, summaryCounts.unresolved_citations)
  const openIssueCount = Math.max(openIssues.length, summaryCounts.open_quality)

  async function action(name: string) {
    setBusy(true); setError(null)
    try { await api.action(id, name); await refreshCritical(); await loadLatestLogs(false) } catch (cause) { setError(cause instanceof Error ? cause.message : '操作失败') } finally { setBusy(false) }
  }
  async function resolveCheckpoint(actionName: string, data: object = {}) {
    setBusy(true); setError(null)
    try { await api.resolveCheckpoint(id, actionName, data); setFeedback(''); await refreshCritical(); await loadLatestLogs(false) } catch (cause) { setError(cause instanceof Error ? cause.message : '检查点处理失败') } finally { setBusy(false) }
  }
  async function resolveCitation(citationKey: string, resolution: 'confirm' | 'delete' | 'retry') {
    setBusy(true); setError(null)
    try { await api.resolveCitation(id, citationKey, resolution); await loadQuality(); await refreshCritical() } catch (cause) { setError(cause instanceof Error ? cause.message : '引用处理失败') } finally { setBusy(false) }
  }
  async function rerunStep(skillName: string) {
    setBusy(true); setError(null)
    try { await api.rerun(id, skillName); await refreshCritical(); await loadLatestLogs(false) } catch (cause) { setError(cause instanceof Error ? cause.message : '单步重跑失败') } finally { setBusy(false) }
  }
  async function openProjectFolder() {
    setError(null)
    try {
      const result = await window.amodeling?.workflow.openProjectFolder(id || '')
      if (!result?.opened) throw new Error('系统未能打开项目文件夹。')
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '打开项目文件夹失败。')
    }
  }

  if (!workflow) return <div className="loading-panel">{error ?? '正在加载工作流…'}</div>
  const citationCheckpoint = checkpoint?.checkpoint_type === 'citation_verification'
  const feedbackText = feedback.trim()
  const hasFeedback = feedbackText.length > 0
  return (
    <div className="workflow-page">
      <div className="workflow-header">
        <div><div className="title-line"><h1>{workflow.title}</h1><StatusBadge status={workflow.status} /></div><p className="mono muted">{workflow.id} · {workflow.template}</p><p className="mono muted">Provider：{workflow.provider_group ?? 'openai'} · 配置 revision：{executionConfig?.revision ?? '-'}</p></div>
        <div className="header-actions">
          {workflow.status === 'running' ? <button className="button" disabled={busy} onClick={() => void action('pause')}><Pause size={16} />暂停</button> : workflow.status !== 'completed' && <button className="button" disabled={busy} onClick={() => void action(['paused', 'stalled'].includes(workflow.status) ? 'resume' : 'start')}><Play size={16} />{['paused', 'stalled'].includes(workflow.status) ? '继续' : '启动'}</button>}
          <button className="button" disabled={busy} onClick={() => { if (confirm('重新开始会重置所有步骤状态，工作区文件仍然保留。确定吗？')) void action('restart') }}><RotateCcw size={16} />重启</button>
          <a className="button" href={`/api/workflows/${id}/export`}><Download size={16} />导出</a>
          {window.amodeling && <button className="button" onClick={() => void openProjectFolder()}><FolderOpen size={16} />打开项目文件夹</button>}
          <Link className="button" to={`/editor/${id}`}><Edit3 size={16} />编辑器</Link>
        </div>
      </div>
      <div className="global-progress"><div><span>{workflow.steps.filter((step) => step.status === 'completed').length} / {workflow.steps.length} 步骤</span><span>{progress}%</span></div><div className="progress"><span style={{ width: `${progress}%` }} /></div></div>
      {error && <div className="alert alert-error">{error}</div>}
      {checkpoint && <div className={`checkpoint-banner card ${citationCheckpoint ? 'citation-checkpoint' : ''}`}>
        <div><strong>{citationCheckpoint ? '引用真实性检查' : `等待确认：${workflow.steps.find((step) => step.skill_name === checkpoint.step_name)?.display_name}`}</strong><p>{citationCheckpoint ? `仍有 ${unresolvedCitationCount} 条引用未验证。逐条处理后重新运行编译。` : '检查当前产物后批准或提交反馈重做；未操作将在 600 秒后自动批准。'}</p>{citationCheckpoint && <div className="citation-checkpoint-records">{unresolvedCitations.length > 0 ? unresolvedCitations.map((citation) => <article className="citation-record" key={citation.id}><div><strong>[{citation.citation_key}] {citation.title || '缺少元数据'}</strong><small>{citation.year || '年份未知'} · {citation.doi || '无 DOI'} · {citation.sources.join(', ') || '无验证来源'}</small></div><CitationActionButtons citation={citation} busy={busy} resolveCitation={resolveCitation} /></article>) : unresolvedCitationCount > 0 ? <p className="muted">正在读取待处理引用…</p> : <p className="muted">全部引用已处理，可继续编译。</p>}</div>}{!citationCheckpoint && <textarea value={feedback} onChange={(event) => setFeedback(event.target.value)} placeholder="输入反馈后，主按钮会提交反馈并重做当前步骤" />}</div>
        <div className="checkpoint-actions">{citationCheckpoint ? <><button className="button" disabled={busy} onClick={() => { setTab('quality'); void loadQuality() }}><ShieldCheck size={16} />查看完整引用账本</button><button className="button button-primary" disabled={busy || unresolvedCitationCount > 0} onClick={() => void resolveCheckpoint('approve')}><RefreshCw size={16} />继续编译</button></> : <><button className="button button-primary" disabled={busy} onClick={() => void resolveCheckpoint(hasFeedback ? 'revise' : 'approve', hasFeedback ? { feedback: feedbackText } : {})}>{hasFeedback ? <RefreshCw size={16} /> : <Check size={16} />}{hasFeedback ? '提交反馈并重做' : '批准继续'}</button>{hasFeedback && <button className="button" disabled={busy} onClick={() => { if (confirm('忽略已输入的反馈并直接批准当前产物？')) void resolveCheckpoint('approve', { comment: feedbackText, ignored_feedback: true }) }}><Check size={16} />忽略反馈并批准</button>}<button className="button button-ghost" disabled={busy} onClick={() => { if (!hasFeedback || confirm('跳过当前步骤将不会应用已输入的反馈，确定继续吗？')) void resolveCheckpoint('skip') }}>跳过</button></>}<button className="button button-danger" disabled={busy} onClick={() => { if (confirm('停止后不会继续派发后续步骤，确定停止当前工作流吗？')) void resolveCheckpoint('stop') }}><Square size={14} />停止</button></div>
      </div>}

      <div className="workflow-columns">
        <section className="steps-column"><h2>流水线步骤</h2><div className="step-list">{workflow.steps.map((step, index) => <article className={`step-card card step-${step.status}`} key={step.skill_name}><div className="step-number">{step.status === 'completed' ? <Check size={15} /> : index + 1}</div><div className="step-body"><div><h3>{step.display_name}</h3><span className="mono muted">{step.skill_name}</span></div><StatusBadge status={step.status ?? 'pending'} /></div>{step.error_message && <p className="step-error">{step.error_message}</p>}{['failed', 'stalled', 'completed', 'skipped'].includes(step.status ?? '') && <button className="small-action" disabled={busy} onClick={() => void rerunStep(step.skill_name)}><RefreshCw size={13} />重跑此步</button>}{step.has_checkpoint && <span className="checkpoint-label">检查点</span>}</article>)}</div></section>
        <section className="main-output-column">
          <div className="output-tabs" role="tablist"><button className={tab === 'logs' ? 'active' : ''} onClick={() => setTab('logs')}><Activity size={14} />实时日志</button><button className={tab === 'agents' ? 'active' : ''} onClick={() => setTab('agents')}><Bot size={14} />Agents <span>{summaryCounts.running_agents}</span></button><button className={tab === 'quality' ? 'active' : ''} onClick={() => setTab('quality')}><ShieldCheck size={14} />质量与引用 <span>{openIssueCount + unresolvedCitationCount}</span></button></div>
          {tab === 'logs' && <LogPanel logs={logs} panelRef={logPanel} newLogCount={newLogCount} hasOlderLogs={hasOlderLogs} loadingOlderLogs={loadingOlderLogs} isAtTopRef={isAtLogTop} onJumpToLatest={jumpToLatestLog} onLoadOlder={() => void loadOlderLogs()} />}
          {tab === 'agents' && <AgentPanel messages={messages} runtimeSessions={runtimeSessions} subagentRuns={subagentRuns} />}
          {tab === 'quality' && <QualityPanel issues={issues} citations={citations} busy={busy} resolveCitation={resolveCitation} />}
          {draftArtifacts.artifacts.length > 0 && <div className={`draft-artifacts draft-${draftArtifacts.status ?? 'interrupted'}`}>
            <div className="draft-artifacts-title"><div><strong>{draftArtifacts.status === 'running' ? '运行中草稿（未提交）' : '暂停草稿（未提交）'}</strong><span className="mono">{draftArtifacts.step_name}</span></div><small>通过确定性质量门禁并原子提交后才会进入正式产物</small></div>
            <div className="artifact-groups card">{Object.entries(groupArtifacts(draftArtifacts.artifacts)).map(([dir, files]) => <details key={dir} open><summary><ChevronDown size={15} />{dir}<span>{files.length} 个文件</span></summary>{files.map((artifact) => <Link key={artifact.path} to={`/editor/${id}?file=${encodeURIComponent(artifact.path)}&draft=${encodeURIComponent(draftArtifacts.step_run_id ?? '')}`} className="artifact-row artifact-draft"><File size={15} /><span>{artifact.name}</span><small>未提交 · {formatBytes(artifact.size)}</small></Link>)}</details>)}</div>
          </div>}
          <div className="artifacts-heading"><h2>正式产物文件 <span>{Math.max(artifacts.length, summaryCounts.artifacts)}</span></h2><input ref={fileRef} type="file" multiple hidden onChange={async (event) => { const selected = Array.from(event.target.files ?? []); if (selected.length) { await api.upload(id, selected); await loadArtifacts(); await refreshCritical() } }} /><button className="button button-small" onClick={() => fileRef.current?.click()}><Upload size={15} />上传文件</button></div>
          <div className="artifact-groups card">{Object.entries(groupArtifacts(artifacts)).map(([dir, files]) => <details key={dir} open><summary><ChevronDown size={15} />{dir}<span>{files.length} 个文件</span></summary>{files.map((artifact) => <Link key={artifact.path} to={`/editor/${id}?file=${encodeURIComponent(artifact.path)}`} className="artifact-row"><File size={15} /><span>{artifact.name}</span><small>{formatBytes(artifact.size)}</small></Link>)}</details>)}</div>
        </section>
      </div>
    </div>
  )
}

function LogPanel({ logs, panelRef, newLogCount, hasOlderLogs, loadingOlderLogs, isAtTopRef, onJumpToLatest, onLoadOlder }: { logs: WorkflowLog[]; panelRef: { current: HTMLDivElement | null }; newLogCount: number; hasOlderLogs: boolean; loadingOlderLogs: boolean; isAtTopRef: { current: boolean }; onJumpToLatest: () => void; onLoadOlder: () => void }) {
  return <div className="log-panel card" ref={panelRef} onScroll={(event) => { const panel = event.currentTarget; const atTop = panel.scrollTop < 32; isAtTopRef.current = atTop; if (atTop && newLogCount > 0) onJumpToLatest(); if (panel.scrollHeight - panel.scrollTop - panel.clientHeight < 80) onLoadOlder() }}>{newLogCount > 0 && <button className="log-new-button" onClick={onJumpToLatest}>{newLogCount} 条新日志，返回顶部</button>}{logs.length === 0 ? <p className="muted">工作流日志将在这里实时显示。</p> : logs.map((log) => <div className={`log-line log-${log.level}`} data-log-id={log.id} key={log.id}><span>{new Date(log.created_at).toLocaleTimeString()}</span><strong>{log.step_name ? `[${log.step_name}]` : '[system]'}</strong><pre>{log.message}</pre></div>)}{logs.length > 0 && <div className="log-history-status">{loadingOlderLogs ? '正在加载更早日志…' : hasOlderLogs ? '向下滚动加载更早日志' : '已显示全部日志'}</div>}</div>
}

function AgentPanel({ messages, runtimeSessions, subagentRuns }: { messages: AgentMessage[]; runtimeSessions: RuntimeAgentSession[]; subagentRuns: SubagentRun[] }) {
  // Newest-first; all fetched messages are shown (caller requests up to 100)
  const latest = [...messages].reverse()
  // Dedup root sessions by role — keep only the latest per role so stale
  // interrupted sessions from previous runs don't accumulate in the list.
  const sdkAgents = useMemo(() => {
    const byRole = new Map<string, RuntimeAgentSession>()
    for (const s of runtimeSessions.filter((s) => s.is_root)) {
      const cur = byRole.get(s.role)
      if (!cur || s.created_at > cur.created_at) byRole.set(s.role, s)
    }
    return Array.from(byRole.values())
  }, [runtimeSessions])
  // Dedup reviewer subagent runs by role — same logic: latest per role wins.
  const dedupedRuns = useMemo(() => {
    const byRole = new Map<string, SubagentRun>()
    for (const r of subagentRuns) {
      const cur = byRole.get(r.role)
      if (!cur || r.created_at > cur.created_at) byRole.set(r.role, r)
    }
    return Array.from(byRole.values())
  }, [subagentRuns])
  return <div className="operations-panel card agent-panel-split">
    <div className="agent-left-pane">
      <h3 className="agent-pane-title">子智能体</h3>
      <div className="agent-task-grid">{sdkAgents.length === 0 && dedupedRuns.length === 0 ? <p className="muted">SDK Agent 会话将在工作流启动后显示。</p> : <>{sdkAgents.map((session) => <article className="agent-task" key={session.id}><span className={`task-state task-${session.state}`} /><div><strong>{session.role}（根 Agent）</strong><small>{session.provider_group === 'claude' ? 'Claude Agent SDK' : 'Codex SDK'} · {session.model_id} · {session.skill_name}</small><p>最后活动：{new Date(session.updated_at).toLocaleString()}</p></div><b>{session.state}</b></article>)}{dedupedRuns.map((run) => <article className="agent-task" key={run.id}><span className={`task-state task-${run.status}`} /><div><strong>{run.role}</strong><small>{run.runtime_kind === 'codex_declared_thread' ? 'Codex / MAS 声明式子智能体' : 'Claude SDK 原生 AgentDefinition'} · {run.phase}</small><p>{run.cache_reused ? '已复用缓存' : `审查问题 ${run.issue_count} 条`}</p></div><b>{run.status}</b></article>)}</>}</div>
    </div>
    <div className="agent-right-pane">
      <h3 className="agent-pane-title">实时 Agent 动态</h3>
      <div className="agent-live-events">{latest.length === 0 ? <p className="muted">等待 Agent 产生模型或工具事件…</p> : latest.map((message) => { const event = formatAgentEvent(message); return <div key={message.id} className={`agent-event agent-event-${message.message_type}`}><time>{new Date(message.created_at).toLocaleTimeString()}</time><strong>{message.role}</strong><span>{event}</span></div> })}</div>
    </div>
  </div>
}

function formatAgentEvent(message: AgentMessage): string {
  try {
    const payload = JSON.parse(message.content) as Record<string, unknown>
    const item = payload.item as Record<string, unknown> | undefined
    if (message.message_type === 'assistant_delta') return String(item?.text ?? payload.text ?? 'Agent 已输出新内容')
    if (message.message_type === 'reasoning_summary') return `思考摘要：${String(item?.text ?? payload.text ?? '')}`
    if (message.message_type === 'tool_started' || message.message_type === 'tool_completed') {
      const state = message.message_type === 'tool_started' ? '调用' : '完成'
      return `工具${state}：${String(item?.tool ?? item?.name ?? 'unknown')}`
    }
    if (message.message_type === 'turn_started') return '开始新的 Agent 回合'
    if (message.message_type === 'turn_completed') return 'Agent 回合完成'
    if (message.message_type === 'turn_failed') return `Agent 回合失败：${String(payload.message ?? item?.message ?? '')}`
    if (message.message_type === 'session_started') return 'SDK 会话已启动'
    if (message.message_type === 'api_retry') {
      const status = payload.error_status ?? payload.error ?? ''
      const attempt = payload.attempt ?? '?'
      const max = payload.max_retries ?? '?'
      const delay = typeof payload.retry_delay_ms === 'number' ? `，${Math.round(payload.retry_delay_ms / 1000)}s 后重试` : ''
      return `⚠ 上游 API 返回 ${status}，SDK 正在重试（第 ${attempt}/${max} 次${delay}）——请检查中转站/模型是否可用`
    }
    if (message.message_type === 'session_interrupted') return 'SDK 会话已中断，等待恢复'
    return String(payload.message ?? item?.text ?? message.content)
  } catch {
    return message.content
  }
}

function CitationActionButtons({ citation, busy, resolveCitation }: { citation: CitationRecord; busy: boolean; resolveCitation: (key: string, action: 'confirm' | 'delete' | 'retry') => Promise<void> }) {
  return <div className="citation-actions"><button disabled={busy} title="重新在线验证" onClick={() => void resolveCitation(citation.citation_key, 'retry')}><RefreshCw size={13} /></button><button disabled={busy} onClick={() => void resolveCitation(citation.citation_key, 'confirm')}>人工确认</button><button disabled={busy} title="删除引用" onClick={() => { if (confirm(`从论文中删除引用 ${citation.citation_key}？`)) void resolveCitation(citation.citation_key, 'delete') }}><Trash2 size={13} /></button></div>
}

function QualityPanel({ issues, citations, busy, resolveCitation }: { issues: QualityIssue[]; citations: CitationRecord[]; busy: boolean; resolveCitation: (key: string, action: 'confirm' | 'delete' | 'retry') => Promise<void> }) {
  return <div className="operations-panel card"><div className="quality-section"><h3>质量问题 <span>{issues.filter((item) => item.status === 'open').length}</span></h3>{issues.length === 0 ? <p className="muted">尚未产生质量审查记录。</p> : issues.map((issue) => <article className="quality-issue" key={issue.id}><b className={`severity severity-${issue.severity.toLowerCase()}`}>{issue.severity}</b><div><strong>{issue.category} · {issue.status}</strong><p>{issue.evidence}</p>{issue.file_path && <small>{issue.file_path}{issue.line_number ? `:${issue.line_number}` : ''}</small>}{issue.suggestion && <em>{issue.suggestion}</em>}</div></article>)}</div><div className="quality-section"><h3>引用账本 <span>{citations.filter((item) => !['verified', 'deleted'].includes(item.status)).length}</span></h3>{citations.length === 0 ? <p className="muted">编译或论文审查后会建立引用账本。</p> : citations.map((citation) => <article className="citation-record" key={citation.id}><div><strong>[{citation.citation_key}] {citation.title || '缺少元数据'}</strong><small>{citation.year || '年份未知'} · {citation.doi || '无 DOI'} · {citation.sources.join(', ') || '无验证来源'}</small></div><span className={`citation-status citation-${citation.status}`}>{citation.status}</span>{!['verified', 'deleted'].includes(citation.status) && <CitationActionButtons citation={citation} busy={busy} resolveCitation={resolveCitation} />}</article>)}</div></div>
}

function formatBytes(bytes: number) { return bytes < 1024 ? `${bytes} B` : bytes < 1024 ** 2 ? `${(bytes / 1024).toFixed(1)} KB` : `${(bytes / 1024 ** 2).toFixed(1)} MB` }
function groupArtifacts(artifacts: Artifact[]) { return artifacts.reduce<Record<string, Artifact[]>>((groups, item) => { const key = item.dir || '根目录'; (groups[key] ??= []).push(item); return groups }, {}) }
function mergeLogsDescending(current: WorkflowLog[], incoming: WorkflowLog[]) { return Array.from(new Map([...current, ...incoming].map((item) => [item.id, item])).values()).sort((left, right) => right.id - left.id) }
