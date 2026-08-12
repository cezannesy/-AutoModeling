export function Logo({ compact = false }: { compact?: boolean }) {
  return (
    <div className="brand">
      <span className="brand-mark" aria-hidden="true"><svg viewBox="0 0 48 48"><path d="M24 5 40.5 14.5v19L24 43 7.5 33.5v-19Z" /><path d="m15 30 6.2-12 5.4 12L33 18" /><circle cx="15" cy="30" r="2.2" /><circle cx="21.2" cy="18" r="2.2" /><circle cx="26.6" cy="30" r="2.2" /><circle cx="33" cy="18" r="2.2" /></svg></span>
      {!compact && <span className="brand-name"><strong>AModeling</strong><small>RESEARCH WORKSPACE</small></span>}
    </div>
  )
}
