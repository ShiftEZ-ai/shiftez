import { useEffect, useMemo, useState } from 'react'
import { DesktopNotice, Bdi, Legend } from '../../ui/clinical'
import { Button, Input, Select, StatusBadge, Tabs } from '../../ui/primitives'
import { ExcelImport } from '../../ui/shared/ExcelImport'
import { readProgrammes, readRotationBoard } from './api'
import type { BoardData, Programme } from './types'

function errorMessage(error: unknown, fallback: string) {
  if (error instanceof DOMException && error.name === 'AbortError') return ''
  return error instanceof Error ? error.message : fallback
}

export const PROGRAMME_TABS = [
  ['programmes', 'Programmes'],
  ['memberships', 'Memberships'],
  ['attachments', 'Attachments / Mentorships'],
  ['cohorts', 'Cohorts'],
  ['rotation-types', 'Rotation types'],
  ['rotations', 'Rotations'],
  ['academic-calendar', 'Academic calendar'],
  ['rotation-templates', 'Rotation templates'],
] as const

export type ProgrammeTab = typeof PROGRAMME_TABS[number][0]

export function RotationBoard({ data: initial, programmes = [] }: { data?: BoardData; programmes?: Programme[] }) {
  const [data, setData] = useState(initial)
  const [month, setMonth] = useState(() => new Date().toISOString().slice(0, 7))
  const [selected, setSelected] = useState<{ row: string; block: string } | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    if (initial) return
    const controller = new AbortController()
    const [year, monthNumber] = month.split('-').map(Number)
    const start = `${month}-01`
    const end = new Date(Date.UTC(year, monthNumber, 1)).toISOString().slice(0, 10)
    void readRotationBoard(start, end, controller.signal)
      .then(setData)
      .catch(reason => setError(errorMessage(reason, 'Unable to load the rotation board.')))
    return () => controller.abort()
  }, [initial, month])

  const areas = useMemo(() => [...new Set(programmes.map(programme => programme.name))], [programmes])

  if (!data) {
    return (
      <section aria-label="Rotation board" className="mt-4 rounded-panel border border-line p-6 text-muted">
        {error ? <p role="alert" className="text-sm text-err">{error}</p> : 'Loading rotation board…'}
      </section>
    )
  }

  return (
    <section aria-labelledby="rotation-board-title" className="mt-8 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 id="rotation-board-title" className="text-lg font-semibold">Rotation board</h2>
          <p className="text-sm text-muted">Cohort or person × block planning grid</p>
        </div>
        <div className="flex items-center gap-2">
          <Input aria-label="Board month" type="month" value={month} onChange={event => setMonth(event.target.value)} />
          <Button onClick={() => undefined}>Template planning</Button>
        </div>
      </div>
      {error ? <p role="alert" className="text-sm text-err">{error}</p> : null}
      <Legend items={areas.map((label, index) => ({ label, color: `duty-${['teal', 'sky', 'indigo', 'violet', 'pink'][index % 5]}` }))} />
      <div className="overflow-auto rounded-panel border border-line">
        <table className="w-full min-w-max border-collapse text-left text-sm">
          <thead>
            <tr>
              <th className="sticky left-0 border-b border-line bg-surface px-3 py-2">Cohort / person</th>
              {data.blocks.map(block => (
                <th key={block.id} className="border-b border-line px-3 py-2"><Bdi>{block.label}</Bdi></th>
              ))}
            </tr>
          </thead>
          <tbody>
            {data.rows.map(row => (
              <tr key={row.id} className="focus-within:bg-subtle hover:bg-subtle">
                <th scope="row" className="sticky left-0 border-b border-line bg-surface px-3 py-3 text-left">
                  <Bdi>{row.label}</Bdi>
                </th>
                {data.blocks.map(block => {
                  const cell = row.cells[block.id]
                  const isSelected = selected?.row === row.id && selected.block === block.id
                  return (
                    <td key={block.id} className="border-b border-line px-2 py-2">
                      <button
                        type="button"
                        className={`min-h-11 min-w-28 rounded-control border px-2 text-left ${cell?.conflict ? 'border-err bg-err-soft' : 'border-line bg-subtle'} ${isSelected ? 'ring-2 ring-accent' : ''}`}
                        aria-label={`${row.label}, ${block.label}`}
                        aria-pressed={isSelected}
                        onClick={() => setSelected({ row: row.id, block: block.id })}
                        onKeyDown={event => {
                          if (event.key === 'ArrowRight') {
                            (event.currentTarget.parentElement?.nextElementSibling?.querySelector('button') as HTMLElement | null)?.focus()
                          }
                          if (event.key === 'ArrowLeft') {
                            (event.currentTarget.parentElement?.previousElementSibling?.querySelector('button') as HTMLElement | null)?.focus()
                          }
                        }}
                      >
                        {cell ? (
                          <>
                            <Bdi>{cell.label}</Bdi>
                            {cell.conflict ? <StatusBadge status="err">Conflict</StatusBadge> : null}
                          </>
                        ) : (
                          <span className="text-muted">Open</span>
                        )}
                      </button>
                    </td>
                  )
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {selected ? (
        <div className="flex flex-wrap items-center gap-2" role="status">
          <span>Cell selected for planning.</span>
          <Button onClick={() => undefined}>Review conflicts</Button>
          <Button onClick={() => setSelected(null)}>Clear</Button>
        </div>
      ) : null}
    </section>
  )
}

export function ProgrammesPage({ programmes: initial = [] }: { programmes?: Programme[] }) {
  const [programmes, setProgrammes] = useState(initial)
  const [tab, setTab] = useState<ProgrammeTab>('programmes')
  const [error, setError] = useState('')

  useEffect(() => {
    if (initial.length) return
    const controller = new AbortController()
    void readProgrammes(controller.signal)
      .then(setProgrammes)
      .catch(reason => setError(errorMessage(reason, 'Unable to load programmes.')))
    return () => controller.abort()
  }, [initial.length])

  const content = tab === 'programmes' ? (
    <div className="overflow-auto rounded-panel border border-line">
      <table className="w-full border-collapse text-left text-sm">
        <thead>
          <tr>
            <th className="border-b border-line px-3 py-2">Programme</th>
            <th className="border-b border-line px-3 py-2">Cohorts</th>
            <th className="border-b border-line px-3 py-2">Rotations</th>
            <th className="border-b border-line px-3 py-2">Status</th>
          </tr>
        </thead>
        <tbody>
          {programmes.map(programme => (
            <tr key={programme.id}>
              <td className="border-b border-line px-3 py-3"><Bdi>{programme.name}</Bdi></td>
              <td className="border-b border-line px-3 py-3">{programme.cohort_count ?? 0}</td>
              <td className="border-b border-line px-3 py-3">{programme.rotation_count ?? 0}</td>
              <td className="border-b border-line px-3 py-3">
                <StatusBadge status={programme.status === 'active' ? 'ok' : 'neutral'}>
                  {programme.status ?? 'Draft'}
                </StatusBadge>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  ) : (
    <div className="rounded-panel border border-line p-6 text-muted">
      {PROGRAMME_TABS.find(([value]) => value === tab)?.[1]} records are available through the same programme catalogue.
    </div>
  )

  const tabs = PROGRAMME_TABS.map(([value, label]) => ({ value, label, content: value === tab ? content : null }))

  return (
    <>
      <DesktopNotice>Programmes and rotation planning are available on a larger screen.</DesktopNotice>
      <section aria-labelledby="programmes-title" className="mt-6">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h1 id="programmes-title" className="text-xl font-semibold">Programmes</h1>
          <ExcelImport area="rotations" />
        </div>
        {error ? <p role="alert" className="mt-2 text-sm text-err">{error}</p> : null}
        <div className="mt-4">
          <Tabs tabs={tabs} value={tab} onValueChange={value => setTab(value as ProgrammeTab)} />
        </div>
      </section>
      <RotationBoard programmes={programmes} />
    </>
  )
}
