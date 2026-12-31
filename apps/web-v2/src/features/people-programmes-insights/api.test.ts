import { afterEach, describe, expect, it, vi } from 'vitest'
import { previewBulk, readSheetRows } from './api'

const selection = { collection: 'people', ids: ['p-1'] }

describe('Lane 3 bulk JSON requests', () => {
  afterEach(() => vi.restoreAllMocks())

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
