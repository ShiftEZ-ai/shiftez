import { createContext, createElement, useContext, useEffect, useState, type ReactNode } from 'react'
import { ROLE_NAMES } from '../../contracts/types'
import type { ApiPath, UiPreferenceInput } from '../../contracts/openapi'
import { request, clearSession, getLatestSessionId, getSessionSignal, switchSession } from '../api/client'

export type Capability = string
export type Session = {
  id: string
  personId?: string
  orgId: string
  deptId?: string
  capabilities: Capability[]
  roles?: (typeof ROLE_NAMES)[number][]
  billingOnly?: boolean
  supportMode?: boolean
  displayName?: string
  email?: string
  phone?: boolean
}

type SessionPayload = Record<string, unknown>
type SessionContextValue = {
  session?: Session
  status: 'loading' | 'authenticated' | 'unauthenticated'
}

const SessionContext = createContext<SessionContextValue>({ status: 'unauthenticated' })
const stringValue = (value: unknown) => typeof value === 'string' ? value : undefined
const nestedId = (value: unknown) => value && typeof value === 'object' ? stringValue((value as Record<string, unknown>).id) : undefined

export function normalizeSession(payload: unknown): Session {
  const value = payload && typeof payload === 'object' ? payload as SessionPayload : {}
  const organisation = value.organisation ?? value.organization
  const department = value.department
  const roles = value.roles
  const capabilities = value.permissions ?? value.capabilities
  const support = value.support && typeof value.support === 'object' ? value.support as SessionPayload : undefined
  const id = stringValue(value.user_id) ?? stringValue(value.userId) ?? stringValue(value.identity_id) ?? stringValue(value.id) ?? ''
  const orgId = stringValue(value.org_id) ?? stringValue(value.orgId) ?? nestedId(organisation) ?? ''
  const deptId = stringValue(value.dept_id) ?? stringValue(value.deptId) ?? nestedId(department)
  return {
    id,
    personId: stringValue(value.person_id) ?? stringValue(value.personId),
    orgId,
    deptId,
    roles: Array.isArray(roles) ? ROLE_NAMES.filter(role => roles.includes(role)) : [],
    capabilities: Array.isArray(capabilities) ? capabilities.filter((item): item is string => typeof item === 'string') : [],
    billingOnly: Boolean(value.billing_only ?? value.billingOnly),
    supportMode: Boolean(value.support_mode ?? value.supportMode ?? support?.active ?? support?.expires_at),
    displayName: stringValue(value.display_name) ?? stringValue(value.displayName),
    email: stringValue(value.email) ?? stringValue(value.account && typeof value.account === 'object' ? (value.account as SessionPayload).email : undefined),
    phone: Boolean(value.phone),
  }
}

export async function bootstrapSession() {
  const session = normalizeSession(await request<SessionPayload>('/api/me'))
  switchSession(getLatestSessionId() ?? session.id, session.orgId)
  return session
}

export function SessionProvider({ value, status, children }: { value?: Session; status?: SessionContextValue['status']; children: ReactNode }) {
  return createElement(SessionContext.Provider, { value: { session: value, status: status ?? (value ? 'authenticated' : 'unauthenticated') } }, children)
}

export function useSession() {
  return useContext(SessionContext)
}

export function can(session: Session | undefined, capability: Capability) {
  return !!session?.capabilities.includes(capability)
}

export async function signOut() {
  try {
    await request('/auth/logout', { method: 'POST' })
  } finally {
    clearSession()
  }
}

export function usePhoneViewport(billingOnly = false) {
  const [phone, setPhone] = useState(() => typeof matchMedia !== 'undefined' && matchMedia('(max-width: 720px)').matches)
  useEffect(() => {
    const media = matchMedia('(max-width: 720px)')
    const onChange = () => setPhone(media.matches)
    media.addEventListener('change', onChange)
    return () => media.removeEventListener('change', onChange)
  }, [])
  return phone && !billingOnly
}

export async function switchUiPreference(preference: UiPreferenceInput['ui']) {
  return request('/api/ui-preference' satisfies ApiPath, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ui: preference }),
  })
}

const classicImports = {
  requests: '/#requests?import=excel',
  availability: '/#system/bulk?list=availability&import=excel',
  rotations: '/#system/bulk?list=rotations&import=excel',
  bulk: '/#system/bulk',
} as const
export type ClassicImport = keyof typeof classicImports

type ClassicDestination = { id: string; day: string; changes: boolean } | { swapId: string } | { excel: ClassicImport }

function classicUrl(destination?: ClassicDestination) {
  if (!destination) return '/'
  if ('excel' in destination) return classicImports[destination.excel]
  if ('swapId' in destination) return `/#requests?open=${encodeURIComponent(destination.swapId)}`
  return `/#schedule/week/${encodeURIComponent(destination.day)}?edit=none&source=${encodeURIComponent(destination.id)}${destination.changes ? '&panel=changes' : ''}`
}

export async function switchToClassic(destination?: ClassicDestination) {
  const session = getSessionSignal()
  await switchUiPreference('v1')
  if (session.aborted) return
  const url = classicUrl(destination)
  // At the feature-flagged root, a hash-only navigation would keep the v2 shell alive.
  if (window.location.pathname === '/') {
    window.history.replaceState(null, '', url)
    window.location.reload()
  } else window.location.assign(url)
}
