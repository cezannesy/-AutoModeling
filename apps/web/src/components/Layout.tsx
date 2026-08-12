import { Activity, Home, Plus, Settings } from 'lucide-react'
import { useEffect, useState } from 'react'
import { NavLink, Outlet } from 'react-router-dom'
import { api } from '../api'
import { Logo } from './Logo'

const links = [
  { to: '/', label: '工作流', icon: Home },
  { to: '/new', label: '新建', icon: Plus },
  { to: '/settings', label: '设置', icon: Settings },
]

export function Layout() {
  const [service, setService] = useState<'checking' | 'online' | 'offline'>('checking')
  useEffect(() => {
    let active = true
    const check = async () => {
      try { const health = await api.health(); if (active) setService(health.ok ? 'online' : 'offline') }
      catch { if (active) setService('offline') }
    }
    void check()
    const timer = window.setInterval(() => void check(), 10_000)
    return () => { active = false; window.clearInterval(timer) }
  }, [])
  return <div className="app-shell">
    <aside className="topbar"><Logo /><div className="nav-caption">WORKSPACE</div><nav className="nav-links">{links.map(({ to, label, icon: Icon }) => <NavLink key={to} to={to} end={to === '/'} className={({ isActive }) => isActive ? 'nav-link active' : 'nav-link'}><Icon size={17} /><span>{label}</span></NavLink>)}</nav>
      <div className="topbar-actions"><Activity size={15} /><span><strong>本地引擎</strong><small><i className={`online-dot service-${service}`} />{service === 'online' ? '服务正常' : service === 'offline' ? '服务离线' : '正在检查'}</small></span></div>
    </aside><main className="page"><Outlet /></main>
  </div>
}
