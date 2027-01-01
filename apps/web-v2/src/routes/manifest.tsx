import { lazy, type ComponentType, type LazyExoticComponent } from 'react'
import type { Capability } from '../contracts/types'

export type RouteContext = { phone?: boolean; billingOnly?: boolean; capabilities?: readonly string[] }
export type RouteRefusal = { kind: 'restricted' | 'unavailable' | 'desktop'; message: string }
export type RouteEntry = { path: string; aliases?: readonly string[]; phone?: boolean; capability?: Capability; component: LazyExoticComponent<ComponentType> }

// These imports keep the route surface auditable and make each feature chunk explicit.
export const featureSlots = {
  authHomeInbox: lazy(() => import('../features/auth-home-inbox')),
  configurationAccessSystem: lazy(() => import('../features/configuration-access-system')),
  peopleProgrammesInsights: lazy(() => import('../features/people-programmes-insights')),
  requestsSwaps: lazy(() => import('../features/requests-swaps')),
  scheduleWorkbench: lazy(() => import('../features/schedule-workbench')),
  rulesWorkbench: lazy(() => import('../features/rules-workbench')),
} as const

type Lane = keyof typeof featureSlots
type RouteDefinition = [path: string, lane: Lane, phone?: boolean, capability?: Capability]

export const customerBilling = { path: '/configuration/billing', label: 'Plan & billing', capability: 'billing.manage' } as const
export const systemPlans = { path: '/configuration/plans', label: 'Plans', capability: 'billing.plans' } as const

const configurationSections: readonly string[] = [
  'assignment_types', 'recurring_series', 'times-of-day', 'opening-hours', 'holidays', 'locations', 'location_types', 'closures', 'services', 'resource_pools',
  'categories', 'capabilities', 'scheduling-groups', 'leave_types', 'contact_types', 'names', 'tags', 'auto_schedule', 'swaps', 'approvals-and-bulk-changes',
  'announcements', 'events', 'event-types', 'notifications', 'email', 'reminders', 'organisation', 'department', 'name-and-logo', 'page-display',
  'sign-in', 'sign-in-sessions', 'integrations', 'ai-and-agents', 'connected-agents', 'ai-provider', 'programmes',
  'programme_memberships', 'mentorships', 'cohorts', 'rotation_types', 'rotations', 'programme_calendar_entries', 'rotation_templates', 'board', 'people',
]

// This list mirrors the legacy page and tab surface in apps/web/src/routes.ts.
const entries: RouteDefinition[] = [
  ['/home', 'authHomeInbox', true], ['/inbox', 'authHomeInbox', true], ['/feedback', 'authHomeInbox', true, 'feedback.read_all'], ['/releases', 'authHomeInbox', true],
  [customerBilling.path, 'configurationAccessSystem', false, customerBilling.capability],
  [systemPlans.path, 'configurationAccessSystem', false, systemPlans.capability],
  ['/configuration', 'configurationAccessSystem', false, 'catalogue.read'],
  ...configurationSections.map(section => [`/configuration/${section}`, 'configurationAccessSystem', false, 'catalogue.read'] as RouteDefinition), ['/configuration/setup', 'configurationAccessSystem', false, 'catalogue.read'], ['/configuration/department', 'configurationAccessSystem', false, 'catalogue.read'], ['/configuration/swaps', 'configurationAccessSystem', false, 'catalogue.read'], ['/configuration/reminders', 'configurationAccessSystem', false, 'catalogue.read'], ['/configuration/approvals-and-bulk-changes', 'configurationAccessSystem', false, 'catalogue.read'], ['/configuration/ai-and-agents', 'configurationAccessSystem', false, 'catalogue.read'], ['/configuration/integrations', 'configurationAccessSystem', false, 'integrations.github'], ['/configuration/ai-provider', 'configurationAccessSystem', false, 'ai.providers'], ['/configuration/notifications', 'configurationAccessSystem', false, 'notification.policy.update'], ['/configuration/branding', 'configurationAccessSystem', false, 'branding.configure'], ['/configuration/sign-in', 'configurationAccessSystem', false, 'access.installation_admin'], ['/settings', 'configurationAccessSystem', false, 'catalogue.read'],
  ['/access', 'configurationAccessSystem', false, 'access.system_roles'], ['/access/people', 'configurationAccessSystem', false, 'access.system_roles'], ['/access/routes', 'configurationAccessSystem', true, 'access.system_roles'], ['/access/history', 'configurationAccessSystem', false, 'access.system_roles'], ['/access/support', 'configurationAccessSystem', false, 'support.decide'],
  ['/system', 'configurationAccessSystem', false, 'system.operations'], ['/system/imports', 'configurationAccessSystem', false, 'system.operations'], ['/system/bulk', 'configurationAccessSystem', false, 'catalogue.read'], ['/system/operations', 'configurationAccessSystem', false, 'system.operations'], ['/system/delivery', 'configurationAccessSystem', false, 'releases.manage'], ['/system/audit', 'configurationAccessSystem', false, 'audit.read'], ['/system/feedback', 'configurationAccessSystem', false, 'feedback.read_all'], ['/console', 'configurationAccessSystem', false, 'platform.organisations'], ['/console/organisations', 'configurationAccessSystem', false, 'platform.organisations'],
  ['/people', 'peopleProgrammesInsights', true], ['/programmes', 'peopleProgrammesInsights', false, 'catalogue.programmes'], ['/insights', 'peopleProgrammesInsights', false, 'planning.read'], ['/insights/fairness', 'peopleProgrammesInsights', true, 'planning.read'], ['/insights/workload', 'peopleProgrammesInsights', false, 'planning.read'], ['/insights/exports', 'peopleProgrammesInsights', true, 'publications.read_team'], ['/bulk', 'peopleProgrammesInsights', false, 'catalogue.read'],
  ['/requests', 'requestsSwaps', true, 'request.withdraw'], ['/requests/swaps', 'requestsSwaps', true, 'rotation.swap'], ['/requests/availability', 'requestsSwaps', true, 'request.withdraw'], ['/swaps', 'requestsSwaps', true, 'rotation.swap'],
  ['/schedule', 'scheduleWorkbench', true], ['/schedule/week', 'scheduleWorkbench', true], ['/schedule/day', 'scheduleWorkbench', true], ['/schedule/month', 'scheduleWorkbench', true], ['/schedule/year', 'scheduleWorkbench', false, 'schedule.read_team'], ['/schedule/people', 'scheduleWorkbench', false, 'schedule.read_team'], ['/schedule/coverage', 'scheduleWorkbench', false, 'schedule.read_team'], ['/schedule/list', 'scheduleWorkbench', false, 'schedule.read_team'], ['/schedule/issues', 'scheduleWorkbench', true, 'planning.read'], ['/schedule/benchmark', 'scheduleWorkbench', false, 'planning.read'], ['/rules', 'rulesWorkbench', false, 'rules.read'],
]

export const routeManifest: RouteEntry[] = entries.map(([path, lane, phone, capability]) => ({ path, phone, capability, component: featureSlots[lane] }))

export const ROUTE_ALIASES: Readonly<Record<string, string>> = {
  '/configuration/plan-and-billing': customerBilling.path, '/plan-and-billing': customerBilling.path,
  '/configuration/billing-plans': systemPlans.path, '/configuration/billing_plans': systemPlans.path, '/plans': systemPlans.path,
  '/': '/home', '/rota': '/schedule', '/duties': '/schedule', '/overview': '/home', '/today': '/home', '/availability': '/requests', '/swaps': '/requests', '/directory': '/people', '/fairness': '/insights/fairness', '/reports': '/insights/workload', '/planner': '/schedule', '/timeline': '/schedule', '/calendar': '/schedule', '/published': '/schedule', '/setup': '/configuration/setup', '/governance': '/access/routes', '/data': '/system/imports', '/operations': '/system/operations', '/audit': '/system/audit',
  '/configuration/department/general': '/configuration/department', '/configuration/department/swaps': '/configuration/swaps', '/configuration/department/announcements': '/configuration/reminders', '/configuration/department/governance': '/configuration/approvals-and-bulk-changes', '/configuration/department/agents': '/configuration/ai-and-agents', '/configuration/department/advanced': '/configuration/reminders',
}

function normalize(path: string) {
  const raw = path.split('?')[0].replace(/\/+/g, '/').replace(/\/$/, '') || '/'
  const withoutVersion = raw === '/v2' ? '/' : raw.startsWith('/v2/') ? raw.slice(3) : raw
  return withoutVersion.startsWith('/') ? withoutVersion : `/${withoutVersion}`
}

export function resolveRoute(path: string): RouteEntry | undefined
export function resolveRoute(path: string, context: RouteContext): { route?: RouteEntry; refusal?: RouteRefusal }
export function resolveRoute(path: string, context?: RouteContext): RouteEntry | { route?: RouteEntry; refusal?: RouteRefusal } | undefined {
  const normalized = normalize(path)
  const canonical = ROUTE_ALIASES[normalized] ?? normalized
  const landing = context?.billingOnly && (canonical === '/home' || canonical === '/configuration')
  const route = routeManifest.find(entry => entry.path === (landing ? customerBilling.path : canonical))
  if (!context) return route
  if (!route) return { refusal: { kind: 'restricted', message: 'Page not found' } }
  const outsideBilling = context.billingOnly && route.path !== customerBilling.path
  if (context.phone && !route.phone && !context.billingOnly) return { route, refusal: { kind: 'desktop', message: 'This area is available on a larger screen.' } }
  if (outsideBilling || (route.capability && !context.capabilities?.includes(route.capability))) {
    return { route, refusal: { kind: 'restricted', message: 'You do not have access to this area.' } }
  }
  return { route }
}

export function routePath(locationLike: Location = location) {
  const url = new URL(locationLike.href)
  const hash = url.hash.startsWith('#') ? url.hash.slice(1) : ''
  return normalize(hash || url.pathname)
}
