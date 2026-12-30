// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { RequestForm, localDateLabel } from './forms'

describe('Lane 4 request forms', () => {
  afterEach(() => cleanup())
  it('formats a date in the selected IANA timezone without using a native date control', () => {
    expect(localDateLabel('2026-03-08', 'Europe/London')).toBe('8 Mar 2026')
    render(<RequestForm kind="wish" balances={[]} swapOptions={{}} session={{ personId: 'person-1' }} onSubmit={vi.fn()} onCancel={vi.fn()} />)
    expect(screen.getByRole('textbox', { name: 'First preference date' }).getAttribute('type')).toBe('text')
    expect(screen.queryByDisplayValue('2026-03-08')).toBeNull()
  })

  it('shows an inline range error and required or optional labels before submitting', async () => {
    const onSubmit = vi.fn()
    render(<RequestForm kind="wish" balances={[]} swapOptions={{}} session={{ personId: 'person-1' }} onSubmit={onSubmit} onCancel={vi.fn()} />)
    expect(screen.getAllByText('(required)').length).toBeGreaterThan(0)
    expect(screen.getAllByText('(optional)').length).toBeGreaterThan(0)
    fireEvent.change(screen.getByRole('textbox', { name: 'First preference date' }), { target: { value: '2026-03-08' } })
    fireEvent.change(screen.getByRole('textbox', { name: 'Last preference date (included)' }), { target: { value: '2026-03-01' } })
    fireEvent.click(screen.getByRole('button', { name: 'Submit wish' }))
    expect(await screen.findByText('End date must be on or after the start date.')).not.toBeNull()
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('submits a contract-shaped wish through the command callback', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    render(<RequestForm kind="wish" balances={[]} swapOptions={{}} session={{ personId: 'person-1' }} onSubmit={onSubmit} onCancel={vi.fn()} />)
    fireEvent.change(screen.getByRole('textbox', { name: 'First preference date' }), { target: { value: '2026-03-01' } })
    fireEvent.change(screen.getByRole('textbox', { name: 'Last preference date (included)' }), { target: { value: '2026-03-02' } })
    fireEvent.click(screen.getByRole('button', { name: 'Submit wish' }))
    await waitFor(() => expect(onSubmit).toHaveBeenCalledOnce())
    expect(onSubmit.mock.calls[0][0]).toMatchObject({ kind: 'wish.create', payload: { person_id: 'person-1', kind: 'prefer_off', first_day: '2026-03-01', last_day: '2026-03-02' } })
  })
})
