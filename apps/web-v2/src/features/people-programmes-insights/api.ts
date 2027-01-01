import { command, request, ApiError } from '../../core/api/client'
import type { BoardData, BulkPreview, BulkSelection, InsightPoint, Person, Programme, SheetRow, TimelinePerson } from './types'

export const lane3Paths = {
  people: '/api/directory',
  timeline: '/api/timeline',
  catalogues: '/api/catalogues',
  board: '/api/rotation-board',
  fairness: '/api/fairness/distribution',
  workload: '/api/fairness/distribution?metric=hours',
  exports: '/api/exports',
  bulkRows: '/api/bulk/rows',
  bulkPreview: '/api/commands/preview',
  staged: '/api/bulk/staged',
} as const

export async function readPeople(signal?: AbortSignal) {
  const data = await request<{ people?: Person[]; rows?: Person[] }>(lane3Paths.people, { signal })
  return data.people ?? data.rows ?? []
}
export async function readTimeline(signal?: AbortSignal) {
  const today = new Date().toISOString().slice(0, 10)
  const end = new Date(Date.now() + 14 * 86400000).toISOString().slice(0, 10)
  const data = await request<{ people?: TimelinePerson[]; rows?: TimelinePerson[] }>(`${lane3Paths.timeline}?start=${today}&end=${end}&bucket=day&include_choices=false`, { signal })
  return data.people ?? []
}
export async function readProgrammes(signal?: AbortSignal) {
  const data = await request<{ catalogues?: { programmes?: Programme[] }; programmes?: Programme[]; rows?: Programme[] }>(lane3Paths.catalogues, { signal }) ?? {}
  const candidates = [data.programmes, data.catalogues?.programmes, data.rows]
  return candidates.find(Array.isArray) ?? []
}
export async function readRotationBoard(start?: string, end?: string, signal?: AbortSignal) {
  const query = new URLSearchParams()
  if (start) query.set('start', start)
  if (end) query.set('end', end)
  const suffix = query.size ? `?${query}` : ''
  const data = await request<Partial<BoardData>>(`${lane3Paths.board}${suffix}`, { signal })
  const blocks = Array.isArray(data.blocks) ? data.blocks : []
  const rows = Array.isArray(data.rows)
    ? data.rows.map(row => ({ ...row, cells: row.cells && typeof row.cells === 'object' ? row.cells : {} }))
    : []
  return { blocks, rows }
}
function pointsFromResponse(data: unknown): InsightPoint[] {
  if (!data || typeof data !== 'object') return []
  const body = data as { points?: InsightPoint[]; groups?: Array<{ label?: string; value?: number }>; rows?: Array<{ label?: string; value?: number }> }
  if (Array.isArray(body.points)) return body.points
  const rows = body.groups ?? body.rows ?? []
  return rows.flatMap(row => typeof row.label === 'string' && typeof row.value === 'number' ? [{ label: row.label, value: row.value }] : [])
}
export async function readFairnessPoints(signal?: AbortSignal) {
  return pointsFromResponse(await request<unknown>(lane3Paths.fairness, { signal }))
}
export async function readWorkloadPoints(signal?: AbortSignal) {
  return pointsFromResponse(await request<unknown>(lane3Paths.workload, { signal }))
}
export async function previewBulk(selection: BulkSelection, changes: Record<string, unknown>) {
  const body = { kind: 'bulk.apply', payload: { selection, changes } }
  const data = await request<{ preview?: BulkPreview }>(lane3Paths.bulkPreview, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  return data.preview ?? data as unknown as BulkPreview
}
export function isStaleRevision(error: unknown) {
  return error instanceof ApiError && (error.status === 409 || error.refusal.code === 'STALE_REVISION')
}
export async function readSheetRows(selection: BulkSelection, offset = 0, limit = 500, signal?: AbortSignal) {
  const data = await request<{ rows?: SheetRow[] }>(lane3Paths.bulkRows, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ selection, offset, limit }), signal })
  return data.rows ?? []
}

export function applyBulk(input: { selection: BulkSelection; changes: Record<string, unknown>; fingerprint: string }, signal?: AbortSignal) {
  return command<{ kind: 'bulk.apply'; payload: { selection: BulkSelection; changes: Record<string, unknown>; fingerprint: string } }, { message: string }>(
    '/api/commands',
    { kind: 'bulk.apply', payload: input },
    [['bulk', 'staged']],
    signal,
  )
}

export async function updatePerson(personId: string, changes: Record<string, unknown>, signal?: AbortSignal) {
  return command<{ kind: 'bulk.apply'; payload: unknown }, { message?: string }>(
    '/api/commands',
    { kind: 'bulk.apply', payload: { selection: { collection: 'people', ids: [personId] }, changes } },
    [['people', personId]],
    signal,
  )
}
