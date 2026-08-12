import { FilePlus2 } from 'lucide-react'
import { Link } from 'react-router-dom'

export function EmptyState() {
  return (
    <section className="empty-state card">
      <span className="empty-icon"><FilePlus2 size={28} /></span>
      <h2>还没有竞赛项目</h2>
      <p>上传赛题与附件，选择竞赛模板后即可启动完整的数模主链。</p>
      <Link className="button button-primary" to="/new">创建第一个工作流</Link>
    </section>
  )
}

