import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { request } from '../../core/api/client'
import { scopedKey } from '../../core/query/client'
import { PublicFlow, HomeView, InboxView, FeedbackView, ReleasesView } from './views'
import type { Scope } from './types'

function currentPath() {
  if (typeof location === 'undefined') return '/home'
  return (location.hash.replace(/^#/, '') || location.pathname).split('?')[0].replace(/\/$/, '') || '/home'
}

function AuthenticatedLane() {
  const session = useQuery({ queryKey: scopedKey('session', 'session', 'me'), queryFn: () => request<{ orgId?: string; deptId?: string; organisation?: { id?: string }; department?: { id?: string }; permissions?: string[]; phone?: boolean }>('/api/me'), staleTime: 60_000 })
  const [phone, setPhone] = useState(() => typeof matchMedia !== 'undefined' && matchMedia('(max-width: 720px)').matches)
  useEffect(() => { const media = matchMedia('(max-width: 720px)'); const update = () => setPhone(media.matches); media.addEventListener('change', update); return () => media.removeEventListener('change', update) }, [])
  const scope: Scope = { orgId: session.data?.orgId ?? session.data?.organisation?.id, deptId: session.data?.deptId ?? session.data?.department?.id, capabilities: session.data?.permissions, phone: session.data?.phone ?? phone }
  const route = currentPath()
  if (route === '/inbox') return <InboxView scope={scope} />
  if (route === '/feedback') return <FeedbackView scope={scope} />
  if (route === '/releases') return <ReleasesView scope={scope} />
  return <HomeView scope={scope} />
}

export default function AuthHomeInbox() {
  const route = currentPath()
  if (route.startsWith('/auth') || route.startsWith('/invite/') || route.startsWith('/reset/') || route.startsWith('/n/') || route === '/agent-consent') return <PublicFlow />
  return <AuthenticatedLane />
}

export { HomeView, InboxView, FeedbackView, ReleasesView, PublicFlow }
