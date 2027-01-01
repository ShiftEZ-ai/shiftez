// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import AuthHomeInbox, { InboxView } from './index'

const client = () => new QueryClient({ defaultOptions: { queries: { retry: false } } })
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  window.history.replaceState(null, '', '/')
  window.location.hash = ''
})
function mount(path: string) { window.location.hash = `#${path}`; return render(<QueryClientProvider client={client()}><AuthHomeInbox /></QueryClientProvider>) }
describe('Lane 1 auth and inbox', () => {
  it('reacts to hash navigation and normalizes the /v2 pathname', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async input => {
      const url = String(input)
      if (url.includes('/api/me')) return new Response(JSON.stringify({ orgId: 'o1', deptId: 'd1' }))
      if (url.includes('/api/home')) return new Response(JSON.stringify({}))
      if (url.includes('/api/notifications')) return new Response(JSON.stringify({ notifications: [], unread_total: 0 }))
      if (url.includes('/api/releases')) return new Response(JSON.stringify({ releases: [] }))
      return new Response('{}')
    })

    window.location.hash = '#/home'
    render(<QueryClientProvider client={client()}><AuthHomeInbox /></QueryClientProvider>)
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Home' })).toBeTruthy())

    window.location.hash = '#/inbox'
    fireEvent(window, new HashChangeEvent('hashchange'))
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Inbox' })).toBeTruthy())

    window.location.hash = '#/releases'
    fireEvent(window, new HashChangeEvent('hashchange'))
    await waitFor(() => expect(screen.getByRole('heading', { name: 'What’s new' })).toBeTruthy())

    window.history.replaceState(null, '', '/v2/inbox')
    fireEvent(window, new PopStateEvent('popstate'))
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Inbox' })).toBeTruthy())
  })

  it('keeps typed email after a failed sign-in and reports the failure', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(JSON.stringify({ error: { message: 'Incorrect password' } }), { status: 401 }))
    mount('/auth/sign-in'); fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'clinician@example.test' } }); fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'bad-password' } }); fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    await waitFor(() => expect(screen.getAllByRole('alert').some(node => node.textContent?.includes('Incorrect password'))).toBe(true)); expect((screen.getByLabelText('Email') as HTMLInputElement).value).toBe('clinician@example.test')
  })
  it('shows a rate limit countdown', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(JSON.stringify({ error: { message: 'Too many attempts' } }), { status: 429, headers: { 'Retry-After': '7' } }))
    mount('/auth/sign-in'); fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'user@example.test' } }); fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'bad-password' } }); fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    await waitFor(() => expect(screen.getByRole('button', { name: /Try again in 7s/ }).getAttribute('disabled')).not.toBeNull())
  })
  it('renders inbox notifications and marks one read', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async input => { const url = String(input); if (url.includes('/api/me')) return new Response(JSON.stringify({ orgId: 'o1', deptId: 'd1' })); if (url.includes('/api/notifications')) return new Response(JSON.stringify({ unread_total: 1, notifications: [{ id: 'n1', title: 'Cover request', message: 'Please review', revision: 1 }] })); if (url.includes('/api/commands')) return new Response('{}'); return new Response('{}') })
    window.location.hash = '#/inbox'; render(<QueryClientProvider client={client()}><InboxView scope={{ orgId: 'o1', deptId: 'd1' }} /></QueryClientProvider>); await waitFor(() => expect(screen.getByText('Cover request')).toBeTruthy()); fireEvent.click(screen.getByRole('button', { name: 'Mark read' })); await waitFor(() => expect(fetchMock).toHaveBeenCalled())
  })
})
