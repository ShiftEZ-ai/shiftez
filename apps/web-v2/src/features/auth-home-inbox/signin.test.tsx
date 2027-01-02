// @vitest-environment jsdom
import { StrictMode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { ApiError, request } from '../../core/api/client'
import { InstitutionalChoice, institutionalStart, returnDestination, takeSignInChoice } from './departments'
import { PublicFlow } from './views'

const department = { id: 'north', name: 'North' }
function refused(departments: unknown, code = 'DEPARTMENT_REQUIRED', status = 409) {
  const details = { departments, unrelated: 'discard' }
  return Response.json({ error: { code, message: 'Server refusal', details } }, { status })
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  history.replaceState(null, '', '/')
})

it('keeps only department IDs and labels from a department refusal', async () => {
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(refused([{ ...department, extra: 'discard' }]))
  const failure = await request('/auth/login').catch(error => error)
  if (!(failure instanceof ApiError)) throw new Error('Expected refusal')
  expect(failure.refusal).toEqual({
    code: 'DEPARTMENT_REQUIRED', message: 'Server refusal', departments: [department],
  })
})

it('rejects partial, duplicate or unrelated choices and keeps the refusal', async () => {
  for (const response of [
    refused([department, { id: '', name: 'South' }]), refused([department, department]),
    refused([{ id: 'south', name: 1 }]), refused([]), refused([department], 'UNKNOWN'),
    refused([department], 'DEPARTMENT_REQUIRED', 403),
  ]) {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(response)
    const failure = await request('/auth/login').catch(error => error)
    if (!(failure instanceof ApiError)) throw new Error('Expected refusal')
    expect(failure.refusal.departments).toBeUndefined()
    expect(failure.message).toBe('Server refusal')
  }
})

it('requires an explicit selection even for one choice and clears it on credential edits', async () => {
  const attempts: Array<Record<string, unknown>> = []
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (path, init) => {
    if (path === '/auth/config') return Response.json({ password_login: true })
    attempts.push(JSON.parse(String(init?.body)))
    return refused([department])
  })
  render(<QueryClientProvider client={new QueryClient()}><PublicFlow route="/auth/sign-in" /></QueryClientProvider>)
  const signIn = () => screen.getByRole('button', { name: 'Sign in' })
  const change = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } })
  change('Email', 'synthetic')
  change('Password', 'synthetic')
  for (const field of ['Email', 'Password']) {
    fireEvent.click(signIn())
    await waitFor(() => expect(attempts.at(-1)?.remember_me).toBe(false))
    const select = await screen.findByLabelText('Department')
    expect(document.activeElement).toBe(select)
    expect((signIn() as HTMLButtonElement).disabled).toBe(true)
    change('Department', department.id)
    change(field, 'edited')
    expect(screen.queryByLabelText('Department')).toBeNull()
  }
  expect(attempts).toHaveLength(2)
  expect(attempts.every(body => !('department_id' in body))).toBe(true)
})

it('removes only the callback parameter before reading any sign-in data', () => {
  history.replaceState(null, '', '/?signin_choice=synthetic%2Btest&lang=en#/inbox')
  expect(takeSignInChoice()).toBe('synthetic+test')
  expect(location.search + location.hash).toBe('?lang=en#/inbox')
  expect(takeSignInChoice()).toBeNull()
  history.replaceState(null, '', '/?signin_choice=a&signin_choice=b')
  expect(takeSignInChoice()).toBeNull()
  expect(location.search).toBe('')
})

it('requests institutional persistence only when checked', () => {
  expect(institutionalStart(false)).toBe('/auth/start?next=%23home')
  expect(institutionalStart(true)).toBe('/auth/start?next=%23home&remember_me=true')
})

it('only accepts confirmed sessions returning to the root or an in-app fragment', () => {
  const login = { expires_at: null, display_name: 'Synthetic', return_to: '/#/inbox' }
  expect(returnDestination(login)).toBe('/#/inbox')
  expect(returnDestination({ ...login, return_to: '/' })).toBe('/')
  for (const return_to of ['https://other.test', '//other.test', '/\\other.test', 'javascript:noop', '/auth/start', '']) {
    expect(() => returnDestination({ ...login, return_to })).toThrow(ApiError)
  }
  expect(() => returnDestination({ ...login, expires_at: 'invalid' })).toThrow(ApiError)
  const errorResult = { ...login, error: { code: 'REFUSED' } }
  expect(() => returnDestination(errorResult)).toThrow(ApiError)
})

it('lists once, refuses unconfirmed redemption and requires explicit cancellation', async () => {
  const calls: Array<[string, unknown]> = []
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (path, init) => {
    calls.push([String(path), init?.body && JSON.parse(String(init.body))])
    if (init?.method !== 'POST') return Response.json({ departments: [department], expires_at: '2030-01-01T00:00:00Z' })
    return Response.json({ cancelled: false })
  })
  render(<StrictMode><InstitutionalChoice continuation="synthetic+" /></StrictMode>)
  const select = await screen.findByLabelText('Department')
  const submit = screen.getByRole('button', { name: 'Continue' })
  expect((submit as HTMLButtonElement).disabled).toBe(true)
  expect(calls).toEqual([['/auth/oidc/departments?continuation=synthetic%2B', undefined]])
  fireEvent.change(select, { target: { value: department.id } })
  fireEvent.click(submit)
  expect((await screen.findByRole('alert')).textContent).toContain('Couldn’t confirm')
  expect(screen.queryByLabelText('Department')).toBeNull()
  const cancel = screen.getByRole('button', { name: 'Cancel' })
  fireEvent.click(cancel)
  await waitFor(() => expect((cancel as HTMLButtonElement).disabled).toBe(false))
  expect(screen.getByRole('alert').textContent).toContain('Couldn’t confirm')
  expect(calls.slice(1)).toEqual([
    ['/auth/oidc/department', { continuation: 'synthetic+', department_id: department.id }],
    ['/auth/oidc/cancel', { continuation: 'synthetic+' }],
  ])
})
