import { useEffect, useRef, useState, type FormEvent } from 'react'
import {
  INVITE_FIELDS, ROLE_GRANT_PERMISSIONS, ROLE_LABELS, ROLE_NAMES, type AccountInvite,
} from '../../contracts/types'
import * as api from '../../core/api/client'
import { can, type Session } from '../../core/auth/session'
import { canReadAccess } from '../../routes/manifest'
import { Bdi } from '../../ui/clinical'
import { Button, Input } from '../../ui/primitives'
import { CollectionPage } from '../../ui/shared/CollectionPage'
import { DataTable } from '../../ui/shared/DataTable'

type Role = typeof ROLE_NAMES[number]
type Identity = { id: string; display_name: string; disabled: boolean }
type SignIn = Pick<Identity, 'id' | 'display_name'> & { status: string }
type Directory = { people: SignIn[]; enabled: boolean }
type InviteCommand = { kind: 'account.invite'; payload: AccountInvite }
type InviteResult = { one_time_link?: string }

// Until the authenticated client lands, an unbound session must never load or send.
type AccessSession = Session & { generation?: number }
const scoped: {
  requireSession?: (generation: number) => void
  command: (path: string, input: InviteCommand, invalidate: [], signal: undefined,
    scope: { generation: number; receipts: false }) => Promise<InviteResult>
} = api

function current(session: AccessSession) {
  if (session.generation === undefined || !scoped.requireSession) throw new Error('Session not confirmed')
  scoped.requireSession(session.generation)
  return session.generation
}

async function directory(session: AccessSession): Promise<Directory> {
  current(session)
  const data = await api.request<{
    identities: Identity[]
    accounts_enabled?: boolean
    accounts?: Record<string, { accepted_at: string | null; invite_open: boolean }>
  }>(
    '/api/access', { cache: 'no-store' },
  )
  current(session)
  // Keep only the projected sign-in fields. Never search account metadata or infer
  // extra identities from bindings, including those outside the visible directory.
  const people = data.identities.map(({ id, display_name, disabled }) => {
    if (!id || typeof id !== 'string' || typeof display_name !== 'string' || typeof disabled !== 'boolean') {
      throw new Error('Invalid sign-in')
    }
    const account = data.accounts?.[id]
    const status = disabled ? 'Disabled' : account?.accepted_at === null
      ? account.invite_open ? 'Invited' : 'Awaiting invitation'
      : 'Enabled'
    return { id, display_name, status }
  })
  return { people, enabled: data.accounts_enabled === true }
}

const fields = [
  ['display_name', 'Display name'], ['email', 'Email'], ['username', 'Sign-in name'], ['reason', 'Reason'],
] as const
type Field = typeof fields[number][0]

function validate(name: Field, value: string) {
  const rule = INVITE_FIELDS[name]
  if (!value) return 'Required'
  if ('minLength' in rule && value.length < rule.minLength) return `Enter at least ${rule.minLength} characters.`
  if ('maxLength' in rule && value.length > rule.maxLength) return `Use at most ${rule.maxLength} characters.`
  if ('pattern' in rule && !new RegExp(rule.pattern).test(value)) {
    return name === 'email' ? 'Enter a full email address.' : 'Start with a lowercase letter or number. Use lowercase letters, numbers, dots, dashes or underscores.'
  }
}

function InviteForm({ roles, onSubmit, onCancel }: {
  roles: Role[]
  onSubmit: (payload: AccountInvite) => Promise<api.Refusal | undefined>
  onCancel: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [errors, setErrors] = useState<Record<string, string>>({})
  const form = useRef<HTMLFormElement>(null)
  const submitting = useRef(false)
  useEffect(() => {
    const first = form.current?.querySelector<HTMLElement>('[aria-invalid="true"]')
    if (submitting.current && !busy) {
      submitting.current = false
      first?.focus()
    }
  }, [errors, busy])

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    submitting.current = true
    const data = new FormData(event.currentTarget)
    const value = (key: Field) => String(data.get(key) ?? '').trim()
    const selected = roles.find(role => role === data.get('role'))
    const invalid: Record<string, string> = {}
    for (const [key] of fields) {
      const problem = validate(key, value(key))
      if (problem) invalid[key] = problem
    }
    if (!selected || Object.keys(invalid).length) {
      if (!selected) invalid.role = 'Choose a role.'
      setErrors(invalid)
      return
    }
    setBusy(true)
    setErrors({})
    const refusal = await onSubmit({
      display_name: value('display_name'), email: value('email'), username: value('username'),
      reason: value('reason'), roles: [selected],
    })
    if (refusal) {
      setErrors({ ...refusal.fields, form: refusal.message })
      setBusy(false)
    }
  }

  return <form ref={form} noValidate autoComplete="off" onSubmit={submit} aria-label="Invite person" data-private="">
    <fieldset disabled={busy} className="grid max-w-2xl gap-4 md:grid-cols-2">
      {fields.map(([key, label]) => <div className="grid gap-1" key={key}>
        <label htmlFor={key}>{label}</label>
        <Input id={key} name={key} required autoFocus={key === 'display_name'} type={key === 'email' ? 'email' : 'text'}
          aria-invalid={!!errors[key]} aria-describedby={errors[key] ? key + '-error' : undefined}
          onBlur={event => {
            const value = event.target.value.trim()
            if (value) setErrors(previous => ({ ...previous, [key]: validate(key, value) ?? '' }))
          }} />
        {errors[key] && <span className="text-sm text-err" id={key + '-error'}>{errors[key]}</span>}
      </div>)}
      <div className="grid gap-1">
        <label htmlFor="role">Access role</label>
        <select className="v2-input" id="role" name="role" required defaultValue=""
          aria-invalid={!!errors.role} aria-describedby={errors.role ? 'role-error' : undefined}>
          <option value="" disabled>Choose a role</option>
          {roles.map(role => <option key={role} value={role}>{ROLE_LABELS[role]}</option>)}
        </select>
        {errors.role && <span id="role-error" className="text-sm text-err">{errors.role}</span>}
      </div>
    </fieldset>
    {errors.form && <p role="alert" className="mt-3 text-err">{errors.form}</p>}
    <div className="mt-4 flex gap-2">
      <Button type="submit" variant="primary" busy={busy}>{busy ? 'Creating…' : 'Create invitation'}</Button>
      <Button disabled={busy} onClick={onCancel}>Cancel</Button>
    </div>
  </form>
}

const reload = 'Access changed. Reload the page to continue.'
const uncertain = 'Invitation not confirmed. Check People & roles before inviting again.'

function People({ session }: { session: AccessSession }) {
  const [data, setData] = useState<Directory>()
  const [search, setSearch] = useState('')
  const [editing, setEditing] = useState(false)
  const [failure, setFailure] = useState('')
  const [link, setLink] = useState('')
  const [refresh, setRefresh] = useState(0)
  const sending = useRef(false)
  const blocked = useRef(false)
  function stop(message: string) {
    blocked.current = true
    setData(undefined)
    setLink('')
    setEditing(false)
    setFailure(message)
  }

  useEffect(() => {
    let live = true
    const check = () => {
      try { current(session) } catch { stop(reload) }
    }
    const leave = () => stop(reload)
    window.cookieStore?.addEventListener('change', check)
    window.addEventListener('focus', check)
    window.addEventListener('pagehide', leave)
    document.addEventListener('visibilitychange', check)
    void directory(session).then(result => {
      if (live && !blocked.current) setData(result)
    }).catch(() => {
      if (live) stop('Could not load sign-ins. Reload to check your access.')
    })
    return () => {
      live = false
      window.cookieStore?.removeEventListener('change', check)
      window.removeEventListener('focus', check)
      window.removeEventListener('pagehide', leave)
      document.removeEventListener('visibilitychange', check)
    }
  }, [session, refresh])

  const admin = can(session, 'role.grant') && !session.supportMode
  const roles = ROLE_NAMES.filter(role => can(session, ROLE_GRANT_PERMISSIONS[role]))
  async function invite(payload: AccountInvite): Promise<api.Refusal | undefined> {
    if (sending.current || blocked.current || !admin || !data?.enabled) return
    sending.current = true
    try {
      const generation = current(session)
      // A receipt deliberately omits the one-time credential. Never poll or resubmit.
      const result = await scoped.command('/api/commands', { kind: 'account.invite', payload },
        [], undefined, { generation, receipts: false })
      current(session)
      if (blocked.current) return
      const url = result?.one_time_link
      if (typeof url !== 'string' || !url.startsWith(location.origin + '/invite/') ||
          !/^\/invite\/[\w-]+$/.test(url.slice(location.origin.length))) {
        stop(uncertain)
        return
      }
      setData(undefined)
      setEditing(false)
      setLink(url)
    } catch (error) {
      try { current(session) } catch { stop(reload); return }
      if (error instanceof api.ApiError) {
        if (error.status === 401 || error.status === 403) { stop(reload); return }
        if (error.status === 422 || error.code === 'USERNAME_TAKEN' || error.code === 'INVITATION_DOMAIN') {
          return error.refusal
        }
      }
      stop(uncertain)
    } finally {
      sending.current = false
    }
  }

  if (failure) return <p role="alert" className="text-err">{failure}</p>
  if (link) return <CollectionPage title="Invitation link">
    <div className="grid max-w-2xl gap-3" data-private="">
      <p>Share this link privately. It won’t appear again.</p>
      <Input aria-label="One-time link" autoComplete="off" readOnly autoFocus value={link}
        onFocus={event => event.target.select()} />
      <div><Button variant="primary" onClick={() => { setLink(''); setRefresh(value => value + 1) }}>Done</Button></div>
    </div>
  </CollectionPage>
  if (editing) return <CollectionPage title="Invite person">
    <InviteForm roles={roles} onSubmit={invite} onCancel={() => setEditing(false)} />
  </CollectionPage>
  const filtered = data?.people.filter(person => person.display_name.toLowerCase().includes(search.trim().toLowerCase()))
  return <CollectionPage title="People & roles"
    actions={admin && data?.enabled && <Button variant="primary" onClick={() => setEditing(true)}>Invite person</Button>}
    search={data && <Input aria-label="Search People & roles" placeholder="Search" value={search}
      onChange={event => setSearch(event.target.value)} />}>
    {admin && data && !data.enabled && <p role="status">Invitations are disabled for this installation.</p>}
    {!filtered ? <p role="status">Loading sign-ins…</p> : !filtered.length ? <p>No matching sign-ins</p> :
      <DataTable data={filtered} getRowId={person => person.id} columns={[
        { accessorKey: 'display_name', header: 'Name', cell: ({ row }) => <Bdi>{row.original.display_name}</Bdi> },
        { accessorKey: 'status', header: 'Sign-in' },
      ]} />}
  </CollectionPage>
}

export function AccessPeople({ session }: { session?: AccessSession }) {
  if (!session || session.phone || !canReadAccess(session.capabilities)) return <p role="alert">Access unavailable.</p>
  const key = [session.generation, session.orgId, session.deptId, session.id, session.supportMode, session.capabilities]
  return <People key={JSON.stringify(key)} session={session} />
}
