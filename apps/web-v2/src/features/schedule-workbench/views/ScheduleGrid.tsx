import { useMemo, useState, type ComponentProps } from 'react'
import { Bdi, Legend, StatusBadge } from '../../../ui/primitives'
import type { SavedScheduleView } from '../model'
import { projectDimensions, type ScheduleSnapshot, type ScheduleViewId } from '../model'

export const VIEW_LABELS: Record<ScheduleViewId, string> = { week: 'Week', day: 'Day', month: 'Month', year: 'Year', people: 'People × days', coverage: 'Coverage', list: 'List' }

export function ViewTabs({ active, onChange, saved = [] }: { active: ScheduleViewId; onChange: (view: ScheduleViewId) => void; saved?: readonly SavedScheduleView[] }) {
  return <div className="space-y-2"><div role="tablist" aria-label="Schedule layouts" className="flex flex-wrap gap-1 border-b border-line">{(Object.keys(VIEW_LABELS) as ScheduleViewId[]).map(view => <button key={view} type="button" role="tab" aria-selected={view === active} tabIndex={view === active ? 0 : -1} className="rounded-control px-3 py-2 text-sm hover:bg-subtle" onClick={() => onChange(view)} onKeyDown={event => { const tabs = Object.keys(VIEW_LABELS) as ScheduleViewId[]; const index = tabs.indexOf(view); const next = event.key === 'ArrowRight' ? tabs[(index + 1) % tabs.length] : event.key === 'ArrowLeft' ? tabs[(index - 1 + tabs.length) % tabs.length] : undefined; if (next) { event.preventDefault(); onChange(next); document.getElementById(`schedule-tab-${next}`)?.focus() } }} id={`schedule-tab-${view}`}>{VIEW_LABELS[view]}</button>)}</div>{saved.length ? <div className="flex flex-wrap gap-1" aria-label="Saved schedule views">{saved.map(item => <button key={item.id} type="button" className="v2-button" onClick={() => onChange(item.view)}>{item.name}</button>)}</div> : null}</div>
}

export function ScheduleGrid({ snapshot, view, onSelect }: { snapshot: ScheduleSnapshot; view: ScheduleViewId; onSelect?: (sessionId: string) => void }) {
  const [focus, setFocus] = useState(0)
  const projection = useMemo(() => projectDimensions({ people: snapshot.people, sessions: snapshot.sessions, assignments: snapshot.assignments, rowBy: view === 'people' ? 'person' : 'day', columnBy: view === 'list' ? 'duty' : 'day', colorBy: 'duty', query: '' }), [snapshot, view])
  const sessions = useMemo(() => snapshot.sessions.filter(session => projection.filtered.includes(view === 'people' ? (snapshot.assignments.find(item => item.sessionId === session.id)?.personId ?? '') : session.day)), [projection.filtered, snapshot.assignments, snapshot.sessions, view])
  const moveFocus = (index: number) => setFocus(Math.max(0, Math.min(sessions.length - 1, index)))
  const focusCell = (index: number) => { moveFocus(index); document.getElementById(`session-${sessions[index]?.id}`)?.focus() }
  return <div className="mt-3 overflow-auto rounded-panel border border-line bg-surface"><div className="flex items-center justify-between border-b border-line p-3"><div><h2 className="font-semibold">{VIEW_LABELS[view]}</h2><p className="text-xs text-muted">{sessions.length} sessions · keyboard grid</p></div><StatusBadge status={snapshot.status === 'published' ? 'ok' : 'warn'}>{snapshot.status === 'published' ? 'Published' : 'Draft'}</StatusBadge></div><div className="p-3"><Legend items={[...projection.colors.entries()].slice(0, 6).map(([label, color]) => ({ label, color: `schedule-hue-${color}` }))} /><div role="grid" aria-label={`${VIEW_LABELS[view]} schedule`} className="mt-3 grid gap-1">{sessions.map((session, index) => <button key={session.id} id={`session-${session.id}`} type="button" role="gridcell" aria-rowindex={index + 1} tabIndex={index === focus ? 0 : -1} className="rounded-control border border-line p-3 text-left hover:bg-subtle focus:outline-none" onFocus={() => setFocus(index)} onClick={() => onSelect?.(session.id)} onKeyDown={event => { if (event.key === 'ArrowDown' || event.key === 'ArrowRight') { event.preventDefault(); focusCell(index + 1) } else if (event.key === 'ArrowUp' || event.key === 'ArrowLeft') { event.preventDefault(); focusCell(index - 1) } else if (event.key === 'Home') { event.preventDefault(); focusCell(0) } else if (event.key === 'End') { event.preventDefault(); focusCell(sessions.length - 1) } }}>{<span className="font-medium"><Bdi>{session.dutyName}</Bdi></span>}<span className="ml-2 text-xs text-muted"><Bdi>{session.day}</Bdi> · {session.startsAt.slice(11, 16)}–{session.endsAt.slice(11, 16)} · {session.assignmentIds.length}/{session.required}</span></button>)}</div></div></div>
}

type GridProps = Omit<ComponentProps<typeof ScheduleGrid>, 'view'>
export const WeekView = (props: GridProps) => <ScheduleGrid {...props} view="week" />
export const DayView = (props: GridProps) => <ScheduleGrid {...props} view="day" />
export const MonthView = (props: GridProps) => <ScheduleGrid {...props} view="month" />
export const YearView = (props: GridProps) => <ScheduleGrid {...props} view="year" />
export const PeopleView = (props: GridProps) => <ScheduleGrid {...props} view="people" />
export const CoverageView = (props: GridProps) => <ScheduleGrid {...props} view="coverage" />
export const ListView = (props: GridProps) => <ScheduleGrid {...props} view="list" />
