import Editor, { type OnMount } from '@monaco-editor/react'
import { ArrowLeft, Bot, Check, Download, File, FileCode2, PackagePlus, Play, RefreshCw, Save, Send, Undo2, Upload, X } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { api } from '../api'
import type { Artifact, EditorProposal, LatexPackageRequest } from '../types'

type AIMode = 'ask' | 'explain' | 'selection' | 'rewrite' | 'compile_fix' | 'code_fix' | 'citation_fix'

export function EditorPage() {
  const { id = '' } = useParams()
  const [search, setSearch] = useSearchParams()
  const draftStepRunId = search.get('draft') ?? ''
  const draftMode = Boolean(draftStepRunId)
  const [files, setFiles] = useState<Artifact[]>([])
  const [current, setCurrent] = useState(search.get('file') ?? '')
  const [content, setContent] = useState('')
  const [original, setOriginal] = useState('')
  const [originalHash, setOriginalHash] = useState('')
  const [message, setMessage] = useState('')
  const [running, setRunning] = useState(false)
  const [runOutput, setRunOutput] = useState('')
  const [mode, setMode] = useState<AIMode>('ask')
  const [instruction, setInstruction] = useState('')
  const [thinking, setThinking] = useState(false)
  const [proposal, setProposal] = useState<EditorProposal | null>(null)
  const [latexPackages, setLatexPackages] = useState<LatexPackageRequest[]>([])
  const [packageConsent, setPackageConsent] = useState(false)
  const uploadRef = useRef<HTMLInputElement>(null)
  const editorRef = useRef<Parameters<OnMount>[0] | null>(null)

  const refresh = useCallback(async () => {
    const next = await api.artifacts(id)
    if (draftMode && current && !next.some((item) => item.path === current)) {
      const drafts = await api.draftArtifacts(id)
      const draft = drafts.step_run_id === draftStepRunId ? drafts.artifacts.find((item) => item.path === current) : undefined
      if (draft) next.unshift(draft)
    }
    setFiles(next)
    if (!current && next.length) setCurrent(next.find((item) => /paper\/main\.(tex|md)$/.test(item.path))?.path ?? next[0].path)
  }, [id, current, draftMode, draftStepRunId])

  const loadCurrent = useCallback(async () => {
    if (!current || !isText(current)) { setContent(''); setOriginal(''); setOriginalHash(''); return }
    if (draftMode) {
      const draftContent = await api.draftArtifactText(id, draftStepRunId, current)
      setContent(draftContent); setOriginal(draftContent); setOriginalHash('')
      setSearch({ file: current, draft: draftStepRunId }, { replace: true })
      return
    }
    const file = await api.editorFile(id, current)
    setContent(file.content); setOriginal(file.content); setOriginalHash(file.content_hash); setSearch({ file: current }, { replace: true })
  }, [id, current, draftMode, draftStepRunId, setSearch])

  const refreshLatexPackages = useCallback(async () => {
    const result = await api.latexPackages(id)
    setLatexPackages(result.pending)
  }, [id])

  useEffect(() => { void refresh() }, [refresh])
  useEffect(() => { void refreshLatexPackages().catch(() => undefined) }, [refreshLatexPackages])
  useEffect(() => { void loadCurrent().catch((error: Error) => setMessage(error.message)) }, [loadCurrent])
  useEffect(() => { setProposal(null) }, [current])
  const dirty = content !== original
  const language = useMemo(() => editorLanguage(current), [current])

  async function save() {
    if (draftMode) return
    const result = await api.saveEditorFile(id, current, content, originalHash)
    setOriginalHash(result.content_hash)
    setOriginal(content); setMessage('已保存'); window.setTimeout(() => setMessage(''), 1800)
  }

  async function run() {
    if (!current.endsWith('.py')) return
    if (dirty) await save()
    setRunning(true); setRunOutput('')
    try {
      const response = await fetch(`/api/editor/${id}/run-script`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path: current, args: [] }) })
      const result = await response.json(); setRunOutput(`exit ${result.exit_code}\n${result.stdout ?? ''}\n${result.stderr ?? ''}`)
    } finally { setRunning(false) }
  }

  async function compile() {
    if (dirty) await save()
    setRunning(true); setMessage('正在执行预处理、编译和 PDF 复审')
    try {
      await api.compilePaper(id)
      await refresh(); await refreshLatexPackages()
      setMessage('编译与 PDF 复审通过')
    } catch (error) {
      await refreshLatexPackages()
      setMessage(error instanceof Error ? error.message : 'LaTeX 编译失败')
    } finally { setRunning(false) }
  }

  async function installPackages() {
    const requestIds = latexPackages.filter((item) => item.installable && item.status !== 'unresolved').map((item) => item.id)
    if (!packageConsent || !requestIds.length) return
    setRunning(true); setMessage('正在安装到 AModeling 用户扩展目录，随后重新编译')
    try {
      await api.installLatexPackages(id, requestIds)
      await refresh(); await refreshLatexPackages()
      setPackageConsent(false); setMessage('依赖已安装，重新编译与 PDF 复审通过')
    } catch (error) {
      await refreshLatexPackages()
      setMessage(error instanceof Error ? error.message : '宏包安装或重新编译失败')
    } finally { setRunning(false) }
  }

  async function askAI() {
    if (!current || !instruction.trim()) return
    if (dirty) await save()
    setThinking(true); setMessage('')
    try {
      const body: Record<string, unknown> = { path: current, instruction: instruction.trim(), mode }
      if (mode === 'selection') {
        const editor = editorRef.current; const model = editor?.getModel(); const selection = editor?.getSelection()
        if (!model || !selection || selection.isEmpty()) throw new Error('请先在编辑器中选择要修改的内容')
        body.selection_start = model.getOffsetAt(selection.getStartPosition())
        body.selection_end = model.getOffsetAt(selection.getEndPosition())
      }
      setProposal(await api.editorAI(id, body)); setInstruction('')
    } catch (error) { setMessage(error instanceof Error ? error.message : 'AI 请求失败') } finally { setThinking(false) }
  }

  async function applyProposal() {
    if (!proposal) return
    const result = await api.applyEditorProposal(id, proposal.id)
    await loadCurrent(); setProposal({ ...proposal, status: 'applied' })
    setMessage(result.validation.summary)
    if (result.validation.blocking) setRunOutput(JSON.stringify(result.validation, null, 2))
  }

  async function rejectProposal() {
    if (!proposal) return
    await api.rejectEditorProposal(id, proposal.id); setProposal({ ...proposal, status: 'rejected' })
  }

  async function undo() {
    if (!current) return
    await api.undoEditor(id, current); await loadCurrent(); setProposal(null); setMessage('已撤销最近一次 AI 修改')
  }

  return (
    <div className="editor-page">
      <div className="editor-toolbar">
        <Link to={`/workflow/${id}`} className="icon-button" title="返回工作流"><ArrowLeft size={18} /></Link>
        <div><strong>{current || '项目编辑器'}</strong><span>{dirty ? '未保存' : message || '已同步'}</span></div>
        <div className="editor-actions">
          {!draftMode && <><input ref={uploadRef} type="file" hidden onChange={async (event) => { const selected = Array.from(event.target.files ?? []); if (selected.length) { await api.upload(id, selected, ''); await refresh() } }} />
          <button onClick={() => uploadRef.current?.click()}><Upload size={15} />上传</button>
          <button onClick={() => void undo()} disabled={!current} title="撤销最近一次 AI 修改"><Undo2 size={15} /></button>
          {current.endsWith('.py') && <button onClick={() => void run()} disabled={running}><Play size={15} />运行</button>}
          {current.endsWith('.tex') && <button onClick={() => void compile()} disabled={running}><Play size={15} />编译</button>}
          <button onClick={() => void save()} disabled={!dirty}><Save size={15} />保存</button></>}
        </div>
      </div>
      <div className="editor-body">
        <aside className="file-tree">
          <div className="file-tree-heading"><span>文件</span><button onClick={() => void refresh()} title="刷新"><RefreshCw size={13} /></button></div>
          {files.map((file) => <button key={file.path} className={file.path === current ? 'active' : ''} onClick={() => setCurrent(file.path)}>{file.path.endsWith('.py') || file.path.endsWith('.tex') ? <FileCode2 size={14} /> : <File size={14} />}<span>{file.path}</span></button>)}
        </aside>
        <main className="code-area">{!current ? <div className="editor-empty">选择一个文件开始编辑</div> : !isText(current) ? <BinaryPreview id={id} path={current} /> : <Editor height="100%" language={language} value={content} onChange={(value) => { if (!draftMode) setContent(value ?? '') }} onMount={(editor) => { editorRef.current = editor }} theme="vs" options={{ readOnly: draftMode, minimap: { enabled: false }, fontSize: 14, wordWrap: current.endsWith('.md') ? 'on' : 'off', padding: { top: 18 }, smoothScrolling: true, automaticLayout: true }} />}</main>
        {!draftMode && <aside className="editor-assistant">
          <div className="assistant-title"><Bot size={18} /><div><h3>AI 编辑助手</h3><p>{current || '未选择文件'}</p></div></div>
          <label className="assistant-mode"><span>操作</span><select value={mode} onChange={(event) => setMode(event.target.value as AIMode)}><option value="ask">问答</option><option value="explain">解释文件</option><option value="selection">修改选区</option><option value="rewrite">修改全文</option><option value="compile_fix">修复编译</option><option value="code_fix">修复代码</option><option value="citation_fix">修复引用</option></select></label>
          <textarea rows={5} value={instruction} onChange={(event) => setInstruction(event.target.value)} placeholder="描述需要检查或修改的内容" />
          <button className="button button-primary assistant-send" disabled={thinking || !current || !instruction.trim()} onClick={() => void askAI()}>{thinking ? <RefreshCw className="spin" size={15} /> : <Send size={15} />}{thinking ? '正在分析' : '提交'}</button>
          {message && <div className="assistant-message">{message}</div>}
          {latexPackages.length > 0 && <section className="latex-package-review" aria-label="LaTeX 缺失宏包确认">
            <div className="latex-package-heading"><PackagePlus size={17} /><div><strong>缺失 LaTeX 依赖</strong><small>默认不联网，也不会打开系统 MiKTeX 安装器</small></div></div>
            <ul>{latexPackages.map((item) => <li key={item.id}><code>{item.missing_file}</code><span>{item.package_id ? `候选：${item.package_id}${item.package_version ? ` ${item.package_version}` : ''}` : '没有可验证的精确候选'}</span>{item.error_message && <em>{item.error_message}</em>}</li>)}</ul>
            {latexPackages.some((item) => item.installable) && <>
              <label className="latex-package-consent"><input type="checkbox" checked={packageConsent} onChange={(event) => setPackageConsent(event.target.checked)} /><span>我确认联网下载以上候选。LaTeX 宏包属于可执行排版代码；文件仅安装到应用管理的用户扩展目录，并在安装后重新编译和复审。</span></label>
              <button className="button assistant-send" disabled={!packageConsent || running} onClick={() => void installPackages()}><PackagePlus size={14} />确认安装并重新编译</button>
            </>}
          </section>}
          {runOutput && <section className="assistant-result"><strong>运行结果</strong><pre>{runOutput}</pre></section>}
          {proposal && <section className="assistant-result proposal-result"><div className="proposal-heading"><strong>AI 结果</strong><span>{proposal.status}</span></div><p>{proposal.explanation}</p>{proposal.diff && <pre className="proposal-diff">{proposal.diff}</pre>}{proposal.status === 'pending' && <div className="proposal-actions"><button className="button button-primary" onClick={() => void applyProposal()}><Check size={14} />应用</button><button className="button" onClick={() => void rejectProposal()}><X size={14} />拒绝</button></div>}</section>}
        </aside>}
      </div>
    </div>
  )
}

function isText(path: string) { return /\.(md|txt|tex|bib|py|json|csv|html|svg|css|js|ts|tsx|log)$/i.test(path) }
function editorLanguage(path: string) { const ext = path.split('.').pop()?.toLowerCase(); return ({ py: 'python', tex: 'latex', md: 'markdown', json: 'json', html: 'html', svg: 'xml', css: 'css', js: 'javascript', ts: 'typescript', tsx: 'typescript', csv: 'plaintext' } as Record<string, string>)[ext ?? ''] ?? 'plaintext' }
function BinaryPreview({ id, path }: { id: string; path: string }) {
  const artifactUrl = `/api/workflows/${id}/artifacts/${path.split('/').map(encodeURIComponent).join('/')}`
  const downloadUrl = `/api/editor/${id}/download?path=${encodeURIComponent(path)}`
  if (path.toLowerCase().endsWith('.pdf')) return <div className="binary-preview"><div className="binary-preview-bar"><span>{path}</span><a className="button button-small" href={downloadUrl}><Download size={14} />下载</a></div><iframe title={`PDF preview: ${path}`} src={artifactUrl} /></div>
  if (/\.(png|jpe?g|gif|webp)$/i.test(path)) return <div className="binary-preview"><div className="binary-preview-bar"><span>{path}</span><a className="button button-small" href={downloadUrl}><Download size={14} />下载</a></div><div className="image-preview"><img src={artifactUrl} alt={path} /></div></div>
  return <div className="editor-empty binary-download"><File size={28} /><span>{path}</span><a className="button" href={downloadUrl}><Download size={15} />下载文件</a></div>
}
