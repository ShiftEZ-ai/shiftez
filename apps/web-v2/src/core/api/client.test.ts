import { describe, expect, it, vi, beforeEach } from 'vitest'
import { ApiError, clearSession, command, configureApi, getSessionGeneration, UnconfirmedSave } from './client'
describe('v2 API client', () => {
  beforeEach(() => { vi.restoreAllMocks(); configureApi({ baseUrl: '' }) })
  it('adds required client and idempotency headers', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{"ok":true}', { status: 200 }))
    await command('/api/commands', { value: 1 })
    const init = fetchMock.mock.calls[0][1] as RequestInit
    expect(new Headers(init.headers).get('X-Rota-Client')).toBe('web-v2')
    expect(new Headers(init.headers).get('Idempotency-Key')).toBeTruthy()
  })
  it('polls a receipt and raises UnconfirmedSave when no answer is confirmed', async () => {
    vi.useFakeTimers()
    vi.spyOn(globalThis, 'fetch').mockRejectedValue(new TypeError('network'))
    const pending = command('/api/commands', { value: 1 })
    const observed = pending.catch(error => error)
    await vi.runAllTimersAsync()
    expect(await observed).toBeInstanceOf(UnconfirmedSave)
    vi.useRealTimers()
  })
  it('clears scoped state on session clearing', () => { const before = getSessionGeneration(); clearSession(); expect(getSessionGeneration()).toBe(before + 1) })
  it('maps structured refusal errors', async () => { vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ error: { code: 'STALE_REVISION', message: 'Reload' } }), { status: 409 })); await expect(command('/api/commands', {})).rejects.toMatchObject({ refusal: { code: 'STALE_REVISION' } }) })
})
