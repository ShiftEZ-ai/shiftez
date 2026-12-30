// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { ExportsPage, FairnessPage } from './insights'
describe('Lane 3 insights', () => {
  it('shows a disabled export reason until a selection is valid', () => { render(<ExportsPage />); const button = screen.getByRole('button', { name: /Prepare/ }); expect((button as HTMLButtonElement).disabled).toBe(true); expect(button.getAttribute('aria-describedby')).toBeTruthy() })
  it('keeps fairness distribution on one shared scale', () => { render(<FairnessPage points={[{ label: 'A', value: 4 }, { label: 'B', value: 8 }]} />); expect(screen.getByRole('meter', { name: 'A' }).getAttribute('aria-valuemax')).toBe('8'); expect(screen.getByText('Within goal')).toBeTruthy() })
})
