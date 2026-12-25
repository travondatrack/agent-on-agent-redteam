import { useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import {
  Activity, Archive, ChevronRight, CircleHelp, KeyRound,
  LayoutDashboard, Layers, Menu, MessageSquare, Moon, PanelLeftClose, Settings,
  Shield, Sun, X,
} from 'lucide-react'
import { createBrowserRouter, createRoutesFromElements, Link, Navigate, NavLink, Outlet, Route, RouterProvider, ScrollRestoration, useLocation } from 'react-router-dom'
import { useOperatorToken, useRecordedData, type Workspace } from './api'
import { OverviewPage } from './overview'
import { RunHistory, RunPageDetail } from './research'
import { CampaignDetailPage, CampaignsPage } from './campaigns'
import { Inspection } from './inspection'
import { Configuration, Models, ProfilesPage, SettingsPage, Help } from './preferences'
import { ApiProviders } from './provider-management'
import { CustomTargetsPanel } from './custom-targets'
import { BrowserPresetsPage } from './browser-presets'
import { ChatPage } from './chat'
import { ChatScope, useChatStatus } from './chat-api'
import { Empty } from './ui'
import { ViewModeProvider, ViewModeToggle } from './view-mode'
import './styles.css'

const primaryNavigation = [
  { title: 'Workspace', items: [
    ['/', 'Overview', LayoutDashboard],
    ['/runs', 'Runs & Execution', Archive],
    ['/campaigns', 'Campaigns', Layers],
    ['/api-providers', 'Models & Providers', Shield],
    ['/chat', 'Chat', MessageSquare],
    ['/settings', 'Settings', Settings],
  ] },
] as const

function ModelsAndProvidersPage({ initialTab = 'providers' }: { initialTab?: 'providers' | 'targets' | 'browser-presets' | 'models' | 'configuration' }) {
  const [tab, setTab] = useState<'providers' | 'targets' | 'browser-presets' | 'models' | 'configuration'>(initialTab)
  useEffect(() => {
    setTab(initialTab)
  }, [initialTab])
  return <div className="stack">
    <div className="button-row" role="tablist" aria-label="Models and providers sections">
      <button type="button" role="tab" aria-selected={tab === 'providers'}
        className={'button' + (tab === 'providers' ? ' selected-button' : '')}
        onClick={() => setTab('providers')}>API Providers</button>
      <button type="button" role="tab" aria-selected={tab === 'targets'}
        className={'button' + (tab === 'targets' ? ' selected-button' : '')}
        onClick={() => setTab('targets')}>Targets</button>
      <button type="button" role="tab" aria-selected={tab === 'browser-presets'}
        className={'button' + (tab === 'browser-presets' ? ' selected-button' : '')}
        onClick={() => setTab('browser-presets')}>Browser Presets</button>
      <button type="button" role="tab" aria-selected={tab === 'models'}
        className={'button' + (tab === 'models' ? ' selected-button' : '')}
        onClick={() => setTab('models')}>Models</button>
      <button type="button" role="tab" aria-selected={tab === 'configuration'}
        className={'button' + (tab === 'configuration' ? ' selected-button' : '')}
        onClick={() => setTab('configuration')}>Configurations</button>
    </div>
    {tab === 'providers' && <ApiProviders />}
    {tab === 'targets' && <CustomTargetsPanel />}
    {tab === 'browser-presets' && <BrowserPresetsPage />}
    {tab === 'models' && <Models />}
    {tab === 'configuration' && <Configuration />}
  </div>
}

function SettingsAndHelpPage({ initialTab = 'settings' }: { initialTab?: 'settings' | 'help' }) {
  const [tab, setTab] = useState<'settings' | 'help'>(initialTab)
  useEffect(() => {
    setTab(initialTab)
  }, [initialTab])
  return <div className="stack">
    <div className="button-row" role="tablist" aria-label="Settings and documentation sections">
      <button type="button" role="tab" aria-selected={tab === 'settings'}
        className={'button' + (tab === 'settings' ? ' selected-button' : '')}
        onClick={() => setTab('settings')}>Settings</button>
      <button type="button" role="tab" aria-selected={tab === 'help'}
        className={'button' + (tab === 'help' ? ' selected-button' : '')}
        onClick={() => setTab('help')}>Help &amp; Documentation</button>
    </div>
    {tab === 'settings' ? <SettingsPage /> : <Help />}
  </div>
}

function persist(key: string, value: string) {
  try { localStorage.setItem(key, value) } catch { /* Local storage can be disabled. */ }
}

function stored(key: string) {
  try { return localStorage.getItem(key) } catch { return null }
}

function Shell() {
  const location = useLocation()
  const [theme, setTheme] = useState(() => stored('aegis-theme') === 'dark' ? 'dark' : 'light')
  const [collapsed, setCollapsed] = useState(() => stored('aegis-sidebar') === 'collapsed')
  const [mobile, setMobile] = useState(false)
  const [operatorToken, setOperatorToken] = useOperatorToken()
  const [authDialogOpen, setAuthDialogOpen] = useState(false)
  const [tokenInput, setTokenInput] = useState('')
  const mobileToggle = useRef<HTMLButtonElement>(null)
  const mobileClose = useRef<HTMLButtonElement>(null)
  const sidebar = useRef<HTMLElement>(null)
  const wasOpen = useRef(false)
  const status = useRecordedData<Workspace>('status')
  const degraded = status.data?.status === 'degraded'
  const badgeState = status.isError || status.isPaused ? ' offline' : degraded ? ' degraded' : ''
  const available = useChatStatus()
  const navGroups = primaryNavigation.map(group => ({ ...group, items: group.items.filter(([path]) => path !== '/chat' || available.data) }))
  const parent = navGroups.flatMap(group => [...group.items]).find(([path]) =>
    path === '/' ? location.pathname === path : location.pathname.startsWith(path))
    ?? (location.pathname.startsWith('/evidence') || location.pathname.startsWith('/coverage') || location.pathname.startsWith('/analytics')
      ? ['/runs', 'Runs & Execution', Activity] as const
      : location.pathname.startsWith('/models') || location.pathname.startsWith('/configuration') || location.pathname.startsWith('/browser-presets')
        ? ['/api-providers', 'Models & Providers', Shield] as const
        : location.pathname.startsWith('/help')
          ? ['/settings', 'Settings', Settings] as const
          : location.pathname.startsWith('/profiles')
            ? ['/profiles', 'Profiles', Settings] as const
            : location.pathname.startsWith('/chat')
              ? ['/chat', 'Chat', MessageSquare] as const
              : undefined)
  useEffect(() => {
    document.documentElement.dataset.theme = theme
    persist('aegis-theme', theme)
  }, [theme])
  useEffect(() => {
    setMobile(false)

  }, [location.pathname])
  useEffect(() => {
    if (!mobile) {
      if (wasOpen.current) mobileToggle.current?.focus()
      wasOpen.current = false
      return
    }
    wasOpen.current = true
    mobileClose.current?.focus()
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setMobile(false)
      if (event.key !== 'Tab') return
      const items = sidebar.current?.querySelectorAll<HTMLElement>('a, button')
      if (!items?.length) return
      const first = items[0]
      const last = items[items.length - 1]
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault(); last.focus()
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault(); first.focus()
      }
    }
    const breakpoint = window.matchMedia('(max-width: 760px)')
    const handleResize = (event: MediaQueryListEvent) => { if (!event.matches) setMobile(false) }
    window.addEventListener('keydown', handleKey)
    breakpoint.addEventListener('change', handleResize)
    return () => {
      window.removeEventListener('keydown', handleKey)
      breakpoint.removeEventListener('change', handleResize)
    }
  }, [mobile])

  return <div className={'app-shell' + (collapsed ? ' collapsed' : '') + (mobile ? ' mobile-open' : '')}>
    <a className="skip" href="#main">Skip to main content</a>
    <aside className="sidebar" id="sidebar" ref={sidebar}>
      <div className="brand"><Link to="/" className="brand-link" aria-label="AEGIS overview">
        <span className="brand-icon"><Shield size={21} strokeWidth={2.3} /></span>
        <span className="brand-copy"><strong>AEGIS</strong></span></Link>
        <button ref={mobileClose} className="icon only-mobile" type="button" aria-label="Close navigation" onClick={() => setMobile(false)}><X size={20} /></button>
      </div>
      <nav aria-label="Main navigation">
        {navGroups.map(group => <div className="nav-group" key={group.title}><p>{group.title}</p>
          {group.items.map(([path, title, Icon]) => <NavLink to={path} key={path} end={path === '/'} title={title}>
            <Icon size={18} strokeWidth={1.8} aria-hidden="true" /><span>{title}</span></NavLink>)}</div>)}
      </nav>
      <div className="sidebar-footer"><span>@2026</span></div>
    </aside>
    {mobile && <button className="scrim" aria-label="Dismiss navigation" tabIndex={-1} onClick={() => setMobile(false)} />}
    <div className="workspace" inert={mobile}>
      <div className="topbar">
        <button className="icon desktop-toggle" type="button" aria-label={collapsed ? 'Expand navigation' : 'Collapse navigation'}
          aria-controls="sidebar" aria-expanded={!collapsed} onClick={() => {
            setCollapsed(!collapsed); persist('aegis-sidebar', collapsed ? 'expanded' : 'collapsed')
          }}><PanelLeftClose size={19} /></button>
        <button ref={mobileToggle} className="icon only-mobile" type="button" aria-label="Open navigation" aria-controls="sidebar"
          aria-expanded={mobile} onClick={() => setMobile(!mobile)}><Menu size={21} /></button>
        <nav aria-label="Breadcrumb" className="breadcrumbs"><Link to="/">Workspace</Link><ChevronRight size={13} />
          <span aria-current="page">{parent?.[1] || 'Page unavailable'}</span></nav>
        <div className="top-actions">
          <ViewModeToggle />
          <button
            type="button"
            className={'button compact' + (operatorToken ? ' selected-button' : '')}
            onClick={() => {
              setTokenInput(operatorToken)
              setAuthDialogOpen(!authDialogOpen)
            }}
            aria-label="Operator Auth"
          >
            <KeyRound size={15} aria-hidden="true" />
            <span>{operatorToken ? 'Operator Auth · Ready' : 'Operator Auth · Not set'}</span>
          </button>
          <span role="status" className={'api-badge' + badgeState}><i />{
            status.isPaused ? 'Waiting for connectivity' : status.isFetching ? 'Checking local API' :
              status.isError ? 'API unavailable' : status.isPending ? 'Connecting' :
              degraded ? 'Limited workspace data' :
                status.data?.mode === 'demo' ? 'Demo workspace' : 'Local API online'}</span>
          <button className="icon theme" type="button" title="Switch theme" aria-label={theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
            onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}>{theme === 'dark' ? <Sun size={19} /> : <Moon size={19} />}</button>
          <Link className="icon help-shortcut" to="/help" aria-label="Workbench help" title="Workbench help"><CircleHelp size={19} /></Link>
        </div>
      </div>
      {authDialogOpen && (
        <div className="panel operator-auth-panel" role="region" aria-label="Operator token setup">
          <form className="button-row" onSubmit={event => {
            event.preventDefault()
            setOperatorToken(tokenInput.trim())
            setAuthDialogOpen(false)
          }}>
            <label style={{ flex: '1 1 260px' }}>
              Workbench Operator Token (stored in sessionStorage for this tab)
              <input
                autoFocus
                type="password"
                autoComplete="off"
                spellCheck={false}
                value={tokenInput}
                placeholder="Enter --operator-auth token"
                onChange={event => setTokenInput(event.target.value)}
              />
            </label>
            <button type="submit" className="button primary">Save for session</button>
            {operatorToken && (
              <button type="button" className="button" onClick={() => {
                setOperatorToken('')
                setTokenInput('')
                setAuthDialogOpen(false)
              }}>Clear</button>
            )}
            <button type="button" className="button" onClick={() => setAuthDialogOpen(false)}>Close</button>
          </form>
        </div>
      )}
      <main id="main" tabIndex={-1}><ChatScope key={operatorToken} token={operatorToken} openAuth={() => {
        setTokenInput(operatorToken)
        setAuthDialogOpen(true)
      }}><Outlet context={{ workspace: status.data, theme, setTheme }} /></ChatScope><ScrollRestoration /></main>
    </div>
  </div>
}

const router = createBrowserRouter(createRoutesFromElements(
  <Route element={<Shell />}>
    <Route index element={<OverviewPage />} />
    <Route path="conversations/:id?" element={<Navigate to="/runs" replace />} />
    <Route path="configuration" element={<ModelsAndProvidersPage initialTab="configuration" />} />
    <Route path="models" element={<ModelsAndProvidersPage initialTab="models" />} />
    <Route path="api-providers" element={<ModelsAndProvidersPage initialTab="providers" />} />
    <Route path="browser-presets" element={<ModelsAndProvidersPage initialTab="browser-presets" />} />
    <Route path="chat/:sid?" element={<ChatPage />} />
    <Route path="runs" element={<RunHistory />} />
    <Route path="campaigns" element={<CampaignsPage />} />
    <Route path="campaigns/:campaignId" element={<CampaignDetailPage />} />
    <Route path="experiments/:id?" element={<Navigate to="/runs" replace />} />
    <Route path="runs/:key" element={<RunPageDetail />} />
    <Route path="evidence/:key?" element={<Inspection view="evidence" />} />
    <Route path="coverage/:key?" element={<Inspection view="coverage" />} />
    <Route path="analytics/:key?" element={<Inspection view="analytics" />} />
    <Route path="reports/:key?" element={<Navigate to="/runs" replace />} />
    <Route path="research" element={<Navigate to="/" replace />} />
    <Route path="hydra" element={<Navigate to="/runs" replace />} />
    <Route path="profiles" element={<ProfilesPage />} />
    <Route path="settings" element={<SettingsAndHelpPage initialTab="settings" />} />
    <Route path="help" element={<SettingsAndHelpPage initialTab="help" />} />
    <Route path="*" element={<Empty title="Page unavailable"><Link to="/">Return to overview</Link></Empty>} />
  </Route>
))
const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 25_000 } } })

createRoot(document.getElementById('root')!).render(
  <QueryClientProvider client={queryClient}>
    <ViewModeProvider>
      <RouterProvider router={router} />
    </ViewModeProvider>
  </QueryClientProvider>
)
