import { useState } from 'react'
import { Bdi, Button } from '../../../ui/primitives'
import type { SchedulePerson, ScheduleSession } from '../model'

export type MoveSwapMode = 'move' | 'swap'

/** Keyboard and pointer equivalents use the same move/swap activation path. */
export function MoveSwapInteraction({ person, sessions, onMove, onSwap }: {
  person: SchedulePerson
  sessions: readonly ScheduleSession[]
  onMove?: (session: ScheduleSession) => void
  onSwap?: (session: ScheduleSession) => void
}) {
  const [mode, setMode] = useState<MoveSwapMode>('move')
  const [dragging, setDragging] = useState(false)
  const activate = (session: ScheduleSession) => mode === 'move' ? onMove?.(session) : onSwap?.(session)
  return <div className="rounded-control border border-line bg-subtle px-2 py-1" draggable onDragStart={() => setDragging(true)} onDragEnd={() => setDragging(false)} aria-grabbed={dragging}>
    <div className="flex items-center gap-2"><Bdi>{person.displayName}</Bdi><Button variant={mode === 'move' ? 'secondary' : 'ghost'} aria-pressed={mode === 'move'} onClick={() => setMode('move')}>Move</Button><Button variant={mode === 'swap' ? 'secondary' : 'ghost'} aria-pressed={mode === 'swap'} onClick={() => setMode('swap')}>Swap</Button></div>
    <div className="mt-1 flex flex-wrap gap-1" role="list" aria-label={`${mode} targets`}>
      {sessions.map(session => <button key={session.id} type="button" role="listitem" className="v2-button" onDragOver={event => event.preventDefault()} onDrop={() => activate(session)} onClick={() => activate(session)} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); activate(session) } }}>{session.dutyName}</button>)}
    </div>
  </div>
}
