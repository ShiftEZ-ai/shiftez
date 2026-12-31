// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { BulkChange, SheetEditor } from './bulk'
describe('Lane 3 bulk and sheet', () => {
  it('keeps preview ahead of apply', () => { render(<BulkChange selection={{ collection: 'people', ids: ['p-1'] }} />); expect(screen.getByRole('button', { name: 'Preview changes' })).toBeTruthy(); expect(screen.queryByRole('button', { name: 'Apply and keep Undo' })).toBeNull() })
  it('supports a keyboard-focused sheet grid', () => { render(<SheetEditor rows={[{ id: 'p-1', display_name: 'Alex', status: 'active' }]} />); expect(screen.getByRole('textbox', { name: 'Status for Alex' })).toBeTruthy(); expect((screen.getByRole('button', { name: 'Save changes' }) as HTMLButtonElement).disabled).toBe(true) })
})
