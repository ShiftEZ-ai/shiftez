import { describe, expect, it } from 'vitest'
import { CAPABILITY } from '../contracts/types'
import { normalizeSession } from '../core/auth/session'
import { resolveRoute, routeManifest } from './manifest'

const billing = CAPABILITY['ui.billing'][0]
const staff = CAPABILITY['ui.staff'][0]
const customer = ['/configuration/billing', '/configuration/plan-and-billing', '/plan-and-billing']
const system = ['/configuration/plans', '/configuration/billing-plans', '/configuration/billing_plans', '/plans']

function context(roles: string[], phone = false) {
  const permissions = Object.entries(CAPABILITY).filter(([, allowed]) =>
    roles.some(role => (allowed as readonly string[]).includes(role))).map(([name]) => name)
  return { ...normalizeSession({ roles, permissions }), phone }
}

describe('Plan & billing route boundaries', () => {
  it('derives the sole-role restriction from me, independently of the grant', () => {
    expect(context([billing]).billingOnly).toBe(true)
    expect(normalizeSession({ roles: [staff, billing], billing_only: true }).billingOnly).toBe(false)
    expect(normalizeSession({ permissions: ['billing.manage'] }).billingOnly).toBe(false)
    const missing = { ...normalizeSession({ roles: [billing], permissions: [] }), phone: true }
    expect(resolveRoute('/v2', missing).refusal?.kind).toBe('restricted')
  })

  it.each([true, false])('has one accessible destination for a billing-only account (phone=%s)', phone => {
    const sole = context([billing], phone)
    for (const path of ['/v2', '/v2/', '/home', '/configuration', ...customer]) {
      expect(resolveRoute(path, sole)).toEqual({ route: expect.objectContaining({ capability: 'billing.manage' }) })
    }
    for (const { path } of routeManifest) {
      const resolved = resolveRoute(path, sole)
      if (!resolved.refusal) expect(resolved.route?.capability, path).toBe('billing.manage')
    }
    expect(resolveRoute('/schedule', sole).refusal?.kind).toBe('restricted')
  })

  it.each(customer)('protects %s even for catalogue readers and plan operators', path => {
    const mixed = [billing, staff]
    expect(resolveRoute(path, context(mixed)).refusal).toBeUndefined()
    expect(resolveRoute(path, context(mixed, true)).refusal?.kind).toBe('desktop')
    expect(resolveRoute('/home', context(mixed)).route?.path).toBe('/home')
    expect(resolveRoute(path, context([...CAPABILITY['ui.admin'], ...CAPABILITY['billing.plans']])).refusal?.kind).toBe('restricted')
  })

  it.each(system)('limits %s to plan operators on desktop', path => {
    const operator = [...CAPABILITY['billing.plans']]
    expect(resolveRoute(path, context(operator))).toEqual({ route: expect.objectContaining({ capability: 'billing.plans' }) })
    expect(resolveRoute(path, context([...operator, billing], true)).refusal?.kind).toBe('desktop')
    expect(resolveRoute(path, context([billing, ...CAPABILITY['ui.admin']])).refusal?.kind).toBe('restricted')
  })
})
