import { useState, useEffect } from 'react'
import { Outlet, useLocation } from 'react-router-dom'
import Sidebar from './Sidebar.jsx'
import Topbar from './Topbar.jsx'

// The page's own <h1> is its title on screen; this map only names the tab.
const TITLES = {
  '/':            'Dashboard',
  '/configurator':'Design Configurator',
  '/leads':       'Leads',
  '/whatsapp':    'WhatsApp',
  '/customers':   'Customers',
  '/projects':    'Projects',
  '/quotations':  'Quotes',
  '/surveys':     'Surveys',
  '/technical-workflow':'Technical Workflow',
  '/accounts':    'Accounts',
  '/drawings':    'Drawings',
  '/production':  'Production',
  '/inventory':   'Inventory',
  '/dispatch':    'Dispatch',
  '/quality':     'Quality',
  '/reports':     'Documents & Reports',
  '/insights':    'Insights & KPIs',
  '/settings':    'Settings',
}

// Width follows the kind of page: summaries read in a centred 1080px column
// (the default), registers/tables get 1280px so columns don't truncate,
// boards use the full window, settings is a narrow form.
const BOARD = ['/production', '/projects', '/whatsapp']
const TABLE = ['/quotations', '/leads', '/customers', '/surveys', '/technical-workflow',
  '/accounts', '/drawings', '/inventory', '/dispatch', '/quality', '/production']
const NARROW = ['/settings']

// Focus pages hide the navigation entirely so the work surface owns the screen.
// A project carries its own header bar (back, name, work areas, running total),
// so the application chrome steps aside completely while you are inside one.
const FOCUS = ['/configurator']
const isProjectWorkspace = pathname => /^\/projects\/[^/]+$/.test(pathname)

export default function Layout() {
  const { pathname } = useLocation()
  const inProject = isProjectWorkspace(pathname)
  const isFocus = FOCUS.includes(pathname) || inProject
  const [navHidden, setNavHidden] = useState(isFocus)
  const [drawerOpen, setDrawerOpen] = useState(false)
  useEffect(() => { setNavHidden(isFocus) }, [isFocus])

  useEffect(() => {
    const base = '/' + (pathname.split('/')[1] || '')
    document.title = `${inProject ? 'Project' : TITLES[base] || 'Fabra'} · Fabra`
    setDrawerOpen(false)
  }, [pathname, inProject])

  // phone/tablet drawer: lock page scroll and close on Esc while open
  useEffect(() => {
    if (!drawerOpen) return
    document.body.style.overflow = 'hidden'
    const onKey = e => { if (e.key === 'Escape') setDrawerOpen(false) }
    window.addEventListener('keydown', onKey)
    return () => { document.body.style.overflow = ''; window.removeEventListener('keydown', onKey) }
  }, [drawerOpen])

  const section = '/' + (pathname.split('/')[1] || '')
  const width = isFocus ? ' content-wide'
    : BOARD.includes(pathname) ? ' content-board'
    : NARROW.includes(section) ? ' content-narrow'
    : TABLE.includes(section) ? ' content-table' : ''

  return (
    <div className="shell">
      <Sidebar hidden={navHidden} open={drawerOpen} onToggle={() => setNavHidden(v => !v)} />
      {drawerOpen && <div className="nav-scrim" onClick={() => setDrawerOpen(false)} />}
      <div className="main-col">
        {/* a project renders its own header bar, so the app topbar steps aside */}
        {!inProject && <Topbar navHidden={navHidden}
          onShowNav={() => setNavHidden(false)} onOpenDrawer={() => setDrawerOpen(true)} />}
        <main className={`content${width}`}><Outlet /></main>
      </div>
    </div>
  )
}
