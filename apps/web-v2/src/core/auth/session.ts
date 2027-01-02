import { createContext, createElement, useContext, useEffect, useState, type ReactNode } from 'react'
import { request, clearSession, getLatestSessionId, switchSession } from '../api/client'

export type Capability = string
export type Session = {
  id: string
  personId?: string
  orgId: string
  deptId?: string
  capabilities: Capability[]
  billingOnly?: boolean
  supportMode?: boolean
  supportScope?: { organisation?: string; department?: string; timeZone?: string; expiresAt?: string }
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
const nestedString = (value: unknown, field: string) => value && typeof value === 'object' ? stringValue((value as SessionPayload)[field]) : undefined

export function normalizeSession(payload: unknown): Session {
  const value = payload && typeof payload === 'object' ? payload as SessionPayload : {}
  const organisation = value.organisation ?? value.organization
  const department = value.department
  const capabilities = value.permissions ?? value.capabilities
  const support = value.support
  const id = stringValue(value.user_id) ?? stringValue(value.userId) ?? stringValue(value.identity_id) ?? stringValue(value.id) ?? ''
  const orgId = stringValue(value.org_id) ?? stringValue(value.orgId) ?? nestedString(organisation, 'id') ?? ''
  const deptId = stringValue(value.dept_id) ?? stringValue(value.deptId) ?? nestedString(department, 'id')
  const expiresAt = nestedString(support, 'expires_at')
  const supportMode = Boolean(expiresAt || (value.support_mode ?? value.supportMode ?? (support && typeof support === 'object' && (support as SessionPayload).active)))
  return {
    id,
    personId: stringValue(value.person_id) ?? stringValue(value.personId),
    orgId,
    deptId,
    capabilities: Array.isArray(capabilities) ? capabilities.filter((item): item is string => typeof item === 'string') : [],
    billingOnly: Boolean(value.billing_only ?? value.billingOnly),
    supportMode,
    supportScope: supportMode ? {
      organisation: nestedString(organisation, 'name'),
      department: nestedString(department, 'name'),
      timeZone: nestedString(organisation, 'timezone'),
      expiresAt,
    } : undefined,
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

export async function switchUiPreference(preference: 'v1' | 'v2' | 'auto') {
  return request('/api/ui-preference', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ui: preference }),
  })
}
