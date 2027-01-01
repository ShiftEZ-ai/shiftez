// @vitest-environment jsdom
import { act } from 'react'
import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import PeopleProgrammesInsights from './index'

;(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

describe('Lane 3 route switching', () => {
  it('switches views for hash routes and strips the /v2 prefix', async () => {
    window.history.replaceState(null, '', '/v2/people')
    render(<PeopleProgrammesInsights />)
    expect(await screen.findByRole('heading', { name: 'People' })).toBeTruthy()

    for (const route of [
      ['#/programmes', 'Programmes'],
      ['#/insights/fairness', 'Fairness'],
      ['#/bulk', 'Bulk change'],
      ['#/system/bulk', 'Bulk change'],
    ]) {
      await act(async () => {
        window.location.hash = route[0]
        window.dispatchEvent(new HashChangeEvent('hashchange'))
      })
      expect(await screen.findByRole('heading', { name: route[1] })).toBeTruthy()
    }

    window.history.replaceState(null, '', '/v2/insights/fairness')
    await act(async () => {
      window.dispatchEvent(new PopStateEvent('popstate'))
    })
    expect(await screen.findByRole('heading', { name: 'Fairness' })).toBeTruthy()
  })
})
