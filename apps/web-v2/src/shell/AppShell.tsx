import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { Command, Menu as MenuIcon, PanelLeft, RotateCcw } from 'lucide-react'
import { Button, Dialog } from '../ui/primitives'
import { can, signOut, switchUiPreference, type Session } from '../core/auth/session'
import type { Capability } from '../contracts/types'
import { resolveRoute } from '../routes/manifest'
import { navigate } from '../routes/RouterProvider'
import { pushToast } from '../core/ui/toast'

type NavItem = { label: string; path: string; capability?: Capability; phone?: boolean }
const navigation: readonly NavItem[] = [
  { label: 'Home', path: '/home', phone: true },
  { label: 'Schedule', path: '/schedule', phone: true },
  { label: 'Requests', path: '/requests', phone: true },
  { label: 'People', path: '/people', phone: true },
  { label: 'Programmes', path: '/programmes', capability: 'catalogue.programmes' },
  { label: 'Rules', path: '/rules', capability: 'rules.read' },
  { label: 'Insights', path: '/insights', capability: 'planning.read' },
  { label: 'Configuration', path: '/configuration', capability: 'catalogue.read' },
  { label: 'People & roles', path: '/access/people' },
  { label: 'Access', path: '/access', capability: 'access.system_roles' },
  { label: 'System', path: '/system', capability: 'system.operations' },
  { label: 'Inbox', path: '/inbox', phone: true },
  { label: "What's new", path: '/releases', phone: true },
  { label: 'Plan & billing', path: '/configuration/billing', capability: 'billing.manage', phone: true },
]

export function SupportBar({ session }: { session?: { supportMode?: boolean } }) {
  return session?.supportMode ? <div className="border-b border-line bg-subtle px-4 py-1 text-xs text-muted">Support mode is read-only</div> : null
}

export function AppShell({ children, session }: { children?: ReactNode; session?: Session } = {}) {
  const [collapsed, setCollapsed] = useState(false)
  const [palette, setPalette] = useState(false)
  const [phoneNav, setPhoneNav] = useState(false)
  const [account, setAccount] = useState(false)
  const [query, setQuery] = useState('')
  const isPhone = Boolean(session?.phone)
  const available = useMemo(() => navigation.filter(item => item.path === '/access/people'
    ? !resolveRoute(item.path, { phone: isPhone, capabilities: session?.capabilities }).refusal
    : !item.capability || can(session, item.capability)), [session])
  const visible = useMemo(() => {
    const items = isPhone ? available.filter(item => item.phone || (session?.billingOnly && item.path === '/configuration/billing')) : available
    const normalized = query.trim().toLowerCase()
    return normalized ? items.filter(item => item.label.toLowerCase().includes(normalized) || item.path.includes(normalized)) : items
  }, [available, isPhone, query, session?.billingOnly])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        setPalette(value => !value)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [])

  const switchClassic = async () => {
    try {
      await switchUiPreference('v1')
      window.location.assign('/')
    } catch {
      pushToast('Could not switch to classic UI')
    }
  }
  const logout = async () => {
    try {
      await signOut()
      window.location.hash = '#/auth/sign-in'
      window.location.reload()
    } catch {
      pushToast('Could not sign out')
    }
  }
  const jump = (path: string) => {
    setPalette(false)
    setQuery('')
    navigate(path)
  }
  const links = (items: readonly NavItem[], close = false) => items.map(item => (
    <a
      key={item.path}
      className="flex min-h-11 items-center rounded-control px-3 py-2 hover:bg-subtle"
      href={`#${item.path}`}
      onClick={() => close && setPhoneNav(false)}
      title={collapsed ? item.label : undefined}
    >
      <span className={collapsed ? 'sr-only' : ''}>{item.label}</span>
    </a>
  ))

  return <div className="min-h-screen bg-bg text-ink">
    <SupportBar session={session} />
    <div className="flex">
      <aside className={`${collapsed ? 'w-16' : 'v2-rail-wide'} hidden v2-shell-rail shrink-0 border-r border-line bg-surface transition-all md:block`}>
        <div className="flex h-14 items-center justify-between border-b border-line px-3">
          <span className={collapsed ? 'sr-only' : ''}>ShiftEZ</span>
          <Button variant="ghost" aria-label="Toggle navigation" onClick={() => setCollapsed(value => !value)}><PanelLeft size={18} /></Button>
        </div>
        <nav className="space-y-1 p-2" aria-label="Primary">{links(available)}</nav>
      </aside>
      <main className="min-w-0 flex-1">
        <header className="flex h-14 items-center justify-between border-b border-line bg-surface px-4">
          <Button variant="ghost" className="md:hidden min-h-11" aria-label="Open navigation" onClick={() => setPhoneNav(true)}><MenuIcon size={20} /></Button>
          <div className="text-sm font-medium">ShiftEZ v2</div>
          <div className="flex items-center gap-2">
            <Button variant="secondary" className="min-h-11" onClick={() => setPalette(true)}><Command size={15} /> <span className="hidden sm:inline">Command palette</span></Button>
            <div className="relative"><Button className="min-h-11" aria-expanded={account} onClick={() => setAccount(value => !value)}>Account</Button>{account ? <div className="absolute right-0 z-20 mt-1 grid min-w-48 gap-1 rounded-control border border-line bg-surface p-1 shadow-md" role="menu"> <button type="button" role="menuitem" className="min-h-11 rounded-control px-3 text-left hover:bg-subtle" onClick={() => { setAccount(false); void switchClassic() }}>Switch to classic UI</button><button type="button" role="menuitem" className="min-h-11 rounded-control px-3 text-left hover:bg-subtle" onClick={() => { setAccount(false); void logout() }}>Sign out</button></div> : null}</div>
          </div>
        </header>
        <section className="p-4">{children ?? <div className="rounded-panel border border-line bg-surface p-6"><h1 className="text-xl font-semibold">Schedule</h1><p className="mt-2 text-muted">Your schedule will appear here.</p></div>}</section>
        <footer className="border-t border-line px-4 py-2 text-xs text-muted">All systems operational</footer>
      </main>
    </div>
    {phoneNav ? <div className="fixed inset-0 z-50 bg-bg/60 md:hidden" role="dialog" aria-label="Navigation"><div className="h-full w-72 bg-surface p-4"><Button className="min-h-11" onClick={() => setPhoneNav(false)}>Close</Button><nav className="mt-4 space-y-1" aria-label="Mobile primary">{links(available.filter(item => item.phone || (session?.billingOnly && item.path === '/configuration/billing')), true)}</nav></div></div> : null}
    <Dialog open={palette} onOpenChange={setPalette} title="Command palette">
      <input autoFocus value={query} onChange={event => setQuery(event.target.value)} className="mt-3 h-11 w-full rounded-control border border-line bg-bg px-3" placeholder="Search routes" aria-label="Search routes" />
      <div className="mt-3 grid gap-1" role="listbox" aria-label="Available routes">
        {visible.map(item => <button key={item.path} type="button" className="min-h-11 rounded-control px-3 text-left hover:bg-subtle" onClick={() => jump(item.path)}>{item.label}<span className="ml-2 text-muted">{item.path}</span></button>)}
        {!visible.length ? <p className="p-3 text-sm text-muted">No available routes</p> : null}
      </div>
      <Button className="mt-3 min-h-11" onClick={() => void switchClassic()}><RotateCcw size={15} /> Switch back to classic UI</Button>
    </Dialog>
  </div>
}
