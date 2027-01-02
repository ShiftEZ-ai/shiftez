// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { clearSession, configureApi } from '../../core/api/client'
import { normalizeSession, SessionProvider } from '../../core/auth/session'
import { ExportsPage, FairnessPage } from './insights'

const draft = {
  id: 'w1', status: 'submitted', name: 'Spring plan', starts_on: '2026-04-01', ends_on: '2026-05-01', revision: 7,
}
const publication = {
  ...draft, id: 'p1', name: 'Issued April', sequence: 4, current: false, archived: false, effective_until: '2026-04-15',
}
const xlsx = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
const report = () => screen.getByRole<HTMLButtonElement>('button', { name: /Download Excel/ })

function showExports(capabilities = ['schedule.read_team', 'planning.read', 'publications.read_team']) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}>
    <SessionProvider value={{ id: 'user', orgId: 'org', deptId: 'dept', capabilities }}>
      <ExportsPage />
    </SessionProvider>
  </QueryClientProvider>)
  return client
}

function mockRotaApi(download: () => Response) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async path => {
    if (path === '/api/workspaces') return Response.json({ workspaces: [draft, { ...draft, status: 'published' }] })
    if (path === '/api/publications') return Response.json({ publications: [publication, { ...publication, archived: true }] })
    if (path === '/api/schedule/export') return download()
    throw new Error('Unexpected route')
  })
}

async function selectVersion(name: RegExp) {
  const option = await screen.findByRole<HTMLOptionElement>('option', { name })
  fireEvent.change(screen.getByRole('combobox', { name: 'Rota version' }), { target: { value: option.value } })
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  configureApi({ sessionId: undefined })
  document.cookie = 'rota_csrf=; Max-Age=0'
})

describe('Lane 3 insights', () => {
  it('requires a choice and posts only the reviewed publication and its effective end with the live session', async () => {
    configureApi({ sessionId: 'synthetic-session' })
    document.cookie = 'rota_csrf=synthetic-token'
    const requests = mockRotaApi(() => new Response('workbook', {
      headers: { 'Content-Type': xlsx, 'Content-Disposition': "attachment; filename*=UTF-8''rota-published-April.xlsx" },
    }))
    const save = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:report'), revokeObjectURL: vi.fn() })
    showExports()
    expect(report().disabled).toBe(true)
    expect(report().getAttribute('aria-describedby')).toBeTruthy()
    await selectVersion(/Previously published · version 4 · Issued April · 2026-04-01 – 2026-04-14/)
    expect(screen.getAllByRole('option')).toHaveLength(3)
    fireEvent.click(report())
    await screen.findByText('Download started.')
    const [, init] = requests.mock.calls.find(([path]) => path === '/api/schedule/export')!
    expect(init?.method).toBe('POST')
    expect(init?.credentials).toBe('same-origin')
    expect(new Headers(init?.headers).get('X-Session-Id')).toBe('synthetic-session')
    expect(new Headers(init?.headers).get('X-CSRF-Token')).toBe('synthetic-token')
    expect(new Headers(init?.headers).get('Accept')).toBe(xlsx)
    expect(JSON.parse(String(init?.body))).toEqual({ format: 'xlsx', source: {
      kind: 'published', id: 'p1', sequence: 4, current: false, in_force_until: '2026-04-15',
    } })
    expect(save).toHaveBeenCalledOnce()
    expect(save.mock.contexts[0]).toMatchObject({ download: 'rota-published-April.xlsx' })
  })

  it('clears a rejected draft and reloads versions without requesting forbidden lists', async () => {
    const requests = mockRotaApi(() => Response.json({ error: { code: 'STALE_REVISION' } }, { status: 409 }))
    showExports(['schedule.read_team', 'planning.read'])
    await selectVersion(/Draft, not published · revision 7 · Spring plan/)
    fireEvent.click(report())
    expect((await screen.findByRole('alert')).textContent).toMatch(/rota changed/)
    expect(report().disabled).toBe(true)
    const [, init] = requests.mock.calls[1]
    expect(JSON.parse(String(init?.body))).toEqual({ format: 'xlsx', source: { kind: 'draft', id: 'w1', revision: 7 } })
    fireEvent.click(screen.getByRole('button', { name: 'Reload rotas' }))
    await waitFor(() => expect(requests.mock.calls.map(([url]) => url)).toEqual([
      '/api/workspaces', '/api/schedule/export', '/api/workspaces',
    ]))
    expect(report().disabled).toBe(true)
  })

  it('rejects an unexpected successful response without saving it', async () => {
    mockRotaApi(() => new Response('<html>Sign in</html>'))
    const save = vi.spyOn(HTMLAnchorElement.prototype, 'click')
    showExports(['schedule.read_team', 'publications.read_team'])
    await selectVersion(/Issued April/)
    fireEvent.click(report())
    expect((await screen.findByRole('alert')).textContent).toMatch(/Could not download/)
    expect(save).not.toHaveBeenCalled()
  })

  it('does not offer a whole team download without team access', () => {
    const requests = vi.spyOn(globalThis, 'fetch')
    showExports(['publications.read_team'])
    expect(screen.getByRole('alert').textContent).toMatch(/access/)
    expect(screen.queryByRole('button')).toBeNull()
    expect(requests).not.toHaveBeenCalled()
  })

  it('recognises the read-only support session returned by /api/me', () => {
    const session = normalizeSession({
      permissions: ['schedule.read_team', 'publications.read_team', 'planning.read'],
      support: { expires_at: '2027-01-01T12:00:00Z' },
    })
    render(<SessionProvider value={session}><ExportsPage /></SessionProvider>)
    expect(screen.getByRole('alert').textContent).toMatch(/access/)
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('never saves a workbook after the session changes', async () => {
    mockRotaApi(() => {
      clearSession()
      return new Response('workbook', { headers: { 'Content-Type': xlsx } })
    })
    const save = vi.spyOn(HTMLAnchorElement.prototype, 'click')
    showExports()
    await selectVersion(/Issued April/)
    fireEvent.click(report())
    expect((await screen.findByRole('alert')).textContent).toMatch(/session expired/)
    expect(save).not.toHaveBeenCalled()
  })

  it('keeps fairness distribution on one shared scale', () => { render(<FairnessPage points={[{ label: 'A', value: 4 }, { label: 'B', value: 8 }]} />); expect(screen.getByRole('meter', { name: 'A' }).getAttribute('aria-valuemax')).toBe('8'); expect(screen.getByText('Within goal')).toBeTruthy() })
})
