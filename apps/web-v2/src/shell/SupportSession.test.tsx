// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { clearSession, configureApi, request, switchSession } from '../core/api/client'
import { normalizeSession } from '../core/auth/session'
import { queryClient } from '../core/query/client'
import { AppShell } from './AppShell'

const me = {
  identity_id: 'synthetic-user',
  organisation: { id: 'other-org', name: 'Example Harbour', timezone: 'Asia/Tokyo' },
  department: { id: 'other-dept', name: 'Night team' },
  support: { expires_at: '2030-01-01T18:00:00Z' },
}

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  configureApi({ onScopeReset: undefined })
  clearSession()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

function openSupport() {
  history.replaceState(null, '', '/v2/#/people')
  const reload = vi.fn()
  vi.stubGlobal('location', { pathname: '/v2/', reload })
  switchSession('synthetic-session', me.organisation.id)
  const stopLive = vi.fn()
  configureApi({ onScopeReset: stopLive })
  queryClient.setQueryData(['scoped'], 'old data')
  sessionStorage.setItem('shiftez:panel-stack', 'old panel')
  render(<AppShell session={normalizeSession(me)}>Old workspace</AppShell>)
  return { reload, stopLive }
}

const leave = () => screen.getByRole('button', { name: 'Leave' })

it('recognises the real /api/me shape and uses the supported organisation’s local expiry', () => {
  openSupport()
  const bar = screen.getByRole('region', { name: 'Support access' })
  expect(bar.textContent).toContain('Read only')
  expect(bar.textContent).toContain(me.organisation.name)
  expect(bar.textContent).toContain(me.department.name)
  const local = new Intl.DateTimeFormat(undefined, {
    timeZone: 'Asia/Tokyo', dateStyle: 'medium', timeStyle: 'short',
  }).format(new Date(me.support.expires_at))
  expect(bar.querySelector('time')?.textContent).toContain(local)
  expect(within(bar).getByRole('button', { name: 'Leave' })).toBe(leave())
})

it.each([false, true])('keeps ordinary sessions unchanged (billing only %s)', billingOnly => {
  render(<AppShell session={{ ...normalizeSession({ ...me, support: null }), billingOnly }}>My workspace</AppShell>)
  expect(screen.getByText('My workspace')).toBeTruthy()
  expect(screen.queryByRole('region', { name: 'Support access' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Leave' })).toBeNull()
})

it('posts Leave once and drops the old route, panels, queries and live work before reloading', async () => {
  const send = vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json({ display_name: 'Example', expires_at: null }))
  const { reload, stopLive } = openSupport()
  const button = leave()
  fireEvent.click(button)
  fireEvent.click(button)
  await waitFor(() => expect(reload).toHaveBeenCalledOnce())
  expect(send).toHaveBeenCalledOnce()
  expect(send).toHaveBeenCalledWith('/api/support-access/leave', expect.objectContaining({ method: 'POST' }))
  expect(new Headers(send.mock.calls[0][1]?.headers).get('X-Session-Id')).toBe('synthetic-session')
  expect(stopLive).toHaveBeenCalledOnce()
  expect(queryClient.getQueryData(['scoped'])).toBeUndefined()
  expect(sessionStorage.getItem('shiftez:panel-stack')).toBeNull()
  expect(document.location.href).toMatch(/\/v2\/$/)
  expect(screen.queryByText('Old workspace')).toBeNull()
})

it('keeps a refused session visibly read only without replaying Leave', async () => {
  const send = vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json({ error: { code: 'FORBIDDEN' } }, { status: 403 }))
  const { reload } = openSupport()
  fireEvent.click(leave())
  expect((await screen.findByRole('alert')).textContent).toMatch(/refused/i)
  expect(screen.getByRole('region', { name: 'Support access' }).textContent).toContain('Read only')
  expect(reload).not.toHaveBeenCalled()
  expect(send).toHaveBeenCalledOnce()
})

it.each(['offline', 'unexpected response', 'server error'])('requires a session check after %s, never a replay', async failure => {
  const send = vi.spyOn(globalThis, 'fetch')
  if (failure === 'offline') send.mockRejectedValue(new TypeError('network'))
  else send.mockResolvedValue(Response.json({}, { status: failure === 'server error' ? 500 : 200 }))
  const { reload, stopLive } = openSupport()
  fireEvent.click(leave())
  expect((await screen.findByRole('alert')).textContent).toMatch(/couldn’t confirm/i)
  expect(screen.queryByText('Old workspace')).toBeNull()
  expect(stopLive).toHaveBeenCalledOnce()
  expect(reload).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Check session' }))
  expect(reload).toHaveBeenCalledOnce()
  expect(send).toHaveBeenCalledOnce()
})

it.each([
  ['leave', 401, 'SUPPORT_ENDED'],
  ['pulse', 401, 'SUPPORT_ENDED'],
  ['leave', 409, 'NOT_IN_SUPPORT'],
] as const)('drops stale support on %s (%i %s) without another write', async (path, status, code) => {
  const send = vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json({ error: { code } }, { status }))
  const { reload } = openSupport()
  if (path === 'leave') fireEvent.click(leave())
  else await expect(request('/api/pulse')).rejects.toMatchObject({ code })
  await waitFor(() => expect(reload).toHaveBeenCalledOnce())
  expect(screen.queryByText('Old workspace')).toBeNull()
  expect(screen.queryByText(me.organisation.name)).toBeNull()
  expect(send).toHaveBeenCalledOnce()
})

it('clears an idle workspace at the grant deadline without posting Leave', () => {
  vi.useFakeTimers()
  vi.setSystemTime(Date.parse(me.support.expires_at) - 1000)
  const send = vi.spyOn(globalThis, 'fetch')
  const { reload, stopLive } = openSupport()
  expect(reload).not.toHaveBeenCalled()
  act(() => vi.advanceTimersByTime(1000))
  expect(reload).toHaveBeenCalledOnce()
  expect(stopLive).toHaveBeenCalledOnce()
  expect(screen.queryByText('Old workspace')).toBeNull()
  expect(send).not.toHaveBeenCalled()
})

it('does not apply a previous session’s late refusal to the current support session', async () => {
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json({ error: { code: 'SESSION_EXPIRED' } }, { status: 401 }))
  const stale = request('/api/pulse')
  const { reload } = openSupport()
  await expect(stale).rejects.toMatchObject({ code: 'SESSION_EXPIRED' })
  expect(screen.getByText('Old workspace')).toBeTruthy()
  expect(reload).not.toHaveBeenCalled()
})
