import { AlertTriangle, ArrowRight, FileText, Upload, X } from 'lucide-react'
import { FormEvent, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { api } from '../api'
import { useAppStore } from '../store'

export function NewWorkflowPage() {
  const navigate = useNavigate()
  const { templates, loadTemplates } = useAppStore()
  const [templateId, setTemplateId] = useState('comp_cumcm')
  const [title, setTitle] = useState('')
  const [problemId, setProblemId] = useState('')
  const [files, setFiles] = useState<File[]>([])
  const [checkpoints, setCheckpoints] = useState(true)
  const [outputFormat, setOutputFormat] = useState('pdf')
  const [flowchartEngine, setFlowchartEngine] = useState('html')
  const [validationMode, setValidationMode] = useState('strict')
  const [minPages, setMinPages] = useState('15')
  const [maxPages, setMaxPages] = useState('20')
  const [minFigures, setMinFigures] = useState('5')
  const [minTables, setMinTables] = useState('5')
  const [minModels, setMinModels] = useState('auto')
  const [requirements, setRequirements] = useState('')
  const [improvement, setImprovement] = useState(true)
  const [providerGroup, setProviderGroup] = useState<'openai' | 'claude'>('openai')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const fileRef = useRef<HTMLInputElement>(null)

  useEffect(() => { void loadTemplates() }, [loadTemplates])
  const selected = useMemo(() => templates.find((item) => item.id === templateId), [templates, templateId])

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!selected) return
    if (validationMode === 'strict' && !confirm('严格模式会执行完整结果审查和自修复，耗时与 API 消耗明显更高。确定继续吗？')) return
    setSubmitting(true)
    setError(null)
    try {
      const params: Record<string, unknown> = {
        competition: templateId.replace('comp_', ''),
        language: selected.language,
        document_contract_version: 2,
        main_matter_min_pages: Math.max(1, Number(minPages) || 15),
        main_matter_max_pages: Math.max(Number(minPages) || 15, Number(maxPages) || 20),
        appendix_excluded_from_page_limit: true,
        max_pages: Math.max(Number(minPages) || 15, Number(maxPages) || 20),
        output_format: outputFormat,
        flowchart_engine: flowchartEngine,
        validation_mode: validationMode,
        skip_improvement_loop: !improvement,
        tools: 'python',
        min_figures: Math.max(5, Number(minFigures) || 5),
        min_tables: Math.max(5, Number(minTables) || 5),
        min_models: minModels,
      }
      if (problemId.trim()) templateId === 'comp_stats' ? params.custom_title = problemId.trim() : params.problem_id = problemId.trim()
      if (requirements.trim()) params.custom_requirements = requirements.trim()
      const baseTitle = title.trim() || `${selected.short_name}${problemId ? ` ${problemId}题` : ''}`
      const workflow = await api.createWorkflow({ template: templateId, title: baseTitle, params, enable_checkpoints: checkpoints, provider_group: providerGroup, agent_runtime: providerGroup === 'claude' ? 'claude_sdk' : 'codex_sdk' })
      if (files.length) await api.upload(workflow.id, files)
      if (requirements.trim()) {
        await api.updateArtifact(workflow.id, 'CUSTOM_REQUIREMENTS.md', requirements.trim())
      }
      await api.action(workflow.id, 'start')
      navigate(`/workflow/${workflow.id}`)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '创建失败')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="content-form">
      <div className="page-heading"><p className="eyebrow">NEW COMPETITION</p><h1>新建竞赛工作流</h1><p>选择竞赛规则，上传题面和附件，配置质量要求后启动完整主链。</p></div>
      <form onSubmit={submit} className="form-stack">
        <section className="card form-section">
          <div className="section-heading"><span>00</span><div><h2>Agent Runtime</h2><p>项目创建后固定 Provider 组和上下文基线。</p></div></div>
          <div className="segmented large">
            <button type="button" className={providerGroup === 'openai' ? 'active' : ''} onClick={() => setProviderGroup('openai')}>OpenAI / Codex SDK（270K）</button>
            <button type="button" className={providerGroup === 'claude' ? 'active' : ''} onClick={() => setProviderGroup('claude')}>Anthropic / Claude Agent SDK（1M）</button>
          </div>
        </section>
        <section className="card form-section">
          <div className="section-heading"><span>01</span><div><h2>竞赛模板</h2><p>22 个模板包含对应语言、页数和排版规则。</p></div></div>
          <div className="competition-tabs"><button type="button" className="active">中文竞赛</button><button type="button">国际竞赛</button></div>
          <div className="competition-grid">
            {templates.map((template) => (
              <button type="button" key={template.id} className={templateId === template.id ? 'competition-option active' : 'competition-option'} onClick={() => setTemplateId(template.id)}>
                <span>{template.icon}</span><strong>{template.short_name}</strong><small>{template.month} · {template.max_pages} 页</small>
              </button>
            ))}
          </div>
        </section>

        <section className="card form-section">
          <div className="section-heading"><span>02</span><div><h2>赛题与附件</h2><p>支持 PDF、Word、文本和常用数据文件。</p></div></div>
          <div className="field-row">
            <label className="field"><span>{templateId === 'comp_stats' ? '具体研究题目（可选）' : '题号（可选）'}</span><input value={problemId} onChange={(event) => setProblemId(event.target.value)} placeholder={templateId === 'comp_stats' ? '留空则推荐候选选题' : '例如 A、B、C'} /></label>
            <label className="field"><span>项目标题（可选）</span><input value={title} onChange={(event) => setTitle(event.target.value)} placeholder="自动根据文件名和题号生成" /></label>
          </div>
          <input ref={fileRef} type="file" multiple hidden onChange={(event) => setFiles((current) => [...current, ...Array.from(event.target.files ?? [])])} />
          <button type="button" className="upload-zone" onClick={() => fileRef.current?.click()}><Upload size={23} /><strong>上传赛题 PDF 与全部附件</strong><span>单文件最大 500 MB，可一次选择多个文件</span></button>
          {files.length > 0 && <div className="file-chips">{files.map((file, index) => <span key={`${file.name}-${index}`}><FileText size={14} />{file.name}<button type="button" onClick={() => setFiles((current) => current.filter((_, item) => item !== index))}><X size={13} /></button></span>)}</div>}
        </section>

        <section className="card form-section">
          <div className="section-heading"><span>03</span><div><h2>执行与质量</h2><p>1.6.2 基线支持严格/快速审查和双流程图引擎。</p></div></div>
          <div className="option-block"><label>审查模式</label><div className="segmented large"><button type="button" className={validationMode === 'strict' ? 'active' : ''} onClick={() => setValidationMode('strict')}>严格（完整审查）</button><button type="button" className={validationMode === 'fast' ? 'active' : ''} onClick={() => setValidationMode('fast')}>标准（低消耗）</button></div><small>{validationMode === 'strict' ? '能力、数据、覆盖、一致性、泄漏、主张和交付七类质量门全部启用。' : '减少增强型模型审查，但产物、数据、模板、论文结构和编译版面硬门禁不会关闭。'}</small></div>
          <div className="field-row three">
            <label className="field"><span>输出格式</span><select value={outputFormat} onChange={(event) => setOutputFormat(event.target.value)}><option value="pdf">PDF（LaTeX）</option><option value="docx">Word（DOCX）</option></select></label>
            <label className="field"><span>流程图引擎</span><select value={flowchartEngine} onChange={(event) => setFlowchartEngine(event.target.value)}><option value="html">HTML / SVG</option><option value="drawio">Draw.io</option></select></label>
            <label className="field"><span>正文页数下限</span><input type="number" min={1} max={selected?.max_pages ?? 50} value={minPages} onChange={(event) => setMinPages(event.target.value)} /></label>
            <label className="field"><span>正文页数上限（附录不计入，≤{selected?.max_pages ?? 50}）</span><input type="number" min={1} max={selected?.max_pages ?? 50} value={maxPages} onChange={(event) => setMaxPages(event.target.value)} /></label>
          </div>
          <div className="field-row three">
            <label className="field"><span>最低数据图数量</span><input type="number" min={5} max={1000} value={minFigures} onChange={(event) => setMinFigures(event.target.value)} /></label>
            <label className="field"><span>最低有效表格数量</span><input type="number" min={5} max={1000} value={minTables} onChange={(event) => setMinTables(event.target.value)} /></label>
            <label className="field"><span>最低模型数量</span><input value={minModels} onChange={(event) => setMinModels(event.target.value)} placeholder="auto" /></label>
          </div>
          <label className="toggle-row"><div><strong>人工检查点</strong><small>分析、建模、代码和论文完成后暂停，等待确认或反馈。</small></div><input type="checkbox" checked={checkpoints} onChange={(event) => setCheckpoints(event.target.checked)} /></label>
          <label className="toggle-row"><div><strong>论文改进循环</strong><small>最终编译后进行最多两轮四角色审查与单写者修复，会增加 API 消耗。</small></div><input type="checkbox" checked={improvement} onChange={(event) => setImprovement(event.target.checked)} /></label>
          <label className="field"><span>额外要求（可选）</span><textarea rows={5} value={requirements} onChange={(event) => setRequirements(event.target.value)} placeholder="例如：必须比较遗传算法与模拟退火；所有图使用中文标签；重点讨论灵敏度。" /></label>
        </section>

        {error && <div className="alert alert-error"><AlertTriangle size={17} />{error}</div>}
        <div className="submit-row"><span>启动后可在执行页实时查看工具调用、日志和产物。</span><button className="button button-primary button-large" disabled={submitting || !selected}>{submitting ? '正在创建…' : '创建并启动'}<ArrowRight size={18} /></button></div>
      </form>
    </div>
  )
}
