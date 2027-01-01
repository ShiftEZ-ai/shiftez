import { afterEach, describe, expect, it, vi } from 'vitest'
import { previewBulk, readSheetRows, readTimeline } from './api'

const selection = { collection: 'people', ids: ['p-1'] }

describe('Lane 3 API requests', () => {
  afterEach(() => vi.restoreAllMocks())

  it('requests the daily timeline without form choices and accepts older replies', async () => {
    const people = [{ id: 'p-1', display_name: 'Synthetic person' }]
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      Response.json({ people, choices: { rotation_types: {}, services: {} } }),
    )
    expect(await readTimeline()).toEqual(people)
    const url = new URL(String(fetchMock.mock.calls[0]?.[0]), 'https://example.test')
    expect(url.pathname).toBe('/api/timeline')
    expect(url.searchParams.get('bucket')).toBe('day')
    expect(url.searchParams.get('include_choices')).toBe('false')
  })

  it('sets JSON content type for preview and sheet row POSTs', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(new Response(JSON.stringify({ preview: { fingerprint: 'f', affected: 1, changes: [] } }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ rows: [] }), { status: 200 }))

    await previewBulk(selection, { status: 'active' })
    await readSheetRows(selection)

    expect(new Headers(fetchMock.mock.calls[0]?.[1]?.headers).get('Content-Type')).toBe('application/json')
    expect(new Headers(fetchMock.mock.calls[1]?.[1]?.headers).get('Content-Type')).toBe('application/json')
  })
})
