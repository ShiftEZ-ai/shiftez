import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import type {
  LoginResponse, OIDCContinuation, OIDCDepartment, OIDCDepartmentChoice,
  OIDCDepartmentChoices, OIDCDepartmentSession,
} from '../../contracts/types'
import { ApiError, readDepartments, request } from '../../core/api/client'
import { Button } from '../../ui/primitives'
import { messageOf } from './api'
import { Card } from './components'

export function institutionalStart(remember: boolean) {
  const params = new URLSearchParams({ next: '#home' })
  if (remember) params.set('remember_me', 'true')
  return '/auth/start?' + params
}

// Read once, outside React. Do not put the continuation in storage or a query key.
export function takeSignInChoice() {
  const url = new URL(location.href)
  const choices = url.searchParams.getAll('signin_choice')
  if (choices.length) {
    url.searchParams.delete('signin_choice')
    history.replaceState(history.state, '', url)
  }
  return choices.length === 1 && choices[0] ? choices[0] : null
}

function unconfirmed() {
  return new ApiError(0, { code: 'UNCONFIRMED', message: 'Couldn’t confirm this request. Try again.' })
}

function validDate(value: unknown) {
  return typeof value === 'string' && Number.isFinite(Date.parse(value))
}

export function requireLogin(login: LoginResponse) {
  if (typeof login?.display_name !== 'string' || 'error' in login ||
      (login.expires_at !== null && !validDate(login.expires_at))) {
    throw unconfirmed()
  }
}

export function returnDestination(session: OIDCDepartmentSession) {
  requireLogin(session)
  // The callback only returns the site root with an optional in-app fragment.
  const target = session.return_to
  if (typeof target !== 'string' || !(target === '/' || target.startsWith('/#'))) throw unconfirmed()
  return target
}

type FieldProps = {
  departments: OIDCDepartment[]
  value: string
  onChange: (value: string) => void
  busy: boolean
}

export function DepartmentField({ departments, value, onChange, busy }: FieldProps) {
  const id = useId()
  const select = useRef<HTMLSelectElement>(null)
  useEffect(() => { select.current?.focus() }, [departments])
  return (
    <div className="grid min-w-0 gap-1">
      <label htmlFor={id}>Department</label>
      <select id={id} ref={select} className="v2-input min-w-0" required disabled={busy}
        value={value} onChange={event => onChange(event.currentTarget.value)}>
        <option value="" disabled hidden>Choose a department</option>
        {departments.map(row => <option value={row.id} key={row.id} dir="auto">{row.name}</option>)}
      </select>
    </div>
  )
}

async function listDepartments(continuation: string) {
  const params = new URLSearchParams({ continuation })
  const reply = await request<OIDCDepartmentChoices>('/auth/oidc/departments?' + params, { cache: 'no-store' })
  const departments = readDepartments(reply?.departments)
  if (!departments || 'error' in reply || !validDate(reply.expires_at)) {
    throw unconfirmed()
  }
  return departments
}

function post<T>(path: string, body: OIDCContinuation | OIDCDepartmentChoice) {
  return request<T>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
}

export function InstitutionalChoice({ continuation }: { continuation: string }) {
  const [departments, setDepartments] = useState<OIDCDepartment[]>()
  const [selected, setSelected] = useState('')
  const [error, setError] = useState('')
  const [pending, setPending] = useState<'choose' | 'cancel' | 'restart'>()
  const listing = useRef<Promise<OIDCDepartment[]> | null>(null)
  const busy = !!pending
  const allowed = departments?.some(row => row.id === selected)

  useEffect(() => {
    let active = true
    listing.current ??= listDepartments(continuation)
    listing.current.then(rows => {
      if (active) setDepartments(rows)
    }, cause => {
      if (active) setError(messageOf(cause))
    })
    return () => { active = false }
  }, [continuation])

  async function choose(event: FormEvent) {
    event.preventDefault()
    if (busy || !allowed || error) return
    setPending('choose')
    try {
      const session = await post<OIDCDepartmentSession>('/auth/oidc/department', {
        continuation, department_id: selected,
      } satisfies OIDCDepartmentChoice)
      // A fragment-only navigation would keep the previous document and session.
      history.replaceState(null, '', returnDestination(session))
      location.reload()
    } catch (cause) {
      setError(messageOf(cause))
      setPending(undefined)
    }
  }

  async function cancel(action: 'cancel' | 'restart') {
    if (busy) return
    setPending(action)
    try {
      const result = await post<{ cancelled: boolean }>('/auth/oidc/cancel', { continuation })
      if (result?.cancelled !== true || 'error' in result) throw unconfirmed()
      location.replace(action === 'restart' ? institutionalStart(false) : '/')
    } catch (cause) {
      setError(messageOf(cause))
      setPending(undefined)
    }
  }

  return (
    <main className="mx-auto grid min-h-screen max-w-md grid-cols-1 content-center gap-5 px-4">
      <Card title="Choose a department">
        <form className="grid grid-cols-1 gap-3" onSubmit={choose}>
          {error ? (
            <>
              <p role="alert" className="wrap-anywhere text-sm text-err">{error}</p>
              <Button variant="primary" autoFocus disabled={busy} busy={pending === 'restart'}
                onClick={() => cancel('restart')}>Sign in again</Button>
            </>
          ) : departments ? (
            <>
              <DepartmentField departments={departments} value={selected} onChange={setSelected} busy={busy} />
              <Button type="submit" variant="primary" disabled={busy || !allowed} busy={pending === 'choose'}>
                {pending === 'choose' ? 'Signing in…' : 'Continue'}
              </Button>
            </>
          ) : <p role="status">Loading departments…</p>}
          <Button disabled={busy} busy={pending === 'cancel'} onClick={() => cancel('cancel')}>Cancel</Button>
        </form>
      </Card>
    </main>
  )
}
