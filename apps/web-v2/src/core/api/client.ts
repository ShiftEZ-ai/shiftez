import { useCallback } from 'react'
import { queryClient } from '../query/client'

export type Refusal = { code: string; message: string; fields?: Record<string, string> }
export class ApiError extends Error { constructor(public status: number, public refusal: Refusal, public response?: Response) { super(refusal.message); this.name = 'ApiError' } get code() { return this.refusal.code } }
export class UnconfirmedSave extends ApiError {
  constructor(public readonly key: string, public readonly checkReceipt: () => Promise<unknown | null | undefined>) { super(0, { code: 'SAVE_UNCONFIRMED', message: 'Couldn’t confirm whether it saved. Check before trying again.' }); this.name = 'UnconfirmedSave' }
}
export type ApiClientOptions = { baseUrl?: string; sessionId?: string; orgId?: string; onScopeReset?: () => void }
let activeController = new AbortController()
let sessionGeneration = 0
let options: ApiClientOptions = {}
let sessionCsrf = ''
// Commands authenticate the cookie and its CSRF companion. Never borrow another tab's new pair.
export function requireSession(generation?: number) {
  const token = csrf()
  if (generation !== sessionGeneration || !options.sessionId || !sessionCsrf || token !== sessionCsrf) {
    throw new ApiError(401, { code: 'SESSION_CHANGED', message: 'Session changed. Reload this page before continuing.' })
  }
  return token
}
export function configureApi(next: ApiClientOptions) { options = { ...options, ...next } }
export function getSessionGeneration() { return sessionGeneration }
export function clearSession() { sessionCsrf = ''; options = { ...options, sessionId: undefined }; sessionGeneration++; activeController.abort(); activeController = new AbortController(); queryClient.clear(); try { sessionStorage.removeItem('shiftez:panel-stack') } catch {} options.onScopeReset?.() }
export function switchSession(sessionId: string, orgId?: string, token = csrf()) {
  if (sessionId === options.sessionId && token === sessionCsrf && (!orgId || orgId === options.orgId)) return
  sessionCsrf = token
  options = { ...options, sessionId, orgId }
  sessionGeneration++
  activeController.abort()
  activeController = new AbortController()
  queryClient.clear()
  try { sessionStorage.removeItem('shiftez:panel-stack') } catch {}
  options.onScopeReset?.()
}
function csrf() { return typeof document === 'undefined' ? '' : document.cookie.match(/(?:^|; )(?:__Host-rota_csrf|rota_csrf)=([^;]+)/)?.[1] ?? '' }
function refusal(status: number, body: unknown): Refusal {
  const envelope = body && typeof body === 'object' ? body as Record<string, unknown> : {}
  const error = envelope.error && typeof envelope.error === 'object' ? envelope.error as Record<string, unknown> : envelope
  const fields: Record<string, string> = {}
  if (error.fields && typeof error.fields === 'object') {
    for (const [key, message] of Object.entries(error.fields)) if (typeof message === 'string') fields[key] = message
  }
  if (error.code === 'SCHEMA_INVALID' && Array.isArray(error.details)) {
    for (const issue of error.details) {
      if (typeof issue?.field === 'string' && typeof issue.message === 'string') fields[issue.field] = issue.message
    }
  }
  return {
    code: typeof error.code === 'string' ? error.code : status === 409 ? 'STALE_REVISION' : 'HTTP_ERROR',
    message: typeof error.message === 'string' ? error.message : 'Request refused',
    fields: Object.keys(fields).length ? fields : undefined,
  }
}
async function decode(response: Response) { const text = await response.text(); try { return text ? JSON.parse(text) : undefined } catch { return text } }
export async function request<T>(path: string, init: RequestInit = {}) {
  return (await requestWithSession<T>(path, init)).body
}
type CommandScope = { generation?: number; receipts: boolean }
async function send(path: string, init: RequestInit, scope?: CommandScope) {
  const generation = sessionGeneration
  const headers = new Headers(init.headers)
  if (!headers.has('Accept')) headers.set('Accept', 'application/json')
  headers.set('X-Rota-Client', 'web-v2'); headers.set('X-Rota-Notice-Kinds', 'duty_reminder')
  if (options.sessionId) headers.set('X-Session-Id', options.sessionId)
  const token = scope ? requireSession(scope.generation) : csrf()
  if (token) headers.set('X-CSRF-Token', token)
  const response = await fetch(`${options.baseUrl ?? ''}${path}`, { ...init, headers, signal: init.signal ?? activeController.signal, credentials: 'same-origin' })
  if (!response.ok) throw new ApiError(response.status, refusal(response.status, await decode(response)), response)
  return { response, generation, token }
}
export async function requestResponse(path: string, init: RequestInit = {}) {
  return (await send(path, init)).response
}
export async function requestWithSession<T>(path: string, init: RequestInit = {}, scope?: CommandScope) {
  const { response, generation, token } = await send(path, init, scope)
  const responseSessionId = response.headers.get('X-Session-Id')
  const body = await decode(response)
  return { body: body as T, bind(orgId: string) {
    if (!responseSessionId || generation !== sessionGeneration || token !== csrf()) throw new Error('Session not confirmed')
    switchSession(responseSessionId, orgId, token)
    return sessionGeneration
  } }
}
export function isAccessDenied(error: unknown): error is ApiError {
  return error instanceof ApiError && (error.status === 401 || error.status === 403)
}
const uncertain = (error: unknown) => error instanceof TypeError || error instanceof DOMException && error.name === 'AbortError' || error instanceof ApiError && (error.status >= 500 || error.status === 0)
const delays = [1000, 2000, 4000, 8000, 15000]
export async function command<TInput, TOutput>(path: string, input: TInput, invalidate: readonly unknown[][] = [], signal?: AbortSignal, scope?: CommandScope) {
  const generation = sessionGeneration
  const key = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random()}`
  const body = JSON.stringify(input)
  try {
    const { body: result } = await requestWithSession<TOutput>(path, { method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key }, body, signal }, scope)
    if (scope && (!result || typeof result !== 'object')) throw new UnconfirmedSave(key, async () => undefined)
    invalidate.forEach(queryKey => void queryClient.invalidateQueries({ queryKey }))
    return result
  } catch (error) {
    if (scope) requireSession(scope.generation)
    if (!uncertain(error)) throw error
    if (scope && !scope.receipts) throw new UnconfirmedSave(key, async () => undefined)
    const checkReceipt = async () => {
      if (generation !== sessionGeneration) return undefined
      try {
        const receipt = await request<{ status?: string; result?: unknown }>(`/api/commands/${encodeURIComponent(key)}`, { cache: 'no-store', signal })
        return receipt?.status === 'committed' ? receipt.result : undefined
      } catch (error) {
        if (scope && isAccessDenied(error)) throw error
        return undefined
      }
    }
    for (const delay of delays) {
      await new Promise(resolve => setTimeout(resolve, delay))
      if (scope) requireSession(scope.generation)
      const receipt = await checkReceipt()
      if (generation !== sessionGeneration) break
      if (receipt != null) { invalidate.forEach(queryKey => void queryClient.invalidateQueries({ queryKey })); return receipt as TOutput }
    }
    throw new UnconfirmedSave(key, checkReceipt)
  }
}
export function useCommand<TInput, TOutput>(path: string, invalidate: readonly unknown[][] = []) { return useCallback((input: TInput, signal?: AbortSignal) => command<TInput, TOutput>(path, input, invalidate, signal), [path, invalidate]) }
