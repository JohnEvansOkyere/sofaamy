import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Badge, Stat } from '../components/ui.jsx'
import { IconWhatsApp, IconPlus } from '../components/icons.jsx'
import {
  getAgentStatus, getAgentStats, listAgentInbox, getAgentConversation, agentMediaUrl, runAgent,
  approveAgentDraft, rejectAgentDraft, sendAgentReply, simulateAgentMessage,
  takeOverConversation, handBackConversation, blockConversation, sendAgentFollowup,
} from '../lib/api.js'
import { useLiveRefresh } from '../lib/live.js'
import { timeAgo, GHS0 } from '../lib/whatsapp.js'
import '../styles/agent-inbox.css'

const KIND = {
  quote: ['green', 'Quote'],
  ask_details: ['blue', 'Questions'],
  handoff: ['orange', 'Handoff'],
  reply: ['gray', 'Reply'],
}
const EVENT_TONE = { draft: 'purple', sent: 'green', quote: 'green', rejected: 'red', send_failed: 'red', superseded: 'gray' }
const clock = (iso) => new Date(iso).toLocaleString('en-GB', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' })
const ghs = (n) => `GHS ${Number(n || 0).toLocaleString('en-GH', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
const errText = (e) => String(e.message || e).replace(/^API \d+: /, '').replace(/^\{"detail":"(.*)"\}$/, '$1')

function useReviewer() {
  const [name, setName] = useState(() => localStorage.getItem('agentReviewer') || '')
  const save = (v) => { setName(v); localStorage.setItem('agentReviewer', v) }
  return [name, save]
}

function Thread({ conv }) {
  return <div className="ai-thread">
    {conv.messages.map(m => <div key={m.id} className={`ai-bubble ${m.direction}`}>
      {m.has_media && m.mime.startsWith('image/') &&
        <a href={agentMediaUrl(m.id)} target="_blank" rel="noreferrer"><img src={agentMediaUrl(m.id)} alt="" /></a>}
      {m.has_media && m.mime === 'application/pdf' &&
        <a className="chip" href={agentMediaUrl(m.id)} target="_blank" rel="noreferrer">PDF</a>}
      {m.kind === 'audio' && <span className="chip">Voice note</span>}
      {m.text && <div className="ai-text">{m.text}</div>}
      <div className="ai-meta">{m.sent_by ? `${m.sent_by} · ` : ''}{timeAgo(m.created_at)}</div>
    </div>)}
  </div>
}

function Insights({ stats }) {
  if (!stats) return null
  const tiles = [
    ['Needs you', stats.needs_you, stats.needs_you ? 'red' : undefined],
    ['To review', stats.to_review, stats.to_review ? 'orange' : undefined],
    ['Quotes sent', stats.quotes_sent],
    ['Quoted today', GHS0(stats.quoted_value)],
    ['Messages today', stats.messages_in],
    ['Replies sent', stats.replies_sent],
    ['Open handoffs', stats.handoffs_open],
    ['Median review', stats.median_review_minutes == null ? '—' : `${stats.median_review_minutes} min`],
    ['Handled by agent', stats.handled_by_agent_pct == null ? '—' : `${stats.handled_by_agent_pct}%`],
    ['AI cost today', `$${Number(stats.ai_cost_usd || 0).toFixed(2)}`],
  ]
  return <div className="stats">
    {tiles.map(([label, value, tone]) => <Stat key={label} label={label} value={value} tone={tone} />)}
  </div>
}

// one plain line saying what the chat is waiting on (red = act, orange = chase)
const State = ({ state }) => state
  ? <span className={`ai-state ${state.tone}`} title={state.label}><span>{state.label}</span></span> : null

function NeedsYou({ rows, busy, onOpen, onDone }) {
  const items = rows.filter(r => r.needs_you)
  if (!items.length) return <div className="card ai-empty muted center">Nothing needs you</div>
  return <div className="card ai-needs">
    {items.map(r => <div key={r.id} className="ai-need">
      <div className="ai-need-who">
        <b>{r.name || `+${r.wa_id}`}</b>
        <span className="t-muted">{timeAgo(r.updated_at)}</span>
      </div>
      <div className="ai-need-why">
        <State state={r.state} />
        <div className="ai-row-text">{r.last_text}</div>
      </div>
      <div className="ai-need-act">
        <button className="btn btn-primary btn-sm" onClick={() => onOpen(r.id)}>Open chat</button>
        <button className="btn btn-ghost btn-sm" disabled={busy} onClick={() => onDone(r.id)}>Done</button>
      </div>
    </div>)}
  </div>
}

function Activity({ conv }) {
  return <div className="card ai-activity">
    {conv.timeline.map((e, i) => e.type.startsWith('message')
      ? <div key={i} className="ai-ev msg"><span className="ai-ev-time">{clock(e.at)}</span><span>{e.text}</span></div>
      : <div key={i} className={`ai-ev ${e.type}`}>
        <span className="ai-ev-time">{clock(e.at)}</span>
        <div className="ai-ev-body">
          <div className="ai-ev-head">
            <Badge tone={EVENT_TONE[e.type] || 'gray'}>{e.type === 'draft' ? (KIND[e.kind]?.[1] || 'Draft') : e.type === 'send_failed' ? 'Failed' : e.type[0].toUpperCase() + e.type.slice(1)}</Badge>
            <span>{e.text}</span>
            {e.type === 'quote' && conv.project_number &&
              <Link className="btn btn-ghost btn-sm" to={`/projects/${e.project_id}`}>{conv.project_number}</Link>}
          </div>
          {e.guidance && <div className="ai-ev-note">Rep note: {e.guidance}</div>}
          {!!e.steps?.length && <ol className="ai-ev-steps">{e.steps.map((s, j) => <li key={j}>{s}</li>)}</ol>}
          {!!e.flags?.length && <ul className="ai-issues">{e.flags.map((f, j) => <li key={j}>{f}</li>)}</ul>}
          {!!e.tokens && <small className="t-muted">{e.tokens.toLocaleString()} tokens</small>}
        </div>
      </div>)}
  </div>
}

function DraftCard({ draft, reviewer, onDone, busy, setBusy }) {
  const [text, setText] = useState(draft.message)
  const [note, setNote] = useState('')
  const [showTrace, setShowTrace] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => { setText(draft.message); setNote(''); setError('') }, [draft.id, draft.message])
  const [tone, label] = KIND[draft.kind] || KIND.reply
  const act = async (fn) => {
    if (!reviewer.trim()) { setError('Enter your name (top right)'); return }
    setBusy(true); setError('')
    try { await fn(); await onDone() } catch (e) { setError(errText(e)) } finally { setBusy(false) }
  }

  return <div className={`card ai-draft ${draft.needs_attention ? 'attention' : ''}`}>
    <div className="ai-draft-head">
      <Badge tone={tone}>{label}</Badge>
      <Badge tone={draft.confidence >= 0.75 ? 'green' : 'orange'}>{Math.round(draft.confidence * 100)}%</Badge>
      {draft.needs_attention && <Badge tone="red">Check</Badge>}
      {draft.status === 'send_failed' && <Badge tone="red">Send failed</Badge>}
      <span className="ai-summary">{draft.summary}</span>
    </div>

    {!!draft.issues.length && <ul className="ai-issues">{draft.issues.map((x, i) => <li key={i}>{x}</li>)}</ul>}

    {!!draft.lines.length && <table className="tbl ai-lines">
      <thead><tr><th>Item</th><th>Size (mm)</th><th>Qty</th><th>Glass</th><th className="right">Amount</th></tr></thead>
      <tbody>
        {draft.lines.map((l, i) => <tr key={i} title={[l.customer_words, ...(l.assumptions || [])].join('\n')}>
          <td>{l.name}</td><td className="t-mono">{l.width_mm} × {l.height_mm}</td>
          <td className="t-mono">{l.qty}</td><td>{l.glass || 'Default'}</td>
          <td className="right t-mono">{ghs(l.line_total)}</td>
        </tr>)}
        {draft.totals && <tr>
          <td colSpan={4}>Labour</td>
          <td className="right t-mono">{ghs(draft.totals.client_grand_total - draft.lines.reduce((a, l) => a + l.line_total, 0))}</td>
        </tr>}
        {draft.totals && <tr className="ai-total"><td colSpan={4}>Total</td><td className="right t-mono">{ghs(draft.totals.client_grand_total)}</td></tr>}
      </tbody>
    </table>}

    <textarea className="ai-message" rows={Math.min(14, Math.max(4, text.split('\n').length + 1))}
      value={text} onChange={e => setText(e.target.value)} disabled={busy} />

    {error && <div className="ai-error">{error}</div>}

    <div className="ai-actions">
      <button className="btn btn-primary" disabled={busy}
        onClick={() => act(() => approveAgentDraft(draft.id, reviewer, text))}>
        <IconWhatsApp style={{ width: 15, height: 15 }} /> Approve & send
      </button>
      <input className="ai-note" placeholder="Note to agent" value={note}
        onChange={e => setNote(e.target.value)} disabled={busy} />
      <button className="btn btn-ghost" disabled={busy || !note.trim()}
        onClick={() => act(() => rejectAgentDraft(draft.id, reviewer, note, true))}>Redo</button>
      <button className="btn btn-ghost" disabled={busy}
        onClick={() => act(() => rejectAgentDraft(draft.id, reviewer, note, false))}>Reject</button>
      <button className="btn btn-ghost btn-sm ai-trace-btn" onClick={() => setShowTrace(v => !v)}>Trace</button>
    </div>

    {showTrace && <pre className="ai-trace">{JSON.stringify(draft.trace, null, 1)}</pre>}
  </div>
}

function TestMessage({ onSent, onClose }) {
  const [form, setForm] = useState({ phone: '233240000001', name: 'Demo Customer', text: '' })
  const [file, setFile] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const send = async () => {
    setBusy(true); setError('')
    try {
      let image_b64 = '', mime = ''
      if (file) {
        mime = file.type
        image_b64 = await new Promise((res, rej) => {
          const r = new FileReader()
          r.onload = () => res(String(r.result).split(',')[1]); r.onerror = rej
          r.readAsDataURL(file)
        })
      }
      const conv = await simulateAgentMessage({ ...form, image_b64, mime })
      onSent(conv.id)
    } catch (e) { setError(errText(e)) } finally { setBusy(false) }
  }
  return <div className="modal-back" onClick={onClose}>
    <div className="modal ai-sim" onClick={e => e.stopPropagation()}>
      <h3>Test message</h3>
      <div className="ai-sim-row">
        <input value={form.phone} onChange={e => setForm({ ...form, phone: e.target.value })} placeholder="Phone" />
        <input value={form.name} onChange={e => setForm({ ...form, name: e.target.value })} placeholder="Name" />
      </div>
      <textarea rows={4} value={form.text} placeholder="Message"
        onChange={e => setForm({ ...form, text: e.target.value })} />
      <input type="file" accept="image/*,application/pdf" onChange={e => setFile(e.target.files[0] || null)} />
      {error && <div className="ai-error">{error}</div>}
      <div className="ai-actions">
        <button className="btn btn-primary" disabled={busy || !(form.text.trim() || file)} onClick={send}>
          {busy ? 'Agents working…' : 'Send'}
        </button>
        <button className="btn btn-ghost" onClick={onClose} disabled={busy}>Cancel</button>
      </div>
    </div>
  </div>
}

export default function AgentInbox() {
  const [reviewer, setReviewer] = useReviewer()
  const [status, setStatus] = useState(null)
  const [rows, setRows] = useState([])
  const [selected, setSelected] = useState(null)
  const [conv, setConv] = useState(null)
  const [busy, setBusy] = useState(false)
  const [reply, setReply] = useState('')
  const [error, setError] = useState('')
  const [testing, setTesting] = useState(false)
  const [stats, setStats] = useState(null)
  const [page, setPage] = useState('chats')
  const [alerts, setAlerts] = useState(() => 'Notification' in window ? Notification.permission : 'denied')
  const [view, setView] = useState('chat')
  const [params] = useSearchParams()
  useEffect(() => { const c = Number(params.get('c')); if (c) open(c) }, [params]) // eslint-disable-line react-hooks/exhaustive-deps

  // chats already opened (or hovered) show at once; a fresh copy replaces them
  const cache = useRef({})
  const selectedRef = useRef(null)
  const loadConv = useCallback(async (id) => {
    const c = await getAgentConversation(id)
    cache.current[id] = c
    if (selectedRef.current === id) setConv(c)  // ignore a slower reply for a chat left already
    return c
  }, [])
  const prefetch = (id) => { if (!cache.current[id]) loadConv(id).catch(() => {}) }

  const refresh = useCallback(async () => {
    const [list] = await Promise.all([listAgentInbox(),
      selectedRef.current && loadConv(selectedRef.current)])
    setRows(list)
    getAgentStats().then(setStats).catch(() => {})
  }, [loadConv])
  useLiveRefresh(refresh, 4000)
  useEffect(() => { getAgentStatus().then(setStatus).catch(() => {}) }, [])
  useEffect(() => { refresh().catch(() => {}) }, [refresh])

  const pending = conv?.drafts.filter(d => d.status === 'pending' || d.status === 'send_failed').at(-1)
  const needCount = rows.filter(r => r.needs_you).length
  const doAct = async (fn) => {
    if (!reviewer.trim()) { setError('Enter your name (top right)'); return }
    setBusy(true); setError('')
    try { await fn(); await refresh() } catch (e) { setError(errText(e)) } finally { setBusy(false) }
  }
  const open = (id) => {
    if (selectedRef.current !== id) setReply('')  // a half-typed reply never goes to the wrong customer
    selectedRef.current = id
    setSelected(id); setView('chat'); setPage('chats'); setError('')
    setConv(cache.current[id] || null)
    loadConv(id).catch(e => setError(errText(e)))
  }
  // menu items close the "•••" menu before acting
  const menu = (fn) => (e) => { e.currentTarget.closest('details').open = false; fn() }
  const PAGES = [['chats', 'Chats'], ['needs', 'Needs you'], ['insights', 'Insights']]

  return <div className="agent-inbox">
    <div className="ai-top">
      <h1>WhatsApp</h1>
      <div className="ai-pages">
        {PAGES.map(([k, l]) => <button key={k} className={page === k ? 'on' : ''} onClick={() => setPage(k)}>
          {l}{k === 'needs' && needCount > 0 && <span className="ai-count">{needCount}</span>}</button>)}
      </div>
      <div className="ai-top-tools">
        {status && <Badge tone={status.whatsapp_live ? 'green' : 'gray'}>{status.whatsapp_live ? 'Live' : 'Simulation'}</Badge>}
        <input className="ai-reviewer" placeholder="Your name" value={reviewer} onChange={e => setReviewer(e.target.value)} />
        {alerts === 'default' && <button className="btn btn-ghost btn-sm"
          onClick={() => Notification.requestPermission().then(setAlerts)}>Enable alerts</button>}
        <button className="btn btn-ghost btn-sm" onClick={() => setTesting(true)}><IconPlus style={{ width: 14, height: 14 }} /> Test message</button>
      </div>
    </div>

    {error && page !== 'chats' && <div className="ai-error">{error}</div>}
    {page === 'insights' && <Insights stats={stats} />}
    {page === 'needs' && <NeedsYou rows={rows} busy={busy} onOpen={open}
      onDone={(id) => doAct(() => handBackConversation(id))} />}

    {page === 'chats' && <div className="ai-layout">
      <div className="card ai-list">
        {[...rows].sort((a, b) => !!b.needs_you - !!a.needs_you).map(r =>
          <button key={r.id} className={`ai-row ${selected === r.id ? 'on' : ''}`} onClick={() => open(r.id)} onMouseEnter={() => prefetch(r.id)}>
            <div className="ai-row-top">
              <b>{r.name || `+${r.wa_id}`}</b>
              <span className="t-muted">{timeAgo(r.updated_at)}</span>
            </div>
            <div className="ai-row-text">{r.last_text}</div>
            <State state={r.state} />
          </button>)}
        {!rows.length && <div className="muted center ai-empty">No conversations</div>}
      </div>

      <div className="card ai-main">
        {!conv && <div className="ai-empty muted center">{selected ? 'Loading…' : 'Select a conversation'}</div>}
        {conv && <>
          <div className="ai-conv-head">
            <div className="ai-conv-who">
              <b>{conv.name || `+${conv.wa_id}`}</b>
              <span className="t-muted">+{conv.wa_id}</span>
            </div>
            <State state={conv.state} />
            <div className="ai-conv-tools">
              {conv.project_id && <Link className="btn btn-ghost btn-sm" to={`/projects/${conv.project_id}`}>{conv.project_number || 'Project'}</Link>}
              {conv.status !== 'blocked' && ((conv.paused || conv.needs_you)
                ? <button className="btn btn-primary btn-sm" disabled={busy}
                  onClick={() => doAct(() => handBackConversation(conv.id))}>Hand back to agent</button>
                : <button className="btn btn-ghost btn-sm" disabled={busy}
                  onClick={() => doAct(() => takeOverConversation(conv.id, reviewer))}>Take over</button>)}
              <details className="ai-more">
                <summary className="btn btn-ghost btn-sm" aria-label="More actions">•••</summary>
                <div className="ai-menu">
                  <button onClick={menu(() => setView(view === 'chat' ? 'activity' : 'chat'))}>
                    {view === 'chat' ? 'Agent activity' : 'Back to chat'}</button>
                  <button disabled={busy || conv.processing}
                    onClick={menu(() => doAct(() => runAgent(conv.id)))}>{conv.processing ? 'Agent working…' : 'Run agent again'}</button>
                  <button disabled={busy}
                    onClick={menu(() => doAct(() => blockConversation(conv.id, conv.status !== 'blocked')))}>
                    {conv.status === 'blocked' ? 'Unblock' : 'Block number'}</button>
                </div>
              </details>
            </div>
          </div>
          {conv.error && <div className="ai-error">{conv.error}</div>}
          {view === 'chat' ? <Thread conv={conv} /> : <Activity conv={conv} />}
          {pending && <DraftCard draft={pending} reviewer={reviewer} onDone={refresh} busy={busy} setBusy={setBusy} />}
          {error && <div className="ai-error">{error}</div>}
          {conv.window_open ? <div className="ai-reply">
            <textarea rows={2} placeholder="Reply yourself" value={reply} onChange={e => setReply(e.target.value)} disabled={busy} />
            <button className="btn btn-primary" disabled={busy || !reply.trim()}
              onClick={() => doAct(async () => { await sendAgentReply(conv.id, reviewer, reply); setReply('') })}>Send</button>
          </div> : <div className="ai-reply">
            <Badge tone="gray">24-hour window closed</Badge>
            <button className="btn btn-primary" disabled={busy}
              onClick={() => doAct(() => sendAgentFollowup(conv.id, reviewer))}>Send follow-up</button>
          </div>}
        </>}
      </div>
    </div>}

    {testing && <TestMessage onClose={() => setTesting(false)}
      onSent={(id) => { setTesting(false); open(id) }} />}
  </div>
}
