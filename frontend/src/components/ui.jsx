import { avatarColor, statusTone } from '../data/seed.js'
import { IconArrowUp, IconArrowDown } from './icons.jsx'

export function PageHead({ title, subtitle, children }) {
  return (
    <div className="page-head">
      <div><h1>{title}</h1>{subtitle && <p>{subtitle}</p>}</div>
      {children && <div className="flex gap wrap">{children}</div>}
    </div>
  )
}

export function Card({ title, sub, action, children, pad = true, className = '' }) {
  return (
    <div className={`card ${className}`}>
      {title && (
        <div className="card-head">
          <div><h3>{title}</h3>{sub && <div className="sub">{sub}</div>}</div>
          {action}
        </div>
      )}
      {pad ? <div className="card-pad">{children}</div> : children}
    </div>
  )
}

// One KPI design everywhere: label, value, optional meta line, and at most a
// small tone dot. Icons are accepted for compatibility but not drawn.
export function Stat({ label, value, trend, dir = 'flat', tone }) {
  return (
    <div className="stat" data-tone={tone}>
      <div className="lbl">{label}</div>
      <div className="val">{value}</div>
      {trend && (
        <div className={`trend ${dir}`}>
          {dir==='up' && <IconArrowUp/>}
          {dir==='down' && <IconArrowDown/>}
          {trend}
        </div>
      )}
    </div>
  )
}

// A KPI strip: the first `primary` tiles show, the rest fold behind "More".
export function Stats({ children, primary = 4 }) {
  const tiles = [children].flat(Infinity).filter(Boolean)
  const shown = tiles.slice(0, primary), rest = tiles.slice(primary)
  return <>
    <div className="stats">{shown}</div>
    {rest.length > 0 && <details className="stats-more">
      <summary>{rest.length} more</summary>
      <div className="stats">{rest}</div>
    </details>}
  </>
}

export const Badge = ({ children, tone }) =>
  <span className={`badge ${tone?`b-${tone}`:statusTone(children)}`}><span className="bdot"/>{children}</span>

export function Person({ name, sub, i = 0 }) {
  const initials = name.split(' ').map(w=>w[0]).slice(0,2).join('')
  return (
    <div className="person">
      <span className="ava" style={{ background:avatarColor(i) }}>{initials}</span>
      <div><div className="nm">{name}</div>{sub && <div className="sub">{sub}</div>}</div>
    </div>
  )
}

export const Progress = ({ value, color }) =>
  <div className="progress"><i style={{ width:`${value}%`, background:color }}/></div>
