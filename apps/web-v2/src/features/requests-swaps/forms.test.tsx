// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { ComponentProps } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import RequestsSwaps from './index'
import { RequestForm, localDateLabel } from './forms'

describe('Lane 4 request forms', () => {
  afterEach(() => cleanup())

  it('formats a date in the selected IANA timezone without using a native date control', () => {
    expect(localDateLabel('2026-03-08', 'Europe/London')).toBe('8 Mar 2026')
    render(
      <RequestForm
        kind="wish"
        balances={[]}
        swapOptions={{}}
        session={{ personId: 'person-1' }}
        onSubmit={vi.fn()}
        onCancel={vi.fn()}
      />,
    )
    expect(screen.getByRole('textbox', { name: 'First preference date' }).getAttribute('type')).toBe('text')
    expect(screen.queryByDisplayValue('2026-03-08')).toBeNull()
  })

  it('shows an inline range error and required or optional labels before submitting', async () => {
    const onSubmit = vi.fn()
    render(
      <RequestForm
        kind="wish"
        balances={[]}
        swapOptions={{}}
        session={{ personId: 'person-1' }}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />,
    )
    expect(screen.getAllByText('(required)').length).toBeGreaterThan(0)
    expect(screen.getAllByText('(optional)').length).toBeGreaterThan(0)
    fireEvent.change(screen.getByRole('textbox', { name: 'First preference date' }), {
      target: { value: '2026-03-08' },
    })
    fireEvent.change(screen.getByRole('textbox', { name: 'Last preference date (included)' }), {
      target: { value: '2026-03-01' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Submit wish' }))
    expect(await screen.findByText('End date must be on or after the start date.')).not.toBeNull()
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('submits a contract-shaped wish through the command callback', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    render(
      <RequestForm
        kind="wish"
        balances={[]}
        swapOptions={{}}
        session={{ personId: 'person-1' }}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />,
    )
    fireEvent.change(screen.getByRole('textbox', { name: 'First preference date' }), {
      target: { value: '2026-03-01' },
    })
    fireEvent.change(screen.getByRole('textbox', { name: 'Last preference date (included)' }), {
      target: { value: '2026-03-02' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Submit wish' }))
    await waitFor(() => expect(onSubmit).toHaveBeenCalledOnce())
    expect(onSubmit.mock.calls[0][0]).toMatchObject({
      kind: 'wish.create',
      payload: {
        person_id: 'person-1',
        kind: 'prefer_off',
        first_day: '2026-03-01',
        last_day: '2026-03-02',
      },
    })
  })
})

function renderHub(props: ComponentProps<typeof RequestsSwaps> = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <RequestsSwaps initialItems={[]} {...props} />
    </QueryClientProvider>,
  )
}

describe('Lane 4 request hub runtime safeguards', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    cleanup()
  })

  it('disables New request on the fact tab with an actionable reason', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            org_id: 'org-1',
            dept_id: 'dept-1',
            person_id: 'person-1',
            permissions: [],
          }),
          { status: 200 },
        ),
      ),
    )
    vi.stubGlobal('matchMedia', () => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }))
    renderHub()
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'New request' }).hasAttribute('disabled')).toBe(false),
    )
    fireEvent.click(screen.getByRole('tab', { name: 'Person-fact approvals' }))
    const button = screen.getByRole('button', { name: 'New request' })
    expect(button.hasAttribute('disabled')).toBe(true)
    expect(screen.getByText(/cannot be created here/)).not.toBeNull()
  })

  it('closes the shared DetailsPanel and Dialog on Escape', () => {
    vi.stubGlobal('matchMedia', () => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }))
    renderHub({
      session: {
        id: 'session-1',
        orgId: 'org-1',
        personId: 'person-1',
        capabilities: [],
      },
    })
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'New request' }))
    expect(screen.getByRole('dialog', { name: 'New leave request' })).not.toBeNull()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('dialog', { name: 'New leave request' })).toBeNull()
  })

  it('normalizes /api/me person_id and permissions for request.decide gating', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            org_id: 'org-1',
            dept_id: 'dept-1',
            person_id: 'person-1',
            permissions: ['request.decide'],
          }),
          { status: 200 },
        ),
      ),
    )
    vi.stubGlobal('matchMedia', () => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }))
    renderHub({
      initialItems: [
        {
          id: 'request-1',
          stage: 'waiting',
          source: 'request',
          kind: 'leave',
          can_decide: true,
        },
      ],
    })
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'New request' }).hasAttribute('disabled')).toBe(false),
    )
    expect(screen.getByRole('button', { name: 'Approve' }).hasAttribute('disabled')).toBe(false)
  })
})
