import { CURRENT_USER } from '../data/seed.js'
import { IconSearch, IconBell, IconWhatsApp } from './icons.jsx'

export default function Topbar({ navHidden, onShowNav, onOpenDrawer }) {
  return (
    <header className="topbar">
      {/* desktop: brings back a hidden rail · phone/tablet: opens the drawer */}
      <button className={`tb-menu${navHidden ? '' : ' mobile-only'}`} title="Menu" aria-label="Open menu"
        onClick={() => window.matchMedia('(max-width:1023px)').matches ? onOpenDrawer() : onShowNav()}>
        <span/><span/><span/>
      </button>
      <label className="tb-search">
        <IconSearch />
        <input placeholder="Search jobs, clients, quotes…" />
      </label>
      <div className="tb-actions">
        <span className="tb-icon tb-wa" title="WhatsApp connected"><IconWhatsApp /></span>
        <span className="tb-icon" title="Notifications"><IconBell /><span className="dot"/></span>
        <div className="tb-user">
          <div className="tb-user-txt">
            <div className="nm">{CURRENT_USER.name}</div>
            <div className="rl">{CURRENT_USER.role}</div>
          </div>
          <div className="tb-avatar">{CURRENT_USER.initials}</div>
        </div>
      </div>
    </header>
  )
}
