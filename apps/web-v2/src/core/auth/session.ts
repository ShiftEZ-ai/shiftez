import { createContext, createElement, useContext, useEffect, useState, type ReactNode } from 'react'
import { CAPABILITY } from '../../contracts/types'
import { request, clearSession, requestWithSession } from '../api/client'

export type Capability = string
export type Session = {
  id: string
  generation?: number
  personId?: string
  orgId: string
  deptId?: string
  capabilities: Capability[]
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
  const capabilities = value.permissions ?? value.capabilities
  const support = value.support
  const id = stringValue(value.user_id) ?? stringValue(value.userId) ?? stringValue(value.identity_id) ?? stringValue(value.id) ?? ''
  const orgId = stringValue(value.org_id) ?? stringValue(value.orgId) ?? nestedId(organisation) ?? ''
  const deptId = stringValue(value.dept_id) ?? stringValue(value.deptId) ?? nestedId(department)
  return {
    id,
    personId: stringValue(value.person_id) ?? stringValue(value.personId),
    orgId,
    deptId,
    capabilities: Array.isArray(capabilities) ? capabilities.filter((item): item is string => typeof item === 'string') : [],
    billingOnly: Array.isArray(value.roles) && value.roles.length === 1 && value.roles[0] === CAPABILITY['ui.billing'][0],
    supportMode: Boolean(value.support_mode ?? value.supportMode ?? (support && typeof support === 'object' && ((support as SessionPayload).expires_at ?? (support as SessionPayload).active))),
    displayName: stringValue(value.display_name) ?? stringValue(value.displayName),
    email: stringValue(value.email) ?? stringValue(value.account && typeof value.account === 'object' ? (value.account as SessionPayload).email : undefined),
    phone: Boolean(value.phone),
  }
}

export async function bootstrapSession() {
  const { body, bind } = await requestWithSession<SessionPayload>('/api/me')
  const session = normalizeSession(body)
  return { ...session, generation: bind(session.orgId) }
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

export function usePhoneViewport() {
  const [phone, setPhone] = useState(() => typeof matchMedia !== 'undefined' && matchMedia('(max-width: 720px)').matches)
  useEffect(() => {
    const media = matchMedia('(max-width: 720px)')
    const onChange = () => setPhone(media.matches)
    media.addEventListener('change', onChange)
    return () => media.removeEventListener('change', onChange)
  }, [])
  return phone
}

export async function switchUiPreference(preference: 'v1' | 'v2' | 'auto') {
  return request('/api/ui-preference', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ui: preference }),
  })
}
