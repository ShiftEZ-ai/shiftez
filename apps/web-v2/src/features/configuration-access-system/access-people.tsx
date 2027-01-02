import { useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react'
import {
  CAPABILITY, EXPLICIT_ROLES, INVITE_FIELDS, ROLE_GRANT_PERMISSIONS, ROLE_LABELS, ROLE_NAMES, type AccountInvite, type RoleInput,
} from '../../contracts/types'
import * as api from '../../core/api/client'
import { can, type Session } from '../../core/auth/session'
import { canReadAccess } from '../../routes/manifest'
import { Bdi } from '../../ui/clinical'
import { Button, Input } from '../../ui/primitives'
import { CollectionPage } from '../../ui/shared/CollectionPage'
import { DataTable } from '../../ui/shared/DataTable'

type Role = RoleInput['role']
const protectedRoles = new Set<Role>(EXPLICIT_ROLES)
const billing = CAPABILITY['ui.billing'][0]
type Identity = { id: string; display_name: string; disabled: boolean }
type SignIn = Pick<Identity, 'id' | 'display_name'> & { status: string; username?: string }
type Directory = { people: SignIn[]; enabled: boolean }
type AccessCommand = { kind: 'account.invite'; payload: AccountInvite } | { kind: 'role.grant'; payload: RoleInput }
type Change = AccountInvite | Pick<RoleInput, 'role' | 'reason'>

// Until the authenticated client lands, an unbound session must never load or send.
type AccessSession = Session & { generation?: number }
const scoped: {
  requireSession?: (generation: number) => void
  command: (path: string, input: AccessCommand, invalidate: [], signal: undefined,
    scope: { generation: number; receipts: false }) => Promise<{ one_time_link?: string }>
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
    bindings?: { identity_id: string; role: Role; history_state: string }[]
    accounts?: Record<string, { username: string; accepted_at: string | null; invite_open: boolean }>
  }>('/api/access', { cache: 'no-store' })
  current(session)
  // Offer only a first role. Never infer identities from bindings or search account metadata.
  const bound = new Map<string, string[]>()
  for (const { identity_id, role, history_state } of data.bindings ?? []) {
    const labels = bound.get(identity_id) ?? []
    if (history_state === 'current' && ROLE_NAMES.includes(role)) labels.push(ROLE_LABELS[role])
    bound.set(identity_id, labels)
  }
  const people = data.identities.map(({ id, display_name, disabled }) => {
    if (!id || typeof id !== 'string' || typeof display_name !== 'string' || typeof disabled !== 'boolean') {
      throw new Error('Invalid sign-in')
    }
    const account = data.accounts?.[id]
    const accepted = typeof account?.accepted_at === 'string' && Number.isFinite(Date.parse(account.accepted_at))
    const status = disabled ? 'Disabled' : accepted ? 'Accepted' : account?.accepted_at === null
      ? account.invite_open ? 'Pending acceptance' : 'Awaiting invitation'
      : 'Enabled'
    const username = !disabled && accepted && Array.isArray(data.bindings) && !bound.has(id) &&
      typeof account.username === 'string' && validate('username', account.username) === undefined
      ? account.username : undefined
    return { id, display_name, status: [status, ...(bound.get(id) ?? [])].join(' · '), username }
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

function AccessForm({ roles, target, onSubmit, onCancel }: {
  target?: SignIn
  roles: Role[]
  onSubmit: (payload: Change) => Promise<api.Refusal | undefined>
  onCancel: () => void
}) {
  const [busy, setBusy] = useState(false)
  const action = target ? 'Confirm grant' : 'Create invitation'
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
    for (const [key] of visibleFields) {
      const problem = validate(key, value(key))
      if (problem) invalid[key] = problem
    }
    if ((target || data.get('role') !== '') && !selected) invalid.role = 'Choose a role.'
    if (Object.keys(invalid).length) return setErrors(invalid)
    setBusy(true)
    setErrors({})
    const refusal = await onSubmit(target && selected ? { role: selected, reason: value('reason') } : {
      display_name: value('display_name'), email: value('email'), username: value('username'),
      reason: value('reason'), roles: selected ? [selected] : [],
    })
    if (refusal) {
      setErrors({ ...refusal.fields, form: refusal.message })
      setBusy(false)
    }
  }

  const visibleFields = target ? fields.filter(([key]) => key === 'reason') : fields
  return <form ref={form} noValidate autoComplete="off" onSubmit={submit} aria-label={target ? 'Give a role' : 'Invite person'} data-private="">
    {target && <p className="mb-3">Give access from today to <Bdi>{target.display_name}</Bdi> (<Bdi>{target.username}</Bdi>)</p>}
    <fieldset disabled={busy} className="grid max-w-2xl gap-4 md:grid-cols-2">
      {visibleFields.map(([key, label]) => <div className="grid gap-1" key={key}>
        <label htmlFor={key}>{label}</label>
        <Input id={key} name={key} required autoFocus={key === visibleFields[0][0]} type={key === 'email' ? 'email' : 'text'}
          aria-invalid={!!errors[key]} aria-describedby={errors[key] ? key + '-error' : undefined}
          onBlur={event => {
            const value = event.target.value.trim()
            if (value) setErrors(previous => ({ ...previous, [key]: validate(key, value) ?? '' }))
          }} />
        {errors[key] && <span className="text-sm text-err" id={key + '-error'}>{errors[key]}</span>}
      </div>)}
      <div className="grid gap-1">
        <label htmlFor="role">Access role</label>
        <select className="v2-input" id="role" name="role" required={!!target} defaultValue=""
          aria-invalid={!!errors.role} aria-describedby={errors.role ? 'role-error' : undefined}>
          <option value="" disabled={!!target}>{target ? 'Choose a role' : 'No role — assign after acceptance'}</option>
          {roles.map(role => <option key={role} value={role}>{ROLE_LABELS[role]}</option>)}
        </select>
        {errors.role && <span id="role-error" className="text-sm text-err">{errors.role}</span>}
      </div>
    </fieldset>
    {errors.form && <p role="alert" className="mt-3 text-err">{errors.form}</p>}
    <div className="mt-4 flex gap-2">
      <Button type="submit" variant="primary" busy={busy}>{busy ? target ? 'Granting…' : 'Creating…' : action}</Button>
      <Button disabled={busy} onClick={onCancel}>Cancel</Button>
    </div>
  </form>
}

const reload = 'Access changed. Reload the page to continue.'
const uncertain = 'Invitation not confirmed. Check People & roles before inviting again.'

function People({ session }: { session: AccessSession }) {
  const [data, setData] = useState<Directory>()
  const [search, setSearch] = useState('')
  const [editing, setEditing] = useState<'invite' | SignIn>()
  const [failure, setFailure] = useState('')
  const [link, setLink] = useState('')
  const [refresh, setRefresh] = useState(0)
  const sending = useRef(false)
  const blocked = useRef(false)
  // Leaving during the final access check must cancel the pending grant.
  useLayoutEffect(() => {
    blocked.current = false
    return () => { blocked.current = true }
  }, [])
  function clearForm() {
    setData(undefined)
    setEditing(undefined)
    setLink('')
  }
  function refreshPeople() {
    clearForm()
    setRefresh(value => value + 1)
  }
  function stop(message: string): undefined {
    blocked.current = true
    clearForm()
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
  const direct = roles.filter(role => !protectedRoles.has(role) || can(session, 'access.system_roles'))
  const target = editing === 'invite' ? undefined : editing
  async function submit(payload: Change): Promise<api.Refusal | undefined> {
    if (sending.current || blocked.current || !admin || !data?.enabled) return
    sending.current = true
    try {
      const scope = { generation: current(session), receipts: false } as const
      if ('role' in payload) {
        if (!target?.username || !roles.includes(payload.role)) return stop(reload)
        const [fresh, { today }] = await Promise.all([
          directory(session), api.request<{ today: string }>('/api/conditions/catalogue', { cache: 'no-store' }),
        ])
        current(session)
        if (blocked.current) return
        const person = fresh.people.find(row => row.id === target.id)
        if (!fresh.enabled || person?.username !== target.username || person.display_name !== target.display_name ||
            !/^\d{4}-\d{2}-\d{2}$/.test(today)) return stop(reload)
        await scoped.command('/api/commands', { kind: 'role.grant',
          payload: { ...payload, identity_id: target.id, starts_on: today } }, [], undefined, scope)
        current(session)
        if (!blocked.current) refreshPeople()
        return
      }
      if (target) return stop(reload)
      // A receipt deliberately omits the one-time credential. Never poll or resubmit.
      const result = await scoped.command('/api/commands', { kind: 'account.invite', payload }, [], undefined, scope)
      current(session)
      if (blocked.current) return
      const url = result?.one_time_link
      if (typeof url !== 'string' || !url.startsWith(location.origin + '/invite/') ||
          !/^\/invite\/[\w-]+$/.test(url.slice(location.origin.length))) return stop(uncertain)
      clearForm()
      setSearch('')
      setLink(url)
    } catch (error) {
      try { current(session) } catch { stop(reload); return }
      if (error instanceof api.ApiError) {
        if (error.status === 401 || error.status === 403) { stop(reload); return }
        if (error.status === 422 || error.code === 'USERNAME_TAKEN' || error.code === 'INVITATION_DOMAIN') {
          return error.refusal
        }
      }
      stop(target ? 'Grant not confirmed. Reload People & roles to check access.' : uncertain)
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
      <div><Button variant="primary" onClick={refreshPeople}>Done</Button></div>
    </div>
  </CollectionPage>
  if (editing) return <CollectionPage title={target ? 'Give a role' : 'Invite person'}>
    {!target && roles.includes(billing) && !direct.includes(billing) &&
      <p className="mb-3">For {ROLE_LABELS[billing]}, invite without a role. After acceptance, refresh and choose Give a role.</p>}
    <AccessForm target={target} roles={target ? roles : direct} onSubmit={submit} onCancel={() => setEditing(undefined)} />
  </CollectionPage>
  const filtered = data?.people.filter(person => person.display_name.toLowerCase().includes(search.trim().toLowerCase()))
  return <CollectionPage title="People & roles"
    actions={data && <>
      <Button onClick={refreshPeople}>Refresh</Button>
      {admin && data.enabled && <Button variant="primary" onClick={() => setEditing('invite')}>Invite person</Button>}
    </>}
    search={data && <Input aria-label="Search People & roles" placeholder="Search" value={search}
      onChange={event => setSearch(event.target.value)} />}>
    {admin && data && !data.enabled && <p role="status">Invitations are disabled for this installation.</p>}
    {!filtered ? <p role="status">Loading sign-ins…</p> : !filtered.length ? <p>No matching sign-ins</p> :
      <DataTable data={filtered} getRowId={person => person.id} columns={[
        { accessorKey: 'display_name', header: 'Name', cell: ({ row }) => <Bdi>{row.original.display_name}</Bdi> },
        { accessorKey: 'status', header: 'Sign-in', cell: ({ row }) => <>
          <span>{row.original.status}</span>
          {admin && data?.enabled && row.original.username &&
            <Button className="ms-3" onClick={() => setEditing(row.original)}>Give a role</Button>}
        </> },
      ]} />}
  </CollectionPage>
}

export function AccessPeople({ session }: { session?: AccessSession }) {
  if (!session || session.phone || !canReadAccess(session.capabilities)) return <p role="alert">Access unavailable.</p>
  const key = [session.generation, session.orgId, session.deptId, session.id, session.supportMode, session.capabilities]
  return <People key={JSON.stringify(key)} session={session} />
}
