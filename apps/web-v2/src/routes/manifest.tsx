import { lazy, type ComponentType, type LazyExoticComponent } from 'react'

export type RouteContext = { phone: boolean; capabilities?: readonly string[] }
export type RouteRefusal = { kind: 'restricted' | 'unavailable' | 'desktop'; message: string }
export type RouteEntry = { path: string; aliases?: readonly string[]; phone?: boolean; capability?: string; component: LazyExoticComponent<ComponentType> }
const slot = (name: string) => lazy(async () => ({ default: function RouteSlot() { return <section aria-labelledby="v2-route-title"><h1 id="v2-route-title" className="text-xl font-semibold">{name}</h1><p className="mt-2 text-muted">This workspace is ready for its feature lane.</p></section> } }))
export const featureSlots = {
  authHomeInbox: slot('Home'), configurationAccessSystem: slot('Configuration'), peopleProgrammesInsights: slot('People'), requestsSwaps: slot('Requests'), scheduleWorkbench: slot('Schedule'), rulesWorkbench: slot('Rules'),
} as const
const entries: Array<[string, keyof typeof featureSlots, boolean, string?]> = [
  ['/home', 'authHomeInbox', true], ['/inbox', 'authHomeInbox', true], ['/feedback', 'authHomeInbox', false, 'feedback:read'], ['/releases', 'authHomeInbox', false],
  ['/configuration', 'configurationAccessSystem', false, 'configuration:read'], ['/configuration/department', 'configurationAccessSystem', false, 'configuration:read'], ['/configuration/swaps', 'configurationAccessSystem', false, 'configuration:read'], ['/configuration/reminders', 'configurationAccessSystem', false, 'configuration:read'], ['/configuration/approvals-and-bulk-changes', 'configurationAccessSystem', false, 'configuration:read'], ['/configuration/ai-and-agents', 'configurationAccessSystem', false, 'configuration:read'], ['/access', 'configurationAccessSystem', false, 'access:read'], ['/access/people', 'configurationAccessSystem', false, 'access:read'], ['/access/routes', 'configurationAccessSystem', true, 'access:read'], ['/access/history', 'configurationAccessSystem', false, 'access:read'], ['/access/support', 'configurationAccessSystem', false, 'support:decide'], ['/system', 'configurationAccessSystem', false, 'system:read'], ['/system/imports', 'configurationAccessSystem', false, 'system:read'], ['/system/bulk', 'configurationAccessSystem', false, 'catalogue:read'], ['/system/operations', 'configurationAccessSystem', false, 'system:operations'], ['/system/delivery', 'configurationAccessSystem', false, 'operator'], ['/system/audit', 'configurationAccessSystem', false, 'audit:read'], ['/system/feedback', 'configurationAccessSystem', false, 'feedback:read'], ['/console', 'configurationAccessSystem', false, 'operator'], ['/console/organisations', 'configurationAccessSystem', false, 'operator'],
  ['/people', 'peopleProgrammesInsights', true], ['/programmes', 'peopleProgrammesInsights', false, 'programmes:read'], ['/insights', 'peopleProgrammesInsights', false, 'insights:read'], ['/insights/fairness', 'peopleProgrammesInsights', true, 'insights:read'], ['/insights/workload', 'peopleProgrammesInsights', false, 'insights:read'], ['/insights/exports', 'peopleProgrammesInsights', true, 'publication:read'], ['/bulk', 'peopleProgrammesInsights', false, 'catalogue:read'],
  ['/requests', 'requestsSwaps', true, 'requests:read'], ['/swaps', 'requestsSwaps', true, 'swaps:read'],
  ['/schedule', 'scheduleWorkbench', true], ['/rules', 'rulesWorkbench', false, 'rules:read'],
  ['/settings', 'configurationAccessSystem', false, 'settings:read'],
]
export const routeManifest: RouteEntry[] = entries.map(([path, lane, phone, capability]) => ({ path, phone, capability, component: featureSlots[lane] }))
export const ROUTE_ALIASES: Readonly<Record<string, string>> = {
  '/': '/home', '/rota': '/schedule', '/duties': '/schedule', '/overview': '/home', '/today': '/home', '/availability': '/requests', '/swaps': '/requests', '/directory': '/people', '/planner': '/schedule', '/timeline': '/schedule', '/calendar': '/schedule', '/published': '/schedule', '/setup': '/configuration', '/governance': '/access', '/data': '/system', '/operations': '/system', '/audit': '/system', '/configuration/department': '/configuration', '/configuration/department/general': '/configuration', '/configuration/department/swaps': '/configuration', '/configuration/department/announcements': '/configuration', '/configuration/department/governance': '/configuration', '/configuration/department/agents': '/configuration', '/configuration/department/advanced': '/configuration',
}
function normalize(path: string) { const raw = path.split('?')[0].replace(/\/+/g, '/').replace(/\/$/, '') || '/'; return raw.startsWith('/v2') ? raw.slice(3) || '/' : raw }
export function resolveRoute(path: string): RouteEntry | undefined
export function resolveRoute(path: string, context: RouteContext): { route?: RouteEntry; refusal?: RouteRefusal }
export function resolveRoute(path: string, context?: RouteContext): RouteEntry | undefined
export function resolveRoute(path: string, context?: RouteContext): RouteEntry | { route?: RouteEntry; refusal?: RouteRefusal } | undefined {
  const canonical = ROUTE_ALIASES[normalize(path)] ?? normalize(path)
  const route = routeManifest.find(entry => entry.path === canonical)
  if (!context) return route
  if (!route) return { route: undefined, refusal: { kind: 'restricted', message: 'Page not found' } as RouteRefusal }
  if (context.phone && !route.phone) return { route, refusal: { kind: 'desktop', message: 'This area is available on a larger screen.' } as RouteRefusal }
  if (route.capability && !context.capabilities?.includes(route.capability)) return { route, refusal: { kind: 'restricted', message: 'You do not have access to this area.' } as RouteRefusal }
  return { route, refusal: undefined }
}
export function routePath(locationLike: Location = location) { const url = new URL(locationLike.href); const hash = url.hash.startsWith('#') ? url.hash.slice(1) : ''; return normalize(hash || url.pathname) }
