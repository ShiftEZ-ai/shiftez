// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { ContactDirectory, PersonHub, WhereIsEveryone, hueForArea } from './people'
import type { Person } from './types'

const person: Person = { id: 'p-1', display_name: 'Alex Rivera', phone: '+441234', email: 'alex@example.test', area: 'Acute' }
describe('Lane 3 people surfaces', () => {
  it('keeps contacts actionable and person names in Bdi', () => { render(<ContactDirectory person={person} />); expect(screen.getByRole('link', { name: /Call/ }).getAttribute('href')).toBe('tel:%2B441234'); expect(screen.getByRole('link', { name: /Email/ }).getAttribute('href')).toBe('mailto:alex%40example.test'); expect(screen.getByText('Alex Rivera').tagName).toBe('BDI') })
  it('renders capability-gated Person Hub tabs', () => { render(<PersonHub person={person} open onClose={() => undefined} capabilities={['schedule.read_team', 'fairness.read_team', 'rules.read', 'audit.read', 'access.system_roles']} />); expect(screen.getByRole('tab', { name: 'Overview' })).toBeTruthy(); expect(screen.getByRole('tab', { name: 'Schedule' })).toBeTruthy(); expect(screen.getByRole('tab', { name: 'Workload' })).toBeTruthy(); expect(screen.getByRole('tab', { name: 'Rules' })).toBeTruthy(); expect(screen.getByRole('tab', { name: 'History' })).toBeTruthy(); expect(screen.getByRole('tab', { name: 'Access' })).toBeTruthy(); expect(screen.queryByRole('tab', { name: 'Requests' })).toBeNull(); expect(screen.queryByRole('tab', { name: 'Quotas' })).toBeNull() })
  it('uses stable area hues and a shared legend', () => { expect(hueForArea('Acute', ['Acute', 'Ward'])).toBe('teal'); render(<WhereIsEveryone people={[{ ...person, segments: [{ id: 's', label: 'Clinic', starts_on: '2026-01-01', area: 'Acute' }] }]} />); expect(screen.getByText('Where is everyone')).toBeTruthy(); expect(document.querySelector('[data-lg]')).toBeTruthy() })
})
