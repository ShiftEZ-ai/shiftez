import { StrictMode, useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClientProvider } from '@tanstack/react-query'
import { queryClient } from './core/query/client'
import { DirectionProvider } from './core/i18n/index'
import { bootstrapSession, type Session, usePhoneViewport } from './core/auth/session'
import { configureApi, clearSession } from './core/api/client'
import { startLive, stopLive } from './core/live/events'
import { AppShell } from './shell/AppShell'
import { RouterProvider } from './routes/RouterProvider'
import { Button, Dialog, Popover, Menu, Tooltip, Combobox, Select } from './ui/primitives'
import './styles/app.css'
function CspSpike() { const [dialog, setDialog] = useState(false); return <div data-testid="csp-spike"><Button onClick={() => setDialog(true)}>Dialog</Button><Dialog open={dialog} onOpenChange={setDialog} title="Dialog"><Button onClick={() => setDialog(false)}>Close</Button></Dialog><Popover label="Popover">Popover content</Popover><Menu label="Menu" items={[{ label: 'Item' }]} /><Tooltip label="Tip"><Button>Tooltip</Button></Tooltip><label><span>Combobox</span><Combobox ariaLabel="Combobox" options={[{ value: 'a', label: 'Alpha' }]} /></label><label><span>Select</span><Select ariaLabel="Select" options={[{ value: 'a', label: 'Alpha' }]} /></label></div> }
function Runtime() { const [session, setSession] = useState<Session>(); const phone = usePhoneViewport(session?.billingOnly); useEffect(() => { configureApi({ onScopeReset: stopLive }); let mounted = true; void bootstrapSession().then(value => { if (mounted) { value.phone = phone; setSession(value); startLive({ orgId: value.orgId, deptId: value.deptId }) } }).catch(() => { if (mounted) setSession(undefined) }); return () => { mounted = false; stopLive(); clearSession() } }, [])
  return <AppShell session={session}><RouterProvider session={session} /></AppShell>
}
const root = createRoot(document.getElementById('root')!)
root.render(<StrictMode><QueryClientProvider client={queryClient}><DirectionProvider>{location.search.includes('csp-spike') ? <CspSpike /> : <Runtime />}</DirectionProvider></QueryClientProvider></StrictMode>)
