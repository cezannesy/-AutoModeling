import { AlertTriangle, CheckCircle2, ShieldCheck } from 'lucide-react'
import { useState } from 'react'

const clauses = [
  '本工具为 AI 辅助科研工具，生成的内容仅供参考和学习交流使用。用户应对最终提交的论文内容负全部责任。',
  'AI 生成的内容可能存在错误、不准确或不完整之处，用户在使用前应仔细审核和修改。',
  '用户应遵守所在学校和竞赛组委会的学术诚信规定，合理使用 AI 工具。本工具不鼓励任何形式的学术不端行为。',
  '本工具不对因使用生成内容而产生的任何直接或间接损失承担责任。',
  '使用本工具即表示您已阅读并同意以上条款。',
  '请勿上传无权处理的保密资料、个人信息或受知识产权保护的材料。用户应自行确认数据来源、授权范围与隐私合规性。',
  '模型生成的引用、事实、数据、公式、代码与结论均须独立核验，不得将 AI 输出视为已经验证的学术来源或专业意见。',
  '使用第三方 API 时，相关题面、数据和上下文可能传输至对应服务商。用户应遵守其服务条款并自行承担数据传输与调用风险。',
  '本工具不保证生成内容满足参赛资格、竞赛规则或学校审核要求，也不对评审结果、名次或获奖作任何承诺。',
]

export function DisclaimerModal({ onAccepted }: { onAccepted: () => Promise<void> | void }) {
  const [confirmed, setConfirmed] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  async function accept() {
    setSubmitting(true); setError('')
    try { await onAccepted() }
    catch (cause) { setError(cause instanceof Error ? cause.message : '无法确认免责声明。') }
    finally { setSubmitting(false) }
  }
  return <div className="disclaimer-backdrop" role="presentation"><section className="disclaimer-modal" role="dialog" aria-modal="true" aria-labelledby="disclaimer-title">
    <div className="disclaimer-head"><span className="disclaimer-icon"><ShieldCheck size={27} /></span><div><p>BEFORE YOU BEGIN</p><h2 id="disclaimer-title">使用须知与责任声明</h2></div></div>
    <div className="disclaimer-note"><AlertTriangle size={17} /><span>请完整阅读。该声明不会替代学校、竞赛组委会或 API 服务商的规定。</span></div>
    <ol className="disclaimer-clauses">{clauses.map((clause, index) => <li key={clause}><span>{index + 1}</span><p>{clause}</p></li>)}</ol>
    <label className="disclaimer-confirm"><input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} /><span><strong>我已阅读、理解并同意以上全部条款</strong><small>我会在提交前人工审核生成内容，并遵守适用的学术诚信规定。</small></span></label>
    {error && <div className="alert alert-error">{error}</div>}
    <div className="disclaimer-footer"><span>声明版本 1.1 · 每次启动均需重新确认</span><button className="button button-primary button-large" disabled={!confirmed || submitting} onClick={() => void accept()}><CheckCircle2 size={18} />{submitting ? '正在确认' : '同意并继续'}</button></div>
  </section></div>
}
