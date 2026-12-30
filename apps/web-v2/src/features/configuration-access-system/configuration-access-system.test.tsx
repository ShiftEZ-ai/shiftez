import { beforeEach, describe, expect, it, vi } from 'vitest'
import { configureApi } from '../../core/api/client'
import { listRecords, refusalFields } from './api'
import { CONFIG_KINDS, descriptorForPath, mergeDescriptors } from './descriptors'

describe('Lane 2 descriptor-driven configuration', () => {
  beforeEach(() => { configureApi({ baseUrl: '' }); vi.restoreAllMocks() })

  it('keeps the complete canonical catalogue and resolves display addresses', () => {
    expect(CONFIG_KINDS).toHaveLength(49)
    expect(descriptorForPath('/configuration/plan-and-billing')?.kind).toBe('billing')
    expect(descriptorForPath('/configuration/times-of-day')?.kind).toBe('times_of_day')
  })

  it('merges contract fields over safe fallback metadata without dropping unknown kinds', () => {
    const merged = mergeDescriptors({ configuration: [{ kind: 'locations', label: 'Sites', fields: [{ name: 'code', label: 'Code', required: true, type: 'text' }] }] })
    expect(merged.locations.label).toBe('Sites')
    expect(merged.locations.fields).toEqual([{ name: 'code', label: 'Code', required: true, type: 'text' }])
    expect(merged.people.label).toBe('People')
  })

  it('reads a catalogue through the shared API endpoint and unwraps its kind', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ locations: [{ id: 'loc-1', name: 'Clinic' }] }), { status: 200 }))
    await expect(listRecords('locations')).resolves.toEqual([{ id: 'loc-1', name: 'Clinic' }])
    const init = vi.mocked(globalThis.fetch).mock.calls[0]?.[1] as RequestInit
    expect(String(vi.mocked(globalThis.fetch).mock.calls[0]?.[0])).toContain('/api/catalogues?include=locations')
    expect(new Headers(init.headers).get('X-Rota-Client')).toBe('web-v2')
  })

  it('maps structured server refusals into form and field messages', () => {
    expect(refusalFields({ refusal: { message: 'Stale revision', fields: { name: 'Name changed' } } })).toEqual({ form: 'Stale revision', fields: { name: 'Name changed' } })
  })
})
