import { useCallback } from 'react'
import type { OIDCDepartment } from '../../contracts/types'
import { queryClient } from '../query/client'

export type Refusal = { code: string; message: string; fields?: Record<string, string>; departments?: OIDCDepartment[] }
export class ApiError extends Error { constructor(public status: number, public refusal: Refusal, public response?: Response) { super(refusal.message); this.name = 'ApiError' } get code() { return this.refusal.code } }
export class UnconfirmedSave extends ApiError {
  constructor(public readonly key: string, public readonly checkReceipt: () => Promise<unknown | null | undefined>) { super(0, { code: 'SAVE_UNCONFIRMED', message: 'Couldn’t confirm whether it saved. Check before trying again.' }); this.name = 'UnconfirmedSave' }
}
export type ApiClientOptions = { baseUrl?: string; sessionId?: string; orgId?: string; onScopeReset?: () => void }
let activeController = new AbortController()
let sessionGeneration = 0
let options: ApiClientOptions = {}
let latestSessionId: string | undefined
export function getLatestSessionId() { return latestSessionId }
export function configureApi(next: ApiClientOptions) { options = { ...options, ...next } }
export function getSessionGeneration() { return sessionGeneration }
export function clearSession() { options = { ...options, sessionId: undefined }; sessionGeneration++; activeController.abort(); activeController = new AbortController(); queryClient.clear(); try { sessionStorage.removeItem('shiftez:panel-stack') } catch {} options.onScopeReset?.() }
export function switchSession(sessionId: string, orgId?: string) {
  if (sessionId === options.sessionId && (!orgId || orgId === options.orgId)) return
  options = { ...options, sessionId, orgId }
  sessionGeneration++
  activeController.abort()
  activeController = new AbortController()
  queryClient.clear()
  try { sessionStorage.removeItem('shiftez:panel-stack') } catch {}
  options.onScopeReset?.()
}
function csrf() { return typeof document === 'undefined' ? '' : document.cookie.match(/(?:^|; )(?:__Host-rota_csrf|rota_csrf)=([^;]+)/)?.[1] ?? '' }
export function readDepartments(value: unknown): OIDCDepartment[] | undefined {
  if (!Array.isArray(value) || !value.length) return
  const ids = new Set<string>()
  const departments: OIDCDepartment[] = []
  for (const row of value) {
    if (typeof row?.id !== 'string' || !row.id.trim() || ids.has(row.id) ||
        typeof row.name !== 'string' || !row.name.trim()) return
    ids.add(row.id)
    departments.push({ id: row.id, name: row.name })
  }
  return departments
}

function refusal(status: number, body: unknown): Refusal {
  const envelope = body && typeof body === 'object' ? body as Record<string, unknown> : {}
  const error = envelope.error && typeof envelope.error === 'object' ? envelope.error as Record<string, unknown> : envelope
  const details = error.details
  return {
    code: typeof error.code === 'string' ? error.code : status === 409 ? 'STALE_REVISION' : 'HTTP_ERROR',
    message: typeof error.message === 'string' ? error.message : 'Request refused',
    fields: typeof error.fields === 'object' && error.fields ? error.fields as Record<string, string> : undefined,
    departments: status === 409 && error.code === 'DEPARTMENT_REQUIRED' &&
      details && typeof details === 'object' && 'departments' in details
      ? readDepartments(details.departments) : undefined,
  }
}
async function decode(response: Response) { const text = await response.text(); try { return text ? JSON.parse(text) : undefined } catch { return text } }
export async function request<T>(path: string, init: RequestInit = {}) {
  const headers = new Headers(init.headers)
  headers.set('Accept', 'application/json'); headers.set('X-Rota-Client', 'web-v2'); headers.set('X-Rota-Notice-Kinds', 'duty_reminder')
  if (options.sessionId) headers.set('X-Session-Id', options.sessionId)
  const token = csrf(); if (token) headers.set('X-CSRF-Token', token)
  const response = await fetch(`${options.baseUrl ?? ''}${path}`, { ...init, headers, signal: init.signal ?? activeController.signal, credentials: 'same-origin' })
  const responseSessionId = response.headers.get('X-Session-Id')
  if (responseSessionId) latestSessionId = responseSessionId
  const body = await decode(response)
  if (!response.ok) throw new ApiError(response.status, refusal(response.status, body), response)
  return body as T
}
const uncertain = (error: unknown) => error instanceof TypeError || error instanceof DOMException && error.name === 'AbortError' || error instanceof ApiError && (error.status >= 500 || error.status === 0)
const delays = [1000, 2000, 4000, 8000, 15000]
export async function command<TInput, TOutput>(path: string, input: TInput, invalidate: readonly unknown[][] = [], signal?: AbortSignal) {
  const key = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random()}`
  const body = JSON.stringify(input)
  try {
    const result = await request<TOutput>(path, { method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key }, body, signal })
    invalidate.forEach(queryKey => void queryClient.invalidateQueries({ queryKey }))
    return result
  } catch (error) {
    if (!uncertain(error)) throw error
    const checkReceipt = async () => {
      try { return await request<{ status?: string; result?: unknown }>(`/api/commands/${encodeURIComponent(key)}`, { cache: 'no-store', signal }).then(receipt => receipt?.status === 'committed' ? receipt.result : null) } catch { return undefined }
    }
    for (const delay of delays) {
      await new Promise(resolve => setTimeout(resolve, delay))
      const receipt = await checkReceipt()
      if (receipt !== undefined) { if (receipt !== null) invalidate.forEach(queryKey => void queryClient.invalidateQueries({ queryKey })); return receipt as TOutput }
    }
    throw new UnconfirmedSave(key, checkReceipt)
  }
}
export function useCommand<TInput, TOutput>(path: string, invalidate: readonly unknown[][] = []) { return useCallback((input: TInput, signal?: AbortSignal) => command<TInput, TOutput>(path, input, invalidate, signal), [path, invalidate]) }
