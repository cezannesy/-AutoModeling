import { Activity, CheckCircle2, Download, FlaskConical, Plus, Search, Trash2, Upload } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../api'
import { EmptyState } from '../components/EmptyState'
import { StatusBadge } from '../components/StatusBadge'
import { useAppStore } from '../store'

export function HomePage() {
  const { workflows, loading, error, loadWorkflows } = useAppStore()
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState('all')
  const [importError, setImportError] = useState('')
  const importRef = useRef<HTMLInputElement>(null)

  useEffect(() => { void loadWorkflows() }, [loadWorkflows])
  const shown = useMemo(() => workflows.filter((workflow) => {
    const matches = workflow.title.toLowerCase().includes(query.toLowerCase()) || workflow.template.includes(query.toLowerCase())
    return matches && (filter === 'all' || workflow.status === filter)
  }), [workflows, query, filter])
  const running = workflows.filter((item) => item.status === 'running').length
  const completedCount = workflows.filter((item) => item.status === 'completed').length

  return (
    <div className="content-wide">
      <section className="home-hero">
        <div className="hero-copy"><p className="eyebrow">MODELING OPERATIONS</p><h1>建模任务控制台</h1><p>从赛题解析到论文交付，追踪每一个可验证的研究步骤。</p><div className="hero-actions"><Link className="button button-primary" to="/new"><Plus size={17} />创建新任务</Link><input ref={importRef} type="file" accept=".zip,application/zip" hidden onChange={async (event) => { const file = event.target.files?.[0]; if (!file) return; setImportError(''); try { const imported = await api.importWorkflow(file); await loadWorkflows(); window.location.assign(`/workflow/${imported.id}`) } catch (cause) { setImportError(cause instanceof Error ? cause.message : '项目导入失败') } finally { event.target.value = '' } }} /><button className="button hero-import" onClick={() => importRef.current?.click()}><Upload size={17} />导入项目</button></div></div>
        <div className="hero-stats"><div><FlaskConical size={19} /><span><strong>{workflows.length}</strong><small>全部项目</small></span></div><div><Activity size={19} /><span><strong>{running}</strong><small>正在运行</small></span></div><div><CheckCircle2 size={19} /><span><strong>{completedCount}</strong><small>完成交付</small></span></div></div>
      </section>
      <div className="section-title"><div><p className="eyebrow">PROJECT INDEX</p><h2>研究项目</h2></div><span>{shown.length} 个结果</span></div>

      <div className="toolbar">
        <label className="search-box"><Search size={16} /><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索项目或竞赛模板" /></label>
        <div className="segmented">
          {['all', 'running', 'paused', 'stalled', 'completed', 'failed'].map((item) => <button key={item} className={filter === item ? 'active' : ''} onClick={() => setFilter(item)}>{({ all: '全部', running: '运行中', paused: '已暂停', stalled: '待处理', completed: '已完成', failed: '失败' } as Record<string, string>)[item]}</button>)}
        </div>
      </div>

      {(error || importError) && <div className="alert alert-error">{error || importError}</div>}
      {!loading && workflows.length === 0 ? <EmptyState /> : (
        <div className="workflow-grid">
          {shown.map((workflow) => {
            const completed = workflow.steps?.filter((step) => step.status === 'completed').length ?? 0
            const total = workflow.steps?.length ?? 0
            return (
              <article className="workflow-card card" key={workflow.id}>
                <Link to={`/workflow/${workflow.id}`} className="workflow-main">
                  <div className="workflow-card-top"><span className="template-icon">🏆</span><StatusBadge status={workflow.status} /></div>
                  <h3>{workflow.title}</h3>
                  <p className="muted mono">{workflow.id}</p>
                  <div className="progress-row"><span>{completed} / {total} 步骤</span><span>{total ? Math.round(completed / total * 100) : 0}%</span></div>
                  <div className="progress"><span style={{ width: `${total ? completed / total * 100 : 0}%` }} /></div>
                </Link>
                <div className="workflow-actions">
                  <a href={`/api/workflows/${workflow.id}/export`} title="导出"><Download size={16} /></a>
                  <button title="删除" onClick={async () => { if (confirm('确认删除此工作流及其项目文件？')) { await api.deleteWorkflow(workflow.id); await loadWorkflows() } }}><Trash2 size={16} /></button>
                </div>
              </article>
            )
          })}
        </div>
      )}
    </div>
  )
}
