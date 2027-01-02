import type { RotationBoard } from '../../contracts/types'
import type { BoardData, BoardRow } from './types'

const calendarDate = /^\d{4}-\d{2}-\d{2}$/
const dateLabel = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' })

function blockLabel(start: string, end: string) {
  const last = new Date(end)
  last.setUTCDate(last.getUTCDate() - 1)
  return dateLabel.formatRange(new Date(start), last)
}

function text(value: unknown) {
  return typeof value === 'string' ? value : ''
}

function rotationLabel(names: RotationBoard['names'], rotation: RotationBoard['rotations'][number]) {
  const type = text(names.rotation_types?.[text(rotation.rotation_type_id)])
  const services = Array.isArray(rotation.include_service_ids) && rotation.include_service_ids.length
    ? rotation.include_service_ids : [rotation.service_id]
  return type || services.map(id => text(names.services?.[text(id)])).filter(Boolean).join(', ') || 'Rotation'
}

export function boardGrid(board: RotationBoard, start: string, end: string): BoardData {
  const invalid = new Error('Unable to read the rotation board for this month.')
  if (board?.start !== start || board.end !== end || !Array.isArray(board.people)
    || !Array.isArray(board.rotations) || !Array.isArray(board.leave) || !board.names) throw invalid

  const rows = new Map<string, BoardRow>()
  for (const person of board.people) {
    const id = text(person.id)
    const label = text(person.display_name) || text(person.short_code)
    if (!id || !label || rows.has(id)) throw invalid
    rows.set(id, { id, label, cells: {} })
  }

  // Split only where visible content changes. Every span covers a whole block or none of it.
  const boundaries = new Set([start, end])
  const spans: { row: BoardRow; from: string; until: string; label: string; rotation: boolean; conflict: boolean }[] = []
  const conflicts = new Set(board.reference_leave_conflicts)
  for (const [kind, records] of [['rotation', board.rotations], ['leave', board.leave]] as const) {
    const rotation = kind === 'rotation'
    for (const record of records) {
      const row = rows.get(text(record.person_id))
      if (!row) continue
      const from = text(record.starts_on)
      const until = text(record.ends_on)
      if (!calendarDate.test(from) || !calendarDate.test(until) || from >= until) throw invalid
      if (from >= end || until <= start) continue
      if (from > start) boundaries.add(from)
      if (until < end) boundaries.add(until)
      const label = rotation ? rotationLabel(board.names, record)
        : (text(record.label) || 'Leave') + (record.stage === 'waiting' ? ' · waiting' : '')
      spans.push({ row, from, until, label, rotation, conflict: rotation && conflicts.has(text(record.id)) })
    }
  }
  const dates = [...boundaries].sort()
  const blocks = dates.slice(0, -1).map((id, index) => ({ id, label: blockLabel(id, dates[index + 1]) }))
  for (const { row, from, until, label, rotation, conflict } of spans) {
    for (const { id } of blocks) {
      if (id < from || id >= until) continue
      const cell = row.cells[id]
      row.cells[id] = {
        label: cell ? `${cell.label} · ${label}` : label,
        // Rotations are added first. Leave alone never implies a conflict.
        conflict: conflict || cell?.conflict || (rotation && !!cell),
      }
    }
  }
  return { blocks, rows: [...rows.values()] }
}
