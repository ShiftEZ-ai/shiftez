import { describe, expect, it } from 'vitest'
import { resolveRoute, routePath, routeManifest } from './manifest'
describe('v2 route manifest', () => {
  it('contains six explicit feature lane entrypoints', () => expect(new Set(routeManifest.map(route => route.component)).size).toBe(6))
  it('normalizes v2, root, hash aliases and preserves query paths', () => {
    expect(resolveRoute('/v2/rota')?.path).toBe('/schedule')
    expect(resolveRoute('/duties?date=2026-12-30')?.path).toBe('/schedule')
    expect(routePath({ href: 'https://example.test/v2#/people?search=a' } as Location)).toBe('/people')
  })
  it('refuses desktop-only and missing capabilities', () => {
    expect(resolveRoute('/rules', { phone: true, capabilities: ['rules:read'] }).refusal?.kind).toBe('desktop')
    expect(resolveRoute('/rules', { phone: false, capabilities: [] }).refusal?.kind).toBe('restricted')
  })
})
