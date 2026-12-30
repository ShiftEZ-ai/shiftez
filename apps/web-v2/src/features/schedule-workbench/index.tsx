import { useMemo, useState } from 'react'
import { Button, StatusBadge } from '../../ui/primitives'
import { createViewStore, selectView, type ScheduleSnapshot, type ScheduleViewId } from './model'
import { ViewTabs, ScheduleGrid } from './views'
import { FreshnessBadge, IssueList, DraftActions, SolverReceipt } from './workflows'
import { PeopleBench, PublishedAmendments, SessionPanelHost } from './interactions'

const DEMO_SNAPSHOT: ScheduleSnapshot = {
  revision: 1, status: 'published', findingsNow: 0, coverageNow: 100,
  people: [{ id: 'p-1', displayName: 'Alex Morgan', rankId: 'r-1', rankName: 'Supervisor', supervisorId: null }, { id: 'p-2', displayName: 'Sam Lee', rankId: 'r-2', rankName: 'Clinician', supervisorId: 'p-1' }],
  sessions: [{ id: 's-1', startsAt: '2026-12-30T08:00:00Z', endsAt: '2026-12-30T16:00:00Z', day: '2026-12-30', dutyId: 'd-1', dutyName: 'Morning clinic', areaId: 'a-1', areaName: 'Clinic', required: 2, assignmentIds: ['a-1', 'a-2'], status: 'filled' }],
  assignments: [{ id: 'a-1', sessionId: 's-1', personId: 'p-1', role: 'lead' }, { id: 'a-2', sessionId: 's-1', personId: 'p-2', role: 'member' }],
  issues: [],
}

function phoneViewport() { return typeof window !== 'undefined' && window.innerWidth <= 720 }

export default function ScheduleWorkbench() {
  const [store, setStore] = useState(() => createViewStore())
  const [selected, setSelected] = useState<string>()
  const [solverStatus, setSolverStatus] = useState<'OPTIMAL' | 'FEASIBLE' | 'INFEASIBLE' | 'UNKNOWN'>()
  const snapshot = useMemo(() => DEMO_SNAPSHOT, [])
  const query = typeof window === 'undefined' ? new URLSearchParams() : new URLSearchParams(window.location.search)
  const phone = phoneViewport()
  const approval = query.get('approve')
  const rota = query.get('rota')
  const setView = (view: ScheduleViewId) => setStore(current => selectView(current, view))
  const phoneView = store.active === 'week' || store.active === 'day' ? store.active : 'week'
  return <SessionPanelHost sessions={snapshot.sessions}><section aria-labelledby="v2-schedule-title" className="space-y-3"><div className="flex flex-wrap items-start justify-between gap-3"><div><h1 id="v2-schedule-title" className="text-xl font-semibold">Schedule workbench</h1><p className="text-sm text-muted">{phone ? 'Published schedule' : 'Plan, review, and publish a safe rota.'}</p></div><div className="flex items-center gap-2"><FreshnessBadge snapshot={snapshot} /><StatusBadge status={snapshot.status === 'published' ? 'ok' : 'warn'}>{snapshot.status === 'published' ? 'Published' : 'Draft'}</StatusBadge></div></div>
    {approval ? <div role="status" className="rounded-panel border border-line bg-surface p-3">Approval review for <bdi>{approval}</bdi></div> : null}{rota ? <div role="status" className="rounded-panel border border-line bg-surface p-3">Rota <bdi>{rota}</bdi></div> : null}
    {phone ? <div className="flex flex-wrap gap-2"><Button variant="secondary">Fix list</Button><Button variant="secondary">Replace</Button><Button variant="secondary">Mark absent</Button></div> : <><ViewTabs active={store.active} onChange={setView} saved={store.saved} /><div className="flex flex-wrap gap-2"><DraftActions onAction={action => { if (action === 'new') setStore(current => ({ ...current, dirty: true })) }} /><Button variant="secondary" onClick={() => setSolverStatus('FEASIBLE')}>Auto-schedule</Button><Button variant="secondary" onClick={() => window.print()}>Print / export</Button></div></>}
    <ScheduleGrid snapshot={snapshot} view={phone ? phoneView : store.active} onSelect={setSelected} />{selected ? <p role="status" className="text-sm text-muted">Selected session {selected}</p> : null}
    {!phone ? <><div className="grid gap-3 lg:grid-cols-2"><PeopleBench options={snapshot.people.map(person => ({ person, available: true }))} /><IssueList issues={snapshot.issues ?? []} /></div><PublishedAmendments amendments={[]} /></> : <IssueList issues={snapshot.issues ?? []} />}
    {solverStatus ? <SolverReceipt status={solverStatus} /> : null}</section></SessionPanelHost>
}
