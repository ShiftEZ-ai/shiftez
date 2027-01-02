// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { App } from '../../App'
import { queryClient } from '../../core/query/client'
import { clearSession, switchSession } from '../../core/api/client'
import { bootstrapSession } from '../../core/auth/session'
import { Lane2Route } from './index'
import { CAPABILITY, type BillingAccount, type BillingOverview, type Subscription } from '../../contracts/types'

const plan = { id: 'p', revision: 4, name: 'Example', currency: 'USD', interval: 'month',
  price_minor: 300, person_price_minor: 50, available: true, trial_days: 7 } as const
const today = '2026-09-01'
const overview: BillingOverview = {
  status: 'none', subscription: null, plans: [plan], today, auto_schedule_runs: 3, trial_available: true,
  usage: { people: { used: 4, limit: 10 }, departments: { used: 1, limit: null } },
}
const account: BillingAccount = {
  organisation_name: 'Example org', balance_minor: 0, currency: null, checkout_open: false,
  details: { id: 'buyer', revision: 3, name: 'Old name' }, invoices: [{
    id: 'i', number: 'INV-001', issued_on: today, due_on: today, period_starts_on: today, period_ends_on: today,
    buyer: { name: 'Buyer' }, seller: { name: 'Seller' }, currency: 'USD', status: 'open', lines: [], taxes: [],
    subtotal_minor: 100, tax_minor: 0, total_minor: 100, paid_minor: 0, tax_name: '',
  }], payments: [], pay_online: null, today,
}

beforeEach(() => { document.cookie = 'rota_csrf=first; path=/' })
afterEach(() => { cleanup(); clearSession(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

function openBilling(data = overview, refused = false) {
  window.history.replaceState(null, '', '/v2')
  vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }))
  const events = vi.fn()
  vi.stubGlobal('EventSource', events)
  const requests = vi.spyOn(globalThis, 'fetch').mockImplementation(async input => {
    switch (input) {
      case '/api/me': return Response.json({
        identity_id: 'user', organisation: { id: 'org' }, department: { id: 'dept' },
        roles: CAPABILITY['ui.billing'], permissions: ['billing.manage'],
      }, { headers: { 'X-Session-Id': 'authenticated' } })
      case '/api/billing': return Response.json(data)
      case '/api/billing/account':
        if (refused) {
          refused = false
          return Response.json({ error: { message: 'Account unavailable' } }, { status: 403 })
        }
        return Response.json(account)
      case '/api/commands': return Response.json({ error: {
        code: 'SCHEMA_INVALID', message: 'Review the highlighted fields',
        details: [{ field: 'reason', message: 'Explain the change' }],
      } }, { status: 422 })
      default: throw new Error(String(input))
    }
  })
  render(<App />)
  return { requests, events, refuseNextRead: () => { refused = true } }
}

it('does not reuse a previous session header when me omits confirmation', async () => {
  const network = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(Response.json({ identity_id: 'user' },
    { headers: { 'X-Session-Id': 'previous' } })).mockResolvedValueOnce(Response.json({ identity_id: 'user' }))
  await bootstrapSession()
  await expect(bootstrapSession()).rejects.toThrow('Session not confirmed')
  expect(network).toHaveBeenCalledTimes(2)
})

it('isolates phone entry, keeps read refusals on the page and retries explicitly', async () => {
  const { requests, events } = openBilling(overview, true)
  expect(await screen.findByRole('alert')).toHaveTextContent('Account unavailable')
  expect(screen.queryByText('Example org')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
  expect(await screen.findByText('Old name')).toBeVisible()
  expect(events).not.toHaveBeenCalled()
  expect(new Set(requests.mock.calls.map(([url]) => url))).toEqual(new Set(['/api/me', '/api/billing', '/api/billing/account']))
  fireEvent.keyDown(window, { key: 'k', ctrlKey: true })
  const palette = within(screen.getByRole('listbox'))
  expect(palette.getAllByRole('button')).toHaveLength(1)
  expect(palette.getByRole('button')).toHaveTextContent('Plan & billing')
  requests.mockResolvedValueOnce(new Response(null, { status: 403 }))
  fireEvent.click(screen.getByRole('button', { name: 'Switch back to classic UI' }))
  expect(await screen.findByText('Could not switch to classic UI')).toBeVisible()
  expect(window.location.pathname).toBe('/v2')
  expect(requests.mock.calls.at(-1)?.[0]).toBe('/api/ui-preference')
})

it('removes cached account data and actions when a later read is refused', async () => {
  const { refuseNextRead } = openBilling()
  expect(await screen.findByText('Old name')).toBeVisible()
  refuseNextRead()
  await act(async () => { await queryClient.invalidateQueries() })
  expect(await screen.findByRole('alert')).toHaveTextContent('Account unavailable')
  expect(screen.queryByText('Old name')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Billing details' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Choose Example' })).toBeNull()
})

it.each([401, 403, 'cookie', 'session', 'missing'])('discards stale billing and edits after %s', async failure => {
  const { requests, refuseNextRead } = openBilling()
  fireEvent.click(await screen.findByRole('button', { name: 'Billing details' }))
  expect(screen.getByText(/INV-001/)).toBeVisible()
  fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'Update invoice' } })
  if (typeof failure === 'number') requests.mockResolvedValueOnce(Response.json({ error: { message: 'Denied' } }, { status: failure }))
  else if (failure === 'session') switchSession('replacement', 'other')
  else document.cookie = 'rota_csrf=' + (failure === 'cookie' ? 'second' : '') + '; path=/'
  fireEvent.click(screen.getByRole('button', { name: 'Save details' }))
  expect(await screen.findByRole('alert')).toHaveTextContent(typeof failure === 'number' ? 'Denied' : /session/i)
  expect(requests.mock.calls.filter(([url]) => url === '/api/commands')).toHaveLength(typeof failure === 'number' ? 1 : 0)
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.queryByText('Old name')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Billing details' })).toBeNull()
  expect(screen.queryByText(/INV-001/)).toBeNull()
  expect(queryClient.getQueriesData({}).some(([, data]) => JSON.stringify(data)?.includes('Old name'))).toBe(false)
  if (typeof failure === 'number') {
    refuseNextRead()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('Account unavailable')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('Old name')).toBeVisible()
    expect(screen.queryByRole('dialog')).toBeNull()
  }
})

it('requires a fresh read after an unconfirmed save without polling a restricted receipt', async () => {
  const { requests } = openBilling()
  fireEvent.click(await screen.findByRole('button', { name: 'Billing details' }))
  fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'Update invoice' } })
  requests.mockRejectedValueOnce(new TypeError('Connection lost'))
  fireEvent.click(screen.getByRole('button', { name: 'Save details' }))
  expect(await screen.findByRole('alert')).toHaveTextContent(/confirm whether it saved/)
  expect(screen.queryByRole('button', { name: 'Save details' })).toBeNull()
  expect(requests.mock.calls.at(-1)?.[0]).toBe('/api/commands')
  expect(screen.getByRole('button', { name: 'Reload billing' })).toBeVisible()
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(await screen.findByRole('button', { name: 'Billing details' })).toBeVisible()
  expect(requests.mock.calls.slice(-2).map(([path]) => path)).toEqual(['/api/billing', '/api/billing/account'])
})

const current: Subscription = {
  id: 'sub', revision: 7, plan_id: plan.id, terms: plan, started_on: today, period_starts_on: today,
  period_ends_on: '2026-10-01', trial_ends_on: null, ends_on: null,
}
const active = { ...overview, subscription: current, status: 'active', trial_available: false } as const

it('separates the full rate from a possible invoice credit when switching to a cheaper plan', async () => {
  const smaller = { ...plan, id: 'small', name: 'Smaller', price_minor: 100, person_price_minor: 25 }
  const { requests } = openBilling({ ...active, today: '2026-09-11', plans: [plan, smaller] })
  fireEvent.click(await screen.findByRole('button', { name: 'Choose Smaller' }))
  const dialog = screen.getByRole('dialog')
  expect(dialog).toHaveTextContent(/USD\s+2\.00 per full month for 4 active people before tax/)
  expect(dialog).toHaveTextContent(/invoice will credit any charges for unused days on your previous plan/i)
  expect(dialog).toHaveTextContent(/total may be a credit/i)
  expect(dialog).not.toHaveTextContent(/refund|due today/i)
  // Only the base price, per-person price and full rate are known before confirmation.
  expect(dialog.textContent?.match(/\d+\.\d{2}/g)).toEqual(['1.00', '0.25', '2.00'])
  expect(requests.mock.calls.map(([url]) => url)).toEqual(['/api/me', '/api/billing', '/api/billing/account'])
})

it.each([
  ['trial', { ...current, trial_ends_on: '2026-09-08', period_starts_on: null, period_ends_on: null }],
  ['active', { ...current, terms: { ...plan, price_minor: 0, person_price_minor: 0 } }],
] as const)('does not suggest a credit when the previous plan has no charges (status=%s)', async (status, subscription) => {
  const next = { ...plan, id: 'next', name: 'Next' }
  openBilling({ ...active, status, subscription, plans: [next] })
  fireEvent.click(await screen.findByRole('button', { name: 'Choose Next' }))
  const dialog = screen.getByRole('dialog')
  expect(dialog).toHaveTextContent(/USD\s+5\.00 per full month for 4 active people before tax/)
  expect(dialog).not.toHaveTextContent(/credit|refund/i)
})

it.each([
  ['Billing details', 'Save details', overview, 'billing.details.save', 'buyer', 3, { name: 'Old name', tax_number: '', address: '' }],
  ['Choose Example', 'Choose plan', overview, 'billing.plan.choose', 'p', 4, { trial: false, subscription_revision: null }],
  ['Start a trial of Example', 'Start trial', overview, 'billing.plan.choose', 'p', 4, { trial: true, subscription_revision: null }],
  ['End plan', 'End plan', active, 'billing.subscription.end', 'sub', 7, {}],
  ['Keep plan', 'Keep plan', { ...active, subscription: { ...current, ends_on: '2026-10-01' } }, 'billing.subscription.resume', 'sub', 7, {}],
] as const)('confirms %s against the displayed revision and retains refused edits', async (action, confirm, data, kind, id, revision, payload) => {
  const { requests } = openBilling(data)
  fireEvent.click(await screen.findByRole('button', { name: action }))
  const dialog = within(screen.getByRole('dialog'))
  if (action === 'Choose Example') expect(dialog.getByText(/USD\s+5\.00 per full month for 4 active people before tax/)).toBeVisible()
  if (action === 'Start a trial of Example') expect(dialog.getByText('7 days free. No automatic charge.')).toBeVisible()
  if (kind === 'billing.plan.choose') expect(dialog.queryByText(/credit|refund/i)).toBeNull()
  const reason = dialog.getByLabelText('Reason')
  fireEvent.change(reason, { target: { value: 'Synthetic change' } })
  fireEvent.click(dialog.getByRole('button', { name: confirm }))
  expect(await dialog.findByText('Explain the change')).toBeVisible()
  expect(reason).toHaveValue('Synthetic change')
  expect(requests.mock.calls.filter(([url]) => url === '/api/commands')).toHaveLength(1)
  const init = requests.mock.calls.find(([url]) => url === '/api/commands')![1]!
  expect(new Headers(init.headers).get('X-CSRF-Token')).toBe('first')
  expect(new Headers(init.headers).get('X-Session-Id')).toBe('authenticated')
  expect(new Headers(init.headers).get('Idempotency-Key')).toBeTruthy()
  expect(JSON.parse(String(init.body))).toEqual({
    kind, target_id: id, expected_revision: revision, payload: { ...payload, reason: 'Synthetic change' },
  })
})

it('prevents blind resubmission after a stale revision and rereads both customer endpoints', async () => {
  const { requests } = openBilling(active)
  fireEvent.click(await screen.findByRole('button', { name: 'End plan' }))
  const dialog = within(screen.getByRole('dialog'))
  fireEvent.change(dialog.getByLabelText('Reason'), { target: { value: 'End of term' } })
  requests.mockResolvedValueOnce(Response.json({ error: { code: 'STALE_REVISION', message: 'Plan changed' } }, { status: 409 }))
  fireEvent.click(dialog.getByRole('button', { name: 'End plan' }))
  expect(await dialog.findByRole('alert')).toHaveTextContent('Plan changed')
  expect(dialog.queryByRole('button', { name: 'End plan' })).toBeNull()
  fireEvent.click(dialog.getByRole('button', { name: 'Reload billing' }))
  expect(await screen.findByRole('button', { name: 'End plan' })).toBeVisible()
  expect(requests.mock.calls.slice(-3).map(([path]) => path)).toEqual(['/api/commands', '/api/billing', '/api/billing/account'])
})

const settings = { id: 'seller', revision: 2, name: 'Seller', tax_name: 'Tax', tax_rate_bp: 1200,
  address: 'Office', number_prefix: 'INV-', tax_number: 'TEST', due_days: 14, bill_paused: false }

async function openEditor(operator: boolean) {
  const roles = operator ? CAPABILITY['billing.plans'] : [...CAPABILITY['ui.staff'], ...CAPABILITY['ui.billing']]
  const network = vi.spyOn(globalThis, 'fetch').mockImplementation(async url => {
    if (url === '/api/me') return Response.json({ identity_id: 'user', org_id: 'org',
      roles, permissions: [operator ? 'billing.plans' : 'billing.manage'] }, { headers: { 'X-Session-Id': 'authenticated' } })
    if (url === '/api/billing') return Response.json(overview)
    if (url === '/api/billing/account') return Response.json(account)
    if (url === '/api/billing/plans') return Response.json({ plans: [plan] })
    if (url === '/api/billing/settings') return Response.json({ settings })
    if (url === '/api/commands') return Response.json({ error: { message: 'Settings changed' } }, { status: 409 })
    throw new Error(String(url))
  })
  const session = await bootstrapSession()
  render(<QueryClientProvider client={queryClient}>
    <Lane2Route path={operator ? '/configuration/billing-plans' : '/configuration/billing'} session={session} />
  </QueryClientProvider>)
  fireEvent.click(await screen.findByRole('button', { name: operator ? 'Invoice settings' : 'Billing details' }))
  return network
}

it.each([[true, 401], [true, 403], [false, 401], [false, 403]] as const)(
  'clears billing on the first refused receipt (operator=%s, status=%s)', async (operator, status) => {
    const network = await openEditor(operator)
    const stale = operator ? 'Example' : /INV-001/
    expect(screen.getByText(stale)).toBeVisible()
    const cached = () => queryClient.getQueriesData({}).map(([, data]) => data).filter(Boolean)
    expect(cached()).toEqual([operator ? [{ plans: [plan] }, { settings }] : [overview, account]])
    fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'Private edit' } })
    network.mockRejectedValueOnce(new TypeError('Connection lost'))
      .mockResolvedValueOnce(Response.json({ error: { message: 'Access revoked' } }, { status }))
    const start = network.mock.calls.length
    vi.useFakeTimers()
    try {
      fireEvent.click(screen.getByRole('button', { name: operator ? 'Save settings' : 'Save details' }))
      await act(async () => { await vi.advanceTimersByTimeAsync(1000) })
      expect(screen.getByRole('alert')).toHaveTextContent('Access revoked')
      expect(screen.queryByRole('dialog')).toBeNull()
      expect(screen.queryByDisplayValue('Private edit')).toBeNull()
      expect(screen.queryByText(stale)).toBeNull()
      expect(screen.queryByRole('button', { name: /Save|Invoice settings|Billing details|Choose Example/ })).toBeNull()
      expect(cached()).toEqual([])
      await act(async () => { await vi.runAllTimersAsync() })
      const key = new Headers(network.mock.calls[start][1]?.headers).get('Idempotency-Key')
      expect(network.mock.calls.slice(start).map(([url]) => url)).toEqual(['/api/commands', `/api/commands/${key}`])
    } finally { vi.useRealTimers() }
  })

it('reads and submits seller settings only through the operator route', async () => {
  const network = await openEditor(true)
  fireEvent.change(screen.getByLabelText('Days to pay'), { target: { value: '20' } })
  fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'New terms' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save settings' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('Settings changed')
  expect(network.mock.calls.map(([url]) => url)).toEqual(['/api/me', '/api/billing/plans', '/api/billing/settings', '/api/commands'])
  const { id, revision, ...values } = settings
  expect(JSON.parse(String(network.mock.calls[3][1]?.body))).toEqual({
    kind: 'billing.settings.save', target_id: id, expected_revision: revision,
    payload: { ...values, due_days: 20, reason: 'New terms' },
  })
})
