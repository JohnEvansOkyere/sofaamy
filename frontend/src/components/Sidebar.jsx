import { useEffect, useRef, useState } from 'react'
import { NavLink } from 'react-router-dom'
import { COMPANY } from '../data/seed.js'
import { getDashboard, getAgentAttention } from '../lib/api.js'
import {
  IconDashboard, IconUsers, IconFactory, IconFile,
  IconBox, IconTruck, IconShield, IconGear,
  IconLayers, IconWallet, IconRuler, IconWhatsApp,
} from './icons.jsx'

// Eleven primary destinations. Everything project-specific (configurator,
// technical chain, reports, surveys) is reached inside the project it belongs
// to; Quotes and Drawings stay in the rail as cross-project queues.
const NAV = [
  { to:'/',           label:'Dashboard',  icon:IconDashboard, end:true },
  { to:'/leads',      label:'Leads',      icon:IconUsers },
  { to:'/whatsapp',   label:'WhatsApp',   icon:IconWhatsApp, countKey:'whatsapp', alert:true },
  { to:'/projects',   label:'Projects',   icon:IconLayers },
  { to:'/quotations', label:'Quotes',     icon:IconFile,    countKey:'quotation' },
  { to:'/accounts',   label:'Accounts',   icon:IconWallet,  countKey:'accounts' },
  { to:'/drawings',   label:'Drawings',   icon:IconRuler },
  { to:'/production', label:'Production', icon:IconFactory, countKey:'production' },
  { to:'/quality',    label:'Quality',    icon:IconShield },
  { to:'/inventory',  label:'Inventory',  icon:IconBox },
  { to:'/dispatch',   label:'Dispatch',   icon:IconTruck },
]

export default function Sidebar({ hidden = false, open = false, onToggle }) {
  const [counts, setCounts] = useState({})
  useEffect(() => {
    getDashboard().then(data => setCounts(Object.fromEntries(
      (data.pipeline || []).map(item => [item.key, item.count]),
    ))).catch(() => {})
  }, [])
  const whatsapp = useWhatsAppAlerts()

  return (
    <aside className={`sidebar${hidden ? ' hidden' : ''}${open ? ' open' : ''}`}>
      <div className="sb-brand">
          <div className="sb-logo">F</div>
          <div className="sb-brand-txt">
          <div className="n">Fabra</div>
          <div className="s">Fabrication operations</div>
        </div>
        <button className="sb-toggle" onClick={onToggle} title="Hide menu">«</button>
      </div>
      <nav className="sb-scroll">
        {NAV.map(it => {
          const Icon = it.icon
          return (
            <NavLink key={it.to} to={it.to} end={it.end} title={it.label}
              className={({isActive}) => `sb-link ${isActive?'active':''}`}>
              <Icon /><span>{it.label}</span>
              {it.alert ? whatsapp > 0 && <span className="count alert">{whatsapp}</span>
                : it.countKey && counts[it.countKey] != null &&
                <span className="count">{counts[it.countKey]}</span>}
            </NavLink>
          )
        })}
      </nav>
      <div className="sb-tail">
        <NavLink to="/settings" title="Settings"
          className={({isActive}) => `sb-link ${isActive?'active':''}`}>
          <IconGear /><span>Settings</span>
        </NavLink>
      </div>
      <div className="sb-foot">
        <b>{COMPANY.name}</b><br/>Powered by {COMPANY.poweredBy}
      </div>
    </aside>
  )
}

// WhatsApp conversations a person must act on: polled on every page, with a
// sound and a browser notification when a new one appears.
function useWhatsAppAlerts() {
  const [count, setCount] = useState(0)
  const seen = useRef(null)
  useEffect(() => {
    let active = true
    const poll = () => getAgentAttention().then(({ count, items }) => {
      if (!active) return
      setCount(count)
      const ids = new Set(items.map(i => i.id))
      const fresh = seen.current ? items.filter(i => !seen.current.has(i.id)) : []
      seen.current = ids
      if (fresh.length) alertRep(fresh[0])
    }).catch(() => {})
    poll()
    const timer = setInterval(poll, 15000)
    return () => { active = false; clearInterval(timer) }
  }, [])
  return count
}

function alertRep(item) {
  try {
    const ctx = new AudioContext()
    const osc = ctx.createOscillator()
    const gain = ctx.createGain()
    osc.frequency.value = 880
    gain.gain.setValueAtTime(0.15, ctx.currentTime)
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.4)
    osc.connect(gain).connect(ctx.destination)
    osc.start(); osc.stop(ctx.currentTime + 0.4)
  } catch { /* sound is optional */ }
  if ('Notification' in window && Notification.permission === 'granted') {
    const n = new Notification(`WhatsApp: ${item.name}`, { body: item.reason, tag: `wa-${item.id}` })
    n.onclick = () => { window.focus(); window.location.assign(`/whatsapp?c=${item.id}`) }
  }
}
