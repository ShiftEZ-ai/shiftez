import { createContext, Suspense, useEffect, useMemo, useState, type ReactNode } from 'react'
import { routePath, resolveRoute } from './manifest'
import { DesktopNotice } from '../ui/primitives'
import type { Session } from '../core/auth/session'
export const ResolvedPath = createContext<string | undefined>(undefined)

export function RouterProvider({ session, children }: { session?: Session; children?: ReactNode }) {
  const [address, setAddress] = useState(() => routePath())
  useEffect(() => { const update = () => setAddress(routePath()); window.addEventListener('popstate', update); window.addEventListener('hashchange', update); return () => { window.removeEventListener('popstate', update); window.removeEventListener('hashchange', update) } }, [])
  const resolved = useMemo(() => resolveRoute(address, session ?? {}), [address, session])
  if (children) return <>{children}</>
  if (resolved.refusal) {
    if (resolved.refusal.kind === 'desktop') return <DesktopNotice>{resolved.refusal.message}</DesktopNotice>
    return <p role="alert">{resolved.refusal.message}</p>
  }
  if (!resolved.route) return <p role="alert">Page not found</p>
  const Page = resolved.route.component
  return <Suspense fallback={<p role="status">Loading…</p>}><ResolvedPath.Provider value={resolved.route.path}><Page /></ResolvedPath.Provider></Suspense>
}
export function navigate(path: string, { replace = false } = {}) { const target = path.startsWith('#') ? path : `#${path.replace(/^\/?/, '')}`; if (replace) history.replaceState(null, '', target); else history.pushState(null, '', target); window.dispatchEvent(new HashChangeEvent('hashchange')) }
