import { Check, Cpu, Eye, EyeOff, Link2, Plus, RefreshCw, Save, Server, TestTube2, Trash2 } from 'lucide-react'
import { FormEvent, ReactNode, useEffect, useState } from 'react'
import { api } from '../api'
import type { ConnectionProfile, DependencyReport, ResourceProfile } from '../types'

type ConnectionForm = {
  provider_group: 'openai' | 'claude'
  name: string
  base_url: string
  api_key: string
  default_model: string
  custom_headers_text: string
  timeout: number
  context_window: number
  context_window_source: ConnectionProfile['context_window_source']
  tool_reserve_tokens: number
  max_concurrency: number
  requests_per_minute: number
  tokens_per_minute: number
  protocol_mode: ConnectionProfile['protocol_mode']
}

const emptyForm = (): ConnectionForm => ({
  provider_group: 'openai', name: '', base_url: '', api_key: '', default_model: 'gpt-5.6-sol', custom_headers_text: '{}',
  timeout: 300, context_window: 270_000, context_window_source: 'group_default', tool_reserve_tokens: 16_384,
  max_concurrency: 4, requests_per_minute: 0, tokens_per_minute: 0, protocol_mode: 'auto',
})

function formFrom(profile: ConnectionProfile): ConnectionForm {
  return {
    provider_group: profile.provider_group, name: profile.name, base_url: profile.base_url, api_key: '', default_model: profile.default_model,
    custom_headers_text: JSON.stringify(profile.custom_headers, null, 2), timeout: profile.timeout, context_window: profile.context_window,
    context_window_source: profile.context_window_source, tool_reserve_tokens: profile.tool_reserve_tokens,
    max_concurrency: profile.max_concurrency, requests_per_minute: profile.requests_per_minute, tokens_per_minute: profile.tokens_per_minute,
    protocol_mode: profile.protocol_mode,
  }
}

export function SettingsPage() {
  const [connections, setConnections] = useState<ConnectionProfile[]>([])
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [form, setForm] = useState<ConnectionForm>(emptyForm)
  const [resource, setResource] = useState<ResourceProfile | null>(null)
  const [dependencies, setDependencies] = useState<DependencyReport | null>(null)
  const [showKey, setShowKey] = useState(false)
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null)
  const [probeResult, setProbeResult] = useState<Record<string, unknown> | null>(null)
  const selected = connections.find((item) => item.id === selectedId) ?? null

  const refresh = async () => {
    const [nextConnections, nextResource, nextDependencies] = await Promise.all([api.connections(), api.resourceProfile(), api.dependencies()])
    setConnections(nextConnections)
    setResource(nextResource)
    setDependencies(nextDependencies)
  }
  useEffect(() => { void refresh().catch((error) => setMessage({ ok: false, text: String(error) })) }, [])
  useEffect(() => { setForm(selected ? formFrom(selected) : emptyForm()); setShowKey(false); setProbeResult(null) }, [selectedId])

  async function save(event: FormEvent) {
    event.preventDefault()
    setSaving(true); setMessage(null)
    try {
      const custom_headers = JSON.parse(form.custom_headers_text || '{}') as Record<string, string>
      const body = { ...form, kind: 'user' as const, custom_headers }
      delete (body as Record<string, unknown>).custom_headers_text
      const saved = selected ? await api.updateConnection(selected.id, body) : await api.createConnection(body)
      await refresh(); setSelectedId(saved.id); setMessage({ ok: true, text: '本地连接档已保存。API Key 仅加密保存在本机。' })
    } catch (error) { setMessage({ ok: false, text: error instanceof Error ? error.message : String(error) }) }
    finally { setSaving(false) }
  }
  async function test(kind: 'test' | 'probe') {
    if (!selected) return
    try {
      const result = kind === 'test' ? await api.testConnection(selected.id, form.default_model) : await api.probeConnection(selected.id, form.default_model)
      if (kind === 'probe') setProbeResult(result)
      setMessage({ ok: result.ok === true, text: String(result.message || (result.ok ? '连接测试通过' : '连接测试失败')) })
    } catch (error) { setMessage({ ok: false, text: error instanceof Error ? error.message : String(error) }) }
  }
  async function remove() {
    if (!selected || !confirm(`删除连接档“${selected.name}”？`)) return
    await fetch(`/api/connections/${selected.id}`, { method: 'DELETE' })
    setSelectedId(null); await refresh()
  }
  return <div className="settings-page">
    <div className="page-heading"><div><h1>本地设置</h1><p>所有模型请求直接使用您在本机保存的连接档。应用不提供托管 API、登录、积分或云端账户服务。</p></div></div>
    {resource && <section className="card settings-card resource-card"><div className="settings-card-title"><div><h2>资源档</h2><p>控制本机 Agent 与进程并发，不改变模型调用方式。</p></div><Cpu size={20} /></div><div className="segmented large">{([['auto', '自动'], ['compat_8gb', '8 GB 兼容'], ['performance_16gb', '16 GB+ 性能']] as const).map(([value, label]) => <button key={value} className={resource.configured === value ? 'active' : ''} onClick={async () => setResource(await api.putResourceProfile(value))}>{label}</button>)}</div></section>}
    {dependencies && <section className="card settings-card dependency-card"><div className="settings-card-title"><div><h2>本机依赖</h2><p>显示当前后端从环境变量和 PATH 实际发现的依赖；不会安装、下载或修改系统配置。</p></div><button className="icon-button" title="重新检测本机依赖" onClick={() => void api.dependencies().then(setDependencies).catch((error) => setMessage({ ok: false, text: String(error) }))}><RefreshCw size={17} /></button></div><div className="dependency-python"><strong>Python {dependencies.python.version}</strong><span className={dependencies.python.available ? 'dependency-ok' : 'dependency-missing'}>{dependencies.python.available ? dependencies.python.path : '未找到'}</span></div><div className="dependency-grid">{dependencies.commands.map((item) => <div key={item.id} className="dependency-item"><span>{item.name}</span><strong className={item.available ? 'dependency-ok' : 'dependency-missing'}>{item.available ? '已发现' : '未发现'}</strong><small title={item.path ?? ''}>{item.path ?? '请安装后加入 PATH'}</small></div>)}</div></section>}
    <div className="settings-layout"><aside className="connection-list card"><div className="list-title"><span>连接档</span><button title="新增连接" onClick={() => { setSelectedId(null); setForm(emptyForm()); setMessage(null) }}><Plus size={15} /></button></div>{connections.length === 0 && <p className="empty-hint">尚未添加连接。请创建一个支持工具调用的 API 连接。</p>}{connections.map((profile) => <button key={profile.id} className={profile.id === selectedId ? 'connection-item active' : 'connection-item'} onClick={() => setSelectedId(profile.id)}><span className="connection-icon"><Server size={16} /></span><span><strong>{profile.name}</strong><small>{profile.default_model}</small></span><span className={profile.has_api_key ? 'key-dot active' : 'key-dot'} /></button>)}</aside>
      <div className="settings-main"><form onSubmit={save} className="card settings-card"><div className="settings-card-title"><div><h2>{selected ? '编辑连接档' : '新建连接档'}</h2><p>可使用域名根路径、`/v1`、`/chat/completions` 或 `/responses` 地址。</p></div><Link2 size={20} /></div>
        <div className="field-row"><Field label="Provider"><select value={form.provider_group} onChange={(event) => { const provider = event.target.value as ConnectionForm['provider_group']; setForm({ ...form, provider_group: provider, context_window: provider === 'claude' ? 1_000_000 : 270_000, context_window_source: 'group_default' }) }}><option value="openai">OpenAI / Codex SDK</option><option value="claude">Claude Agent SDK</option></select></Field><Field label="名称"><input required value={form.name} onChange={(event) => setForm({ ...form, name: event.target.value })} /></Field></div>
        <div className="field-row"><Field label="默认模型"><input required value={form.default_model} onChange={(event) => setForm({ ...form, default_model: event.target.value })} placeholder="gpt-5.6-sol" /></Field><Field label="Base URL"><input required value={form.base_url} onChange={(event) => setForm({ ...form, base_url: event.target.value })} placeholder="https://gateway.example.com/v1" /></Field></div>
        <div className="field-row"><Field label={`API Key ${selected?.has_api_key ? '（留空保留原密钥）' : ''}`}><div className="password-field"><input type={showKey ? 'text' : 'password'} value={form.api_key} onChange={(event) => setForm({ ...form, api_key: event.target.value })} placeholder="sk-..." /><button type="button" onClick={() => setShowKey(!showKey)}>{showKey ? <EyeOff size={16} /> : <Eye size={16} />}</button></div></Field><NumberField label="超时（秒）" value={form.timeout} min={10} max={1800} set={(timeout) => setForm({ ...form, timeout })} /></div>
        <div className="field-grid-4"><NumberField label="上下文窗口" value={form.context_window} min={16_384} max={2_000_000} step={1024} set={(context_window) => setForm({ ...form, context_window, context_window_source: 'user' })} /><NumberField label="最大并发" value={form.max_concurrency} min={1} max={16} set={(max_concurrency) => setForm({ ...form, max_concurrency })} /><NumberField label="每分钟请求（0 不限）" value={form.requests_per_minute} min={0} max={60_000} set={(requests_per_minute) => setForm({ ...form, requests_per_minute })} /><NumberField label="每分钟 Token（0 不限）" value={form.tokens_per_minute} min={0} max={100_000_000} step={1000} set={(tokens_per_minute) => setForm({ ...form, tokens_per_minute })} /></div>
        <div className="field-row"><Field label="工具协议"><select value={form.protocol_mode} onChange={(event) => setForm({ ...form, protocol_mode: event.target.value as ConnectionProfile['protocol_mode'] })}><option value="auto">自动探测</option><option value="chat_native_parallel">Chat 并行工具</option><option value="chat_native_serial">Chat 串行工具</option><option value="responses_http">Responses HTTP</option><option value="legacy_functions">Legacy Functions</option><option value="json_text">JSON 文本工具</option></select></Field><NumberField label="工具保留 Token" value={form.tool_reserve_tokens} min={1024} max={262144} step={1024} set={(tool_reserve_tokens) => setForm({ ...form, tool_reserve_tokens })} /></div>
        <Field label="自定义请求头（JSON）"><textarea rows={4} value={form.custom_headers_text} onChange={(event) => setForm({ ...form, custom_headers_text: event.target.value })} /></Field>
        {message && <div className={message.ok ? 'alert alert-success' : 'alert alert-error'}>{message.ok && <Check size={16} />}{message.text}</div>}{probeResult && <details className="probe-result"><summary>能力探测结果</summary><pre>{JSON.stringify(probeResult, null, 2)}</pre></details>}
        <div className="settings-buttons">{selected && <><button type="button" className="button" onClick={() => void test('test')}><TestTube2 size={16} />测试工具调用</button><button type="button" className="button" onClick={() => void test('probe')}><Cpu size={16} />深度探测</button><button type="button" className="button" onClick={() => void api.resetConnectionCapabilities(selected.id, form.default_model).then(() => setMessage({ ok: true, text: '能力缓存已清除。' }))}><RefreshCw size={16} />重置能力缓存</button><button type="button" className="button button-danger" onClick={() => void remove()}><Trash2 size={16} />删除</button></>}<button className="button button-primary" disabled={saving}><Save size={16} />{saving ? '保存中…' : '保存连接档'}</button></div>
      </form></div></div>
  </div>
}

function Field({ label, children }: { label: string; children: ReactNode }) { return <label className="field"><span>{label}</span>{children}</label> }
function NumberField({ label, value, set, min, max, step }: { label: string; value: number; set: (value: number) => void; min: number; max: number; step?: number }) { return <Field label={label}><input type="number" min={min} max={max} step={step} value={value} onChange={(event) => set(Number(event.target.value))} /></Field> }
