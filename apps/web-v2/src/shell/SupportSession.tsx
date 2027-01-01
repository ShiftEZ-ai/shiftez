import { useEffect, useState, type ReactNode } from 'react'
import type { LoginResponse } from '../contracts/types'
import { ApiError, clearSession, configureApi, getSessionGeneration, request } from '../core/api/client'
import type { Session } from '../core/auth/session'
import { formatDateTime, t } from '../core/i18n'
import { clearToasts } from '../core/ui/toast'
import { Button } from '../ui/primitives'

type Scope = Session['supportScope']
type Phase = 'active' | 'leaving' | 'refused' | 'uncertain' | 'checking'

function Expiry({ expiresAt, timeZone = 'UTC' }: NonNullable<Scope>) {
  if (!expiresAt || !Number.isFinite(Date.parse(expiresAt))) return null
  let label: string
  try {
    label = formatDateTime(expiresAt, timeZone)
  } catch (error) {
    if (!(error instanceof RangeError)) throw error
    timeZone = 'UTC'
    label = formatDateTime(expiresAt, timeZone)
  }
  return <span>{t('supportUntil')} <time dateTime={expiresAt}>{label} ({timeZone})</time></span>
}

export function SupportSession({ scope, children }: { scope: Scope; children: ReactNode }) {
  const [phase, setPhase] = useState<Phase>('active')

  // Leave rotates the cookies. Only a fresh /api/me can establish the next scope.
  function reset(next: 'uncertain' | 'checking') {
    setPhase(next)
    clearSession()
    clearToasts()
    history.replaceState(null, '', location.pathname)
    if (next === 'checking') location.reload()
  }

  useEffect(() => {
    const generation = getSessionGeneration()
    const expire = () => {
      if (generation === getSessionGeneration()) reset('checking')
    }
    configureApi({ onSessionExpired: expire })
    // Also cover an idle tab with no live connection. Don't reload in a loop on a skewed clock.
    const remaining = scope?.expiresAt && Date.parse(scope.expiresAt) - Date.now()
    const timer = remaining && remaining > 0 && remaining <= 0x7fffffff ? setTimeout(expire, remaining) : undefined
    return () => {
      clearTimeout(timer)
      configureApi({ onSessionExpired: undefined })
    }
  }, [scope?.expiresAt])

  async function leave() {
    const generation = getSessionGeneration()
    setPhase('leaving')
    try {
      const login = await request<LoginResponse>('/api/support-access/leave', {
        method: 'POST', redirect: 'error', signal: AbortSignal.timeout(60_000),
      })
      if (generation !== getSessionGeneration()) return
      const confirmed = typeof login?.display_name === 'string' && (login.expires_at === null ||
        typeof login.expires_at === 'string' && Number.isFinite(Date.parse(login.expires_at)))
      reset(confirmed ? 'checking' : 'uncertain')
    } catch (error) {
      if (generation !== getSessionGeneration()) return
      if (error instanceof ApiError && error.code === 'NOT_IN_SUPPORT') reset('checking')
      else if (error instanceof ApiError && error.status >= 400 && error.status < 500) setPhase('refused')
      else reset('uncertain')
    }
  }

  if (phase === 'checking') return <p role="status" className="p-4">{t('supportChecking')}</p>
  if (phase === 'uncertain') return <div className="grid justify-items-start gap-3 p-4">
    <p role="alert">{t('supportUnconfirmed')}</p>
    <Button onClick={() => location.reload()}>{t('supportCheck')}</Button>
  </div>

  return <>
    <section aria-label={t('supportAccess')} className="sticky top-0 z-30 flex items-center gap-3 border-b border-line bg-accent-soft px-4 py-2 text-sm text-ink">
      <div className="flex min-w-0 flex-1 flex-col flex-wrap gap-x-3 wrap-anywhere md:flex-row md:items-baseline">
        <strong className="text-accent-text">{t('supportAccess')} · {t('supportReadOnly')}</strong>
        <span><bdi>{scope?.organisation}</bdi>{scope?.organisation && scope.department && ' · '}<bdi>{scope?.department}</bdi></span>
        {scope && <Expiry {...scope} />}
        {phase === 'refused' && <p role="alert">{t('supportRefused')}</p>}
      </div>
      <Button variant="secondary" className="shrink-0" busy={phase === 'leaving'} onClick={leave}>
        {t(phase === 'leaving' ? 'supportLeaving' : 'supportLeave')}
      </Button>
    </section>
    {children}
  </>
}
