// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import type { RotationBoard as BoardResponse } from '../../contracts/types'
import { RotationBoard } from './programmes'

const board: BoardResponse = {
  start: '2028-02-01', end: '2028-03-01',
  people: [{ id: 'a', display_name: 'Alex' }, { id: 'b', display_name: 'Blair' }],
  memberships: [{ person_id: 'b', programme_id: 'p', starts_on: '2027-10-01', ends_on: '2028-10-01' }],
  rotations: [
    { id: 'first', person_id: 'a', starts_on: '2028-01-10', ends_on: '2028-02-10', rotation_type_id: 'ward' },
    { id: 'second', person_id: 'a', starts_on: '2028-02-09', ends_on: '2028-03-02', include_service_ids: ['east', 'west'] },
  ],
  leave: [
    { person_id: 'a', starts_on: '2028-02-10', ends_on: '2028-02-29', label: 'Leave', stage: 'approved', kind: 'leave' },
    { person_id: 'b', starts_on: '2028-02-29', ends_on: '2028-03-01', label: 'Leave request', stage: 'waiting', kind: 'leave' },
  ],
  names: { rotation_types: { ward: 'Ward' }, services: { east: 'East', west: 'West' }, programmes: { p: 'Training' }, cohorts: {} },
  choices: { rotation_types: { other: 'Unused type' }, services: {} },
  can_enrol: false, can_plan: true, can_note: false, note_person_ids: [], changes: [],
}

beforeEach(() => vi.setSystemTime(new Date('2028-02-15T00:00:00Z')))
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

it('renders the requested month from visible people, half-open placements and disclosed leave', async () => {
  const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(Response.json(board))
  render(<RotationBoard />)
  const table = within(await screen.findByRole('table'))
  expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/rotation-board?start=2028-02-01&end=2028-03-01', expect.anything())
  expect(table.getAllByRole('rowheader').map(el => el.textContent)).toEqual(['Alex', 'Blair'])
  const cells = (name: string) => within(table.getByRole('row', { name: new RegExp(name) }))
    .getAllByRole('cell').map(el => el.textContent)
  expect(cells('Alex')).toEqual(['Ward', 'Ward · East, WestConflict', 'East, West · Leave', 'East, West'])
  const headers = table.getAllByRole('columnheader').slice(1)
  const day = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' })
  expect(headers.map(header => header.textContent)).toEqual([
    day.formatRange(new Date('2028-02-01'), new Date('2028-02-08')), day.format(new Date('2028-02-09')),
    day.formatRange(new Date('2028-02-10'), new Date('2028-02-28')), day.format(new Date('2028-02-29')),
  ])
  expect(cells('Blair')).toEqual(['—', '—', '—', 'Leave request · waiting'])
  expect(table.queryByText('Unused type')).toBeNull()
  expect(table.queryByText('Open')).toBeNull()
})

it('keeps adjacent placements separate and only flags the referenced leave conflict', async () => {
  vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(Response.json({
    ...board, leave: [], reference_leave_conflicts: ['last'],
    rotations: [
      board.rotations[0],
      { id: 'last', person_id: 'a', starts_on: '2028-02-10', ends_on: board.end, service_id: 'west' },
      { id: 'later', person_id: 'a', starts_on: board.end, ends_on: '2028-04-01', service_id: 'east' },
      { id: 'hidden', person_id: 'absent', starts_on: '2028-02-02', ends_on: board.end, service_id: 'east' },
    ],
  } satisfies BoardResponse))
  render(<RotationBoard />)
  const table = within(await screen.findByRole('table'))
  expect(table.getAllByRole('columnheader')).toHaveLength(3)
  expect(table.getAllByRole('rowheader')).toHaveLength(2)
  expect(table.queryByText('East')).toBeNull()
  expect(table.getByText('Conflict').closest('td')?.textContent).toContain('West')
  expect(table.getByText('Ward').closest('td')?.textContent).toBe('Ward')
})

it.each([{ ...board, people: undefined }, { ...board, end: '2028-03-02' }])(
  'reports an invalid response instead of showing an empty or mismatched board', async response => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(Response.json(response))
    render(<RotationBoard />)
    expect((await screen.findByRole('alert')).textContent).toContain('Unable to read')
    expect(screen.queryByRole('table')).toBeNull()
  },
)

it('clears the previous month and selection before a failed read and ignores late results', async () => {
  let finish!: (value: Response) => void
  const fetch = vi.spyOn(globalThis, 'fetch')
    .mockResolvedValueOnce(Response.json(board))
    .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce(Response.json({ error: { message: 'Board unavailable' } }, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ ...board, start: '2028-05-01', end: '2028-06-01', people: [], memberships: [], rotations: [], leave: [] }))
  render(<RotationBoard />)
  fireEvent.click(await screen.findByText('Ward'))
  const month = screen.getByLabelText('Board month')
  fireEvent.change(month, { target: { value: '2028-03' } })
  expect(screen.getByText('Loading rotation board…')).toBeTruthy()
  expect(screen.queryByRole('table')).toBeNull()
  expect(screen.queryByText('Cell selected for planning.')).toBeNull()
  fireEvent.change(month, { target: { value: '2028-04' } })
  expect((await screen.findByRole('alert')).textContent).toContain('Board unavailable')
  expect(fetch.mock.calls[1][1]?.signal?.aborted).toBe(true)
  await act(async () => finish(Response.json({ ...board, start: '2028-03-01', end: '2028-04-01' })))
  expect(screen.queryByRole('table')).toBeNull()
  fireEvent.change(month, { target: { value: '2028-05' } })
  expect(await screen.findByText('No trainees this month.')).toBeTruthy()
  expect(screen.queryByRole('alert')).toBeNull()
})
