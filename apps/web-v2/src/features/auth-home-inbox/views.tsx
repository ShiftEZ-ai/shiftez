import { useEffect, useMemo, useState, type FormEvent } from 'react'
import { ApiError, request } from '../../core/api/client'
import { Button, Checkbox, Input, StatusBadge } from '../../ui/primitives'
import type { AuthConfig, LoginInput, LoginResponse, OIDCDepartment } from '../../contracts/types'
import { DepartmentField, institutionalStart, requireLogin } from './departments'
import { ArmedConfirm, Bdi } from '../../ui/clinical'
import {
  messageOf,
  useFeedback,
  useHome,
  useLaneQuery,
  useNotifications,
  useReleases,
  useRollouts,
  markAllNotificationsRead,
  markNotificationRead,
} from './api'
import {
  Card,
  Empty,
  ErrorNotice,
  FeedbackForm,
  List,
  NotificationRow,
  Person,
  Receipt,
} from './components'
import type {
  ApiRow,
  Feedback,
  FeatureRollout,
  HomeData,
  Notification,
  Release,
  Scope,
} from './types'

const rows = (data: HomeData | undefined, key: keyof HomeData) =>
  Array.isArray(data?.[key]) ? (data[key] as ApiRow[]) : []
const token = (route: string) => route.split('/').filter(Boolean).at(-1) ?? ''

export function PublicFlow({ route }: { route: string }) {
  const current = route
  if (current.startsWith('/invite/'))
    return <AccountLink purpose="invite" token={token(current)} />
  if (current.startsWith('/reset/'))
    return <AccountLink purpose="reset" token={token(current)} />
  if (current.startsWith('/n/')) return <AlertLink token={token(current)} />
  if (current === '/agent-consent') return <AgentConsent route={current} />
  return <SignIn />
}

function SignIn() {
  const config = useLaneQuery<AuthConfig>({}, 'auth-config', '/auth/config')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [remember, setRemember] = useState(false)
  const [departments, setDepartments] = useState<OIDCDepartment[]>()
  const [departmentId, setDepartmentId] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [wait, setWait] = useState(0)
  const needsChoice = departments && !departments.some(row => row.id === departmentId)
  function clearChoice() {
    setDepartments(undefined)
    setDepartmentId('')
    if (!wait) setError('')
  }
  useEffect(() => {
    if (!wait) return
    const timer = window.setInterval(
      () => setWait((value) => Math.max(0, value - 1)),
      1000,
    )
    return () => window.clearInterval(timer)
  }, [wait])
  const signIn = async (event: FormEvent) => {
    event.preventDefault()
    if (busy || wait || needsChoice || !passwordEnabled) return
    setBusy(true)
    setError('')
    try {
      const login = await request<LoginResponse>('/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          username: email.trim(),
          password,
          remember_me: remember,
          department_id: departments ? departmentId : undefined,
        } satisfies LoginInput),
      })
      requireLogin(login)
      window.location.hash = '#/home'
      window.location.reload()
    } catch (cause) {
      if (cause instanceof ApiError && cause.refusal.departments) {
        setDepartments(cause.refusal.departments)
        setDepartmentId('')
        return
      }
      if (cause instanceof ApiError && cause.status === 429)
        setWait(Number(cause.response?.headers.get('Retry-After') ?? 30))
      setError(messageOf(cause))
    } finally {
      setBusy(false)
    }
  }
  const institutional =
    config.data?.institutional_login && config.data.mode !== 'password_only'
  const passwordEnabled =
    config.data?.password_login !== false &&
    config.data?.mode !== 'institutional_only'
  return (
    <main className="mx-auto grid min-h-screen max-w-md grid-cols-1 content-center gap-5 px-4">
      <Card title="Sign in">
        <form className="grid grid-cols-1 gap-3" onSubmit={signIn} noValidate>
          {passwordEnabled ? (
            <>
              <label className="grid gap-1">
                <span>Email</span>
                <Input
                  type="text"
                  value={email}
                  disabled={busy}
                  onChange={(event) => {
                    clearChoice()
                    setEmail(event.target.value)
                  }}
                  autoComplete="username"
                  required
                />
              </label>
              <label className="grid gap-1">
                <span>Password</span>
                <Input
                  type="password"
                  value={password}
                  disabled={busy}
                  onChange={(event) => {
                    clearChoice()
                    setPassword(event.target.value)
                  }}
                  autoComplete="current-password"
                  required
                />
              </label>
              {departments && (
                <DepartmentField departments={departments} value={departmentId} onChange={setDepartmentId} busy={busy} />
              )}
              {error ? (
                <p className="wrap-anywhere text-sm text-err" role="alert">
                  {error}
                  {wait ? ` Try again in ${wait}s.` : ''}
                </p>
              ) : null}
            </>
          ) : null}
          <Checkbox
            label="Remember me"
            autoComplete="off"
            checked={remember}
            onCheckedChange={setRemember}
            disabled={busy}
          />
          {passwordEnabled ? (
            <Button
              type="submit"
              disabled={needsChoice}
              variant="primary"
              busy={busy || Boolean(wait)}
              disabledWhy={
                wait ? 'Sign-in is temporarily rate limited.' : undefined
              }
            >
              {busy
                ? 'Signing in…'
                : wait
                  ? `Try again in ${wait}s`
                  : 'Sign in'}
            </Button>
          ) : null}
        </form>
        {institutional ? (
          <div className="mt-4 grid gap-2 border-t border-line pt-4">
            <p className="text-sm text-muted">
              Use your organisation’s identity provider.
            </p>
            <Button
              variant={passwordEnabled ? 'secondary' : 'primary'}
              disabled={busy}
              onClick={() => location.assign(institutionalStart(remember))}
            >
              Continue with organisation sign-in
            </Button>
          </div>
        ) : null}
        {config.isError ? (
          <p className="mt-3 text-sm text-err" role="alert">
            Sign-in options are unavailable. Try again later.
          </p>
        ) : null}
      </Card>
    </main>
  )
}

function AccountLink({
  purpose,
  token: linkToken,
}: {
  purpose: 'invite' | 'reset'
  token: string
}) {
  const info = useLaneQuery<ApiRow>(
    {},
    'account-link',
    `/api/account-links/${encodeURIComponent(linkToken)}`,
  )
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [done, setDone] = useState(false)
  const [busy, setBusy] = useState(false)
  const submit = async (event: FormEvent) => {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      await request(`/api/account-links/${encodeURIComponent(linkToken)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password }),
      })
      setDone(true)
    } catch (cause) {
      setError(messageOf(cause))
    } finally {
      setBusy(false)
    }
  }
  if (info.isLoading)
    return (
      <main className="mx-auto max-w-md p-4">
        <p role="status">Loading…</p>
      </main>
    )
  if (info.isError)
    return (
      <main className="mx-auto grid min-h-screen max-w-md content-center px-4">
        <Card
          title={
            purpose === 'invite'
              ? 'Invitation unavailable'
              : 'Reset link unavailable'
          }
        >
          <ErrorNotice message={messageOf(info.error)} />
        </Card>
      </main>
    )
  return (
    <main className="mx-auto grid min-h-screen max-w-md content-center px-4">
      <Card
        title={
          purpose === 'invite' ? 'Set up your account' : 'Choose a new password'
        }
      >
        {done ? (
          <p role="status">
            {purpose === 'invite'
              ? 'Your password is set.'
              : 'Your password is changed.'}{' '}
            You can sign in now.
          </p>
        ) : (
          <form className="grid gap-3" onSubmit={submit}>
            <p className="text-sm text-muted">
              {info.data?.display_name ? (
                <>
                  <Person value={info.data.display_name} /> ·{' '}
                </>
              ) : null}
              Choose a password to continue.
            </p>
            <label className="grid gap-1">
              <span>Password</span>
              <Input
                type="password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                autoComplete="new-password"
                minLength={12}
                required
              />
            </label>
            {error ? (
              <p className="text-sm text-err" role="alert">
                {error}
              </p>
            ) : null}
            <Button type="submit" variant="primary" busy={busy}>
              {busy
                ? 'Saving…'
                : purpose === 'invite'
                  ? 'Set password'
                  : 'Save new password'}
            </Button>
          </form>
        )}
      </Card>
    </main>
  )
}

function AlertLink({ token: linkToken }: { token: string }) {
  const result = useLaneQuery<ApiRow>(
    {},
    'notification-link',
    `/api/notifications/${encodeURIComponent(linkToken)}/destination`,
  )
  useEffect(() => {
    if (result.data?.destination)
      location.hash = `#${String(result.data.destination).replace(/^#/, '')}`
  }, [result.data])
  return (
    <main className="mx-auto max-w-md p-4">
      <Card title="Opening notification">
        <p role="status">
          {result.isLoading
            ? 'Finding the notification…'
            : result.isError
              ? 'This notification link is unavailable.'
              : 'Opening the linked page…'}
        </p>
      </Card>
    </main>
  )
}

function AgentConsent({ route }: { route: string }) {
  const linkToken =
    new URLSearchParams(
      typeof location === 'undefined' ? '' : location.search,
    ).get('id') ?? token(route)
  const details = useLaneQuery<ApiRow>(
    {},
    'agent-consent',
    `/api/agent-consents/${encodeURIComponent(linkToken)}`,
  )
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [decision, setDecision] = useState('')
  const decide = async (allow: boolean) => {
    setBusy(true)
    setError('')
    try {
      await request(`/api/agent-consents/${encodeURIComponent(linkToken)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ decision: allow ? 'allow' : 'deny' }),
      })
      setDecision(allow ? 'Access granted.' : 'Access denied.')
    } catch (cause) {
      setError(messageOf(cause))
    } finally {
      setBusy(false)
    }
  }
  return (
    <main className="mx-auto grid min-h-screen max-w-lg content-center px-4">
      <Card title="Connect an agent">
        <p className="text-sm text-muted">
          Review what this connected agent can access before continuing.
        </p>
        {details.data ? (
          <dl className="my-4 grid gap-2 text-sm">
            <div>
              <dt className="text-muted">Agent</dt>
              <dd>
                <Person value={details.data.client_name} />
              </dd>
            </div>
            <div>
              <dt className="text-muted">Access</dt>
              <dd>
                <Bdi>{String(details.data.scopes ?? 'Read-only access')}</Bdi>
              </dd>
            </div>
          </dl>
        ) : null}
        {decision ? (
          <p className="text-sm text-ok" role="status">
            {decision}
          </p>
        ) : null}
        {error ? (
          <p className="mb-3 text-sm text-err" role="alert">
            {error}
          </p>
        ) : null}
        {!decision ? (
          <div className="flex flex-wrap gap-2">
            <Button
              variant="secondary"
              onClick={() => void decide(false)}
              busy={busy}
            >
              Deny
            </Button>
            <Button
              variant="primary"
              onClick={() => void decide(true)}
              busy={busy}
            >
              Allow access
            </Button>
          </div>
        ) : null}
      </Card>
    </main>
  )
}

export function HomeView({ scope = {} }: { scope?: Scope }) {
  const home = useHome(scope)
  const [now, setNow] = useState(() => new Date())
  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 30_000)
    return () => window.clearInterval(timer)
  }, [])
  const cards = useMemo(() => {
    const all: Array<[string, keyof HomeData, string, boolean]> = [
      ['Needs you', 'attention', 'No actions need your attention.', false],
      ['Today', 'today', 'No published sessions today.', false],
      ['Rota', 'rota', 'No rota status yet.', false],
      ['Coming up', 'coming_up', 'No upcoming duties.', false],
      ['My requests', 'requests', 'No requests yet.', false],
      ['Away today', 'away', 'Nobody is away today.', true],
      ['Events', 'events', 'No events coming up.', true],
      ['Notices', 'notices', 'No notices.', false],
      [
        'Expiring in 30 days',
        'expiring',
        'Nothing expires in the next 30 days.',
        true,
      ],
      ['Decided requests', 'decided', 'No decided requests.', true],
      ['Setup', 'setup', 'Setup is complete.', true],
    ]
    return scope.phone ? all.filter((card) => !card[3]) : all
  }, [scope.phone])
  if (home.isLoading) return <p role="status">Loading Home…</p>
  if (home.isError)
    return (
      <ErrorNotice
        message={messageOf(home.error)}
        retry={() => void home.refetch()}
      />
    )
  const data = home.data
  return (
    <div className="grid gap-4">
      <header className="flex flex-wrap items-baseline justify-between gap-2">
        <div>
          <h1 className="text-2xl font-semibold">Home</h1>
          <p className="text-sm text-muted">
            {now.toLocaleDateString(undefined, {
              weekday: 'long',
              month: 'long',
              day: 'numeric',
            })}
          </p>
        </div>
        <StatusBadge status="ok">Live</StatusBadge>
      </header>
      <div className="grid gap-4 md:grid-cols-2">
        {cards.map(([title, key, empty]) => (
          <Card key={title} title={title}>
            <List rows={rows(data, key)} empty={empty} />
          </Card>
        ))}
      </div>
    </div>
  )
}

export function InboxView({ scope = {} }: { scope?: Scope }) {
  const [unread, setUnread] = useState(true)
  const result = useNotifications(scope, unread)
  const data = result.data
  const notifications = data?.notifications ?? data?.rows ?? []
  const [saving, setSaving] = useState<string | null>(null)
  const [receipt, setReceipt] = useState<'saved' | 'pending' | 'error' | null>(
    null,
  )
  const [error, setError] = useState('')
  const markRead = async (item: Notification) => {
    if (!item.id) return
    setSaving(item.id)
    setReceipt('pending')
    setError('')
    try {
      await markNotificationRead(
        item.id,
        typeof item.revision === 'number' ? item.revision : undefined,
        scope,
      )
      setReceipt('saved')
      await result.refetch()
    } catch (cause) {
      setReceipt('error')
      setError(messageOf(cause))
    } finally {
      setSaving(null)
    }
  }
  const markAll = async () => {
    setReceipt('pending')
    setError('')
    try {
      await markAllNotificationsRead(scope)
      setReceipt('saved')
      await result.refetch()
    } catch (cause) {
      setReceipt('error')
      setError(messageOf(cause))
    }
  }
  return (
    <div className="grid gap-4">
      <header className="flex flex-wrap items-center justify-between gap-2">
        <h1 className="text-2xl font-semibold">Inbox</h1>
        <div className="flex flex-wrap gap-2">
          <Button
            variant={unread ? 'primary' : 'secondary'}
            onClick={() => setUnread(true)}
          >
            Unread
            {data?.unread_total
              ? ` (${data.unread_total > 99 ? '99+' : data.unread_total})`
              : ''}
          </Button>
          <Button
            variant={!unread ? 'primary' : 'secondary'}
            onClick={() => setUnread(false)}
          >
            All
          </Button>
          {(data?.unread_total ?? 0) > 0 ? (
            <Button
              variant="secondary"
              onClick={() => void markAll()}
              busy={receipt === 'pending' && saving === null}
            >
              Mark all read
            </Button>
          ) : null}
          {receipt ? <Receipt state={receipt} /> : null}
        </div>
      </header>
      {error ? (
        <ErrorNotice message={error} retry={() => setError('')} />
      ) : null}
      {result.isLoading ? (
        <p role="status">Loading inbox…</p>
      ) : result.isError ? (
        <ErrorNotice
          message={messageOf(result.error)}
          retry={() => void result.refetch()}
        />
      ) : (
        <Card title={unread ? 'Unread' : 'All notifications'}>
          {notifications.length ? (
            <ul>
              {notifications.map((item, index) => (
                <NotificationRow
                  key={String(item.id ?? index)}
                  item={item}
                  onRead={(value) => void markRead(value)}
                  busy={saving === item.id}
                />
              ))}
            </ul>
          ) : (
            <Empty>No notifications.</Empty>
          )}
        </Card>
      )}
    </div>
  )
}

export function FeedbackView({ scope = {} }: { scope?: Scope }) {
  const result = useFeedback(scope)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const submit = async (kind: string, message: string) => {
    setBusy(true)
    setError('')
    try {
      await request('/api/feedback', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind, message }),
      })
      await result.refetch()
    } catch (cause) {
      setError(messageOf(cause))
      throw cause
    } finally {
      setBusy(false)
    }
  }
  const mine = result.data?.rows ?? result.data?.feedback ?? []
  return (
    <div className="grid gap-4">
      <h1 className="text-2xl font-semibold">Feedback</h1>
      {error ? <ErrorNotice message={error} /> : null}
      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="Send feedback">
          <FeedbackForm onSubmit={submit} busy={busy} />
        </Card>
        <Card title="My feedback">
          <List rows={mine as Feedback[]} empty="No feedback yet." />
        </Card>
      </div>
    </div>
  )
}

function ReleaseEditor({
  release,
  onSaved,
}: {
  release?: Release
  onSaved: () => Promise<void>
}) {
  const [title, setTitle] = useState(String(release?.title ?? ''))
  const [summary, setSummary] = useState(String(release?.summary ?? ''))
  const [version, setVersion] = useState(String(release?.version ?? ''))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [saved, setSaved] = useState(false)
  const save = async (published: boolean) => {
    setBusy(true)
    setError('')
    setSaved(false)
    try {
      await request(`/api/releases/${encodeURIComponent(version)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          expected_revision:
            typeof release?.revision === 'number' ? release.revision : null,
          title,
          summary,
          items: Array.isArray(release?.items) ? release.items : [],
          published,
        }),
      })
      setSaved(true)
      await onSaved()
    } catch (cause) {
      setError(messageOf(cause))
    } finally {
      setBusy(false)
    }
  }
  return (
    <Card title={release ? `Edit ${version}` : 'Write release notes'}>
      {error ? (
        <p className="text-sm text-err" role="alert">
          {error}
        </p>
      ) : null}
      {saved ? (
        <p className="text-sm text-ok" role="status">
          Saved.
        </p>
      ) : null}
      <form
        className="grid gap-3"
        onSubmit={(event) => {
          event.preventDefault()
          void save(false)
        }}
      >
        <label className="grid gap-1">
          <span>Version</span>
          <Input
            value={version}
            onChange={(event) => setVersion(event.target.value)}
            pattern="[0-9]+\\.[0-9]+\\.[0-9]+"
            required
          />
        </label>
        <label className="grid gap-1">
          <span>Title</span>
          <Input
            value={title}
            onChange={(event) => setTitle(event.target.value)}
            maxLength={120}
            required
          />
        </label>
        <label className="grid gap-1">
          <span>Summary</span>
          <textarea
            className="v2-input v2-textarea"
            value={summary}
            onChange={(event) => setSummary(event.target.value)}
            maxLength={1000}
          />
        </label>
        <div className="flex flex-wrap gap-2">
          <Button type="submit" variant="secondary" busy={busy}>
            Save draft
          </Button>
          <ArmedConfirm
            onConfirm={() => void save(true)}
            label="Publish release"
          >
            Publish
          </ArmedConfirm>
        </div>
      </form>
    </Card>
  )
}

export function ReleasesView({ scope = {} }: { scope?: Scope }) {
  const result = useReleases(scope)
  const releases = result.data?.releases ?? []
  const canManage = Boolean(
    result.data?.can_manage && scope.capabilities?.includes('releases.manage'),
  )
  const rollouts = useRollouts(scope, canManage)
  const [editor, setEditor] = useState(false)
  return (
    <div className="grid gap-4">
      <header className="flex items-center justify-between">
        <h1 className="text-2xl font-semibold">What’s new</h1>
        {result.data?.version ? (
          <StatusBadge status="ok">Current {result.data.version}</StatusBadge>
        ) : null}
      </header>
      {result.isLoading ? (
        <p role="status">Loading releases…</p>
      ) : result.isError ? (
        <ErrorNotice
          message={messageOf(result.error)}
          retry={() => void result.refetch()}
        />
      ) : (
        <div className="grid gap-4">
          {releases.length ? (
            releases.map((release, index) => (
              <Card
                key={String(release.version ?? index)}
                title={String(release.title ?? release.version ?? 'Release')}
              >
                <p className="text-sm text-muted">
                  {String(release.summary ?? '')}
                </p>
                {Array.isArray(release.items) ? (
                  <ul className="mt-3 list-disc pl-5">
                    {release.items.map((item, itemIndex) => (
                      <li key={itemIndex}>
                        <Bdi>{String(item.text ?? item.description ?? '')}</Bdi>
                      </li>
                    ))}
                  </ul>
                ) : null}
              </Card>
            ))
          ) : (
            <Empty>No release notes yet.</Empty>
          )}
          {canManage ? (
            <>
              <Button
                variant="secondary"
                onClick={() => setEditor((value) => !value)}
              >
                {editor ? 'Close editor' : 'Write release notes'}
              </Button>
              {editor ? (
                <ReleaseEditor
                  release={releases[0]}
                  onSaved={async () => {
                    await result.refetch()
                  }}
                />
              ) : null}
              <RolloutPanel
                scope={scope}
                result={rollouts.data?.rollouts ?? []}
              />
            </>
          ) : null}
        </div>
      )}
    </div>
  )
}

function RolloutPanel({
  scope,
  result,
}: {
  scope: Scope
  result: FeatureRollout[]
}) {
  const [saving, setSaving] = useState<string | null>(null)
  const [error, setError] = useState('')
  const toggle = async (flag: FeatureRollout) => {
    const key = String(flag.flag_key ?? '')
    if (!key) return
    setSaving(key)
    setError('')
    try {
      await request(`/api/feature-rollouts/${encodeURIComponent(key)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          expected_revision: Number(flag.revision ?? 1),
          name: String(flag.name ?? key),
          description: String(flag.description ?? ''),
          stage: flag.stage === 'everyone' ? 'off' : 'everyone',
          percent: flag.percent ?? 100,
          organisation_ids: [],
        }),
      })
    } catch (cause) {
      setError(messageOf(cause))
    } finally {
      setSaving(null)
    }
  }
  if (!result.length && !scope.capabilities?.includes('releases.manage'))
    return null
  return (
    <Card title="Capability rollouts">
      {error ? (
        <p className="text-sm text-err" role="alert">
          {error}
        </p>
      ) : null}
      <ul>
        {result.map((flag) => (
          <li
            key={String(flag.flag_key ?? flag.name)}
            className="flex min-h-11 items-center justify-between gap-3 border-b border-line py-2"
          >
            <span>
              <Bdi>{String(flag.name ?? flag.flag_key ?? 'Feature')}</Bdi>
              <span className="ml-2 text-sm text-muted">
                <Bdi>{String(flag.stage ?? 'off')}</Bdi>
              </span>
            </span>
            <Button
              variant="secondary"
              onClick={() => void toggle(flag)}
              busy={saving === flag.flag_key}
            >
              {flag.stage === 'everyone' ? 'Turn off' : 'Roll out'}
            </Button>
          </li>
        ))}
      </ul>
    </Card>
  )
}
