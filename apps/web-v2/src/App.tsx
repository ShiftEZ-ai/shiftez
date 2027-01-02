import { StrictMode, useEffect, useState } from 'react'
import { QueryClientProvider } from '@tanstack/react-query'
import { queryClient } from './core/query/client'
import { DirectionProvider } from './core/i18n/index'
import { bootstrapSession, SessionProvider, type Session, usePhoneViewport } from './core/auth/session'
import { clearSession, configureApi } from './core/api/client'
import { startLive, stopLive } from './core/live/events'
import { RouterProvider } from './routes/RouterProvider'
import { routePath } from './routes/manifest'
import { PublicFlow } from './features/auth-home-inbox'
import { AppShell } from './shell/AppShell'
import { DetailsHost } from './ui/shared/DetailsHost'
import { ToastTray } from './ui/primitives/ToastTray'
import { Button, Combobox, Dialog, Menu, Popover, Select, Tooltip } from './ui/primitives'
import './styles/app.css'

function CspSpike() {
  const [dialog, setDialog] = useState(false)
  return <div data-testid="csp-spike"><Button onClick={() => setDialog(true)}>Dialog</Button><Dialog open={dialog} onOpenChange={setDialog} title="Dialog"><Button onClick={() => setDialog(false)}>Close</Button></Dialog><Popover label="Popover">Popover content</Popover><Menu label="Menu" items={[{ label: 'Item' }]} /><Tooltip label="Tip"><Button>Tooltip</Button></Tooltip><label><span>Combobox</span><Combobox ariaLabel="Combobox" options={[{ value: 'a', label: 'Alpha' }]} /></label><label><span>Select</span><Select ariaLabel="Select" options={[{ value: 'a', label: 'Alpha' }]} /></label></div>
}

function isPublicRoute(path: string) {
  return path.startsWith('/auth/') || path.startsWith('/invite/') || path.startsWith('/reset/') || path.startsWith('/n/') || path === '/agent-consent'
}

function Runtime() {
  const [session, setSession] = useState<Session>()
  const [status, setStatus] = useState<'loading' | 'authenticated' | 'unauthenticated'>('loading')
  const phone = usePhoneViewport()
  const route = routePath()
  useEffect(() => {
    configureApi({ onScopeReset: stopLive })
    let mounted = true
    void bootstrapSession().then(value => {
      if (!mounted) return
      setSession(value)
      setStatus('authenticated')
      if (!value.billingOnly) startLive({ orgId: value.orgId, deptId: value.deptId })
    }).catch(() => {
      if (mounted) {
        setSession(undefined)
        setStatus('unauthenticated')
      }
    })
    return () => { mounted = false; stopLive(); clearSession() }
  }, [])
  const viewSession = session ? { ...session, phone } : undefined
  return <SessionProvider value={viewSession} status={status}>
    {status === 'loading' ? <p role="status" className="p-4">Loading…</p> : status === 'unauthenticated' || (!session?.billingOnly && isPublicRoute(route)) ? <PublicFlow route={route} /> : <AppShell session={viewSession}><DetailsHost><RouterProvider session={viewSession} /></DetailsHost><ToastTray /></AppShell>}
  </SessionProvider>
}

export function App() {
  const cspSpike = typeof location !== 'undefined' && location.search.includes('csp-spike')
  return <StrictMode><QueryClientProvider client={queryClient}><DirectionProvider>{cspSpike ? <CspSpike /> : <Runtime />}</DirectionProvider></QueryClientProvider></StrictMode>
}

export default App
