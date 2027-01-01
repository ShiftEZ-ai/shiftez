// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { clearSession } from '../../core/api/client'
import * as auth from '../../core/auth/session'
import { ExcelImport } from './ExcelImport'

const coordinator = auth.normalizeSession({
  identity_id: 'user', organisation: { id: 'org' }, department: { id: 'team' }, roles: ['coordinator'],
  permissions: ['request.create', 'catalogue.read', 'bulk.apply', 'availability.import', 'catalogue.programmes'],
})
const button = (name: string) => screen.getByRole<HTMLButtonElement>('button', { name })
const opener = () => button('Import from Excel')
const confirm = () => button('Switch to classic UI')
function tools(session: auth.Session, area: 'requests' | 'rotations' | 'bulk' = 'requests', dirty = false) {
  return <auth.SessionProvider value={session}><ExcelImport area={area} dirty={dirty} /></auth.SessionProvider>
}
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it('offers each list with the matching review and no file input or automatic switch', async () => {
  const switchUI = vi.spyOn(auth, 'switchToClassic').mockRejectedValue(new Error('offline'))
  render(tools(coordinator, 'bulk'))
  fireEvent.click(opener())
  expect(screen.getAllByRole('option').map(el => el.textContent)).toEqual([
    'Requests and preferences', 'Amend or withdraw leave', 'Add or change rotations', 'Other lists and saved column mappings',
  ])
  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'bulk' } })
  expect(screen.getByText(/Choose a record type/)).toBeTruthy()
  expect(document.querySelector('input[type=file]')).toBeNull()
  expect(switchUI).not.toHaveBeenCalled()
  fireEvent.click(confirm())
  expect((await screen.findByRole('alert')).textContent).toContain('Could not switch')
  expect(switchUI).toHaveBeenCalledWith({ excel: 'bulk' })
  expect(confirm().disabled).toBe(false)
})

it('offers only permitted imports for each account, including linked submitters', () => {
  const { rerender } = render(tools(coordinator))
  fireEvent.click(opener())
  expect(screen.getAllByRole('option').map(el => el.textContent)).toEqual(['Requests and preferences', 'Amend or withdraw leave'])
  const staff = auth.normalizeSession({ roles: ['staff'], permissions: ['request.create'] })
  rerender(tools(staff))
  expect(screen.queryByRole('button')).toBeNull()
  rerender(tools({ ...staff, personId: 'person' }))
  fireEvent.click(opener())
  expect(screen.getByText('Requests and preferences')).toBeTruthy()
  expect(screen.queryByRole('combobox')).toBeNull()
  rerender(tools({ ...coordinator, capabilities: ['catalogue.read', 'bulk.apply'] }, 'bulk'))
  expect(screen.queryByRole('button')).toBeNull()
  for (const restricted of [{ phone: true }, { supportMode: true }, { billingOnly: true }]) {
    rerender(tools({ ...coordinator, ...restricted }, 'rotations'))
    expect(screen.queryByRole('button')).toBeNull()
  }
  rerender(tools(coordinator, 'rotations', true))
  expect(opener().disabled).toBe(true)
})

it('dismisses the pending choice on an account change or session reset', () => {
  const { rerender } = render(tools(coordinator))
  fireEvent.click(opener())
  rerender(tools({ ...coordinator, id: 'another' }))
  expect(screen.queryByRole('dialog')).toBeNull()
  fireEvent.click(opener())
  act(() => clearSession())
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.getByRole('alert').textContent).toMatch(/Access changed/)
})

it.each([
  ['requests', '/#requests?import=excel'],
  ['availability', '/#system/bulk?list=availability&import=excel'],
  ['rotations', '/#system/bulk?list=rotations&import=excel'],
  ['bulk', '/#system/bulk'],
] as const)('opens only the fixed %s destination after preference confirmation', async (excel, url) => {
  const assign = vi.fn()
  vi.stubGlobal('window', { location: { pathname: '/v2/', assign } })
  const send = vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json({ ui: 'v1' }))
  await auth.switchToClassic({ excel })
  expect(send).toHaveBeenCalledWith('/api/ui-preference', expect.objectContaining({ method: 'POST', body: '{"ui":"v1"}' }))
  expect(assign).toHaveBeenCalledWith(url)
  send.mockImplementationOnce(async () => { clearSession(); return Response.json({ ui: 'v1' }) })
  await auth.switchToClassic({ excel })
  expect(assign).toHaveBeenCalledTimes(1)
})
