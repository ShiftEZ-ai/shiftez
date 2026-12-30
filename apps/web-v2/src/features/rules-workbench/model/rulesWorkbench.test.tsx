// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { ConditionEditor } from '../editor/ConditionEditor'
import { evaluateCondition, parseConditionAst, serializeConditionAst, type ConditionNode } from './conditionAst'
import { effectiveDate, resolveRuleLines } from './ruleModel'
import { ALWAYS_MANDATORY_KINDS, assertSafetySeverity, enforceSafetySeverity } from './safetyLock'

describe('rules workbench model', () => {
  it('locks every server safety kind to mandatory', () => {
    expect(ALWAYS_MANDATORY_KINDS.has('min_rest')).toBe(true)
    expect(enforceSafetySeverity({ kind: 'min_rest', severity: 'advisory' }).severity).toBe('mandatory')
    expect(() => assertSafetySeverity('rest_after_duty_run', 'low')).toThrow('always mandatory')
    expect(enforceSafetySeverity({ kind: 'custom', severity: 'low' }).severity).toBe('low')
  })
  it('round-trips and evaluates a nested condition AST', () => {
    const ast: ConditionNode = { match: 'all', conditions: [{ field: 'rank', op: 'any', values: ['senior'] }, { field: 'days', op: 'gt', value: 3 }] }
    expect(parseConditionAst(serializeConditionAst(ast))).toEqual(ast)
    expect(evaluateCondition(ast, { rank: ['senior'], days: 4 })).toBe(true)
    expect(evaluateCondition(ast, { rank: ['junior'], days: 4 })).toBe(false)
  })
  it('keeps dated inheritance and allows an own line to override by id', () => {
    expect(effectiveDate({ startsOn: '2027-01-02', endsOn: null }, '2027-01-01')).toBe('starts-later')
    const resolved = resolveRuleLines({ id: 'r', kind: 'custom', lines: [{ id: 'same', severity: 'low' }] }, '2027-01-01', [{ id: 'same', severity: 'high' }, { id: 'old', severity: 'medium' }])
    expect(resolved).toHaveLength(2)
    expect(resolved.find(line => line.id === 'same')?.source).toBe('own')
    expect(resolved.find(line => line.id === 'old')?.source).toBe('inherited')
  })
  it('renders read-only condition fact lines instead of disabled pickers', () => {
    render(<ConditionEditor readOnly value={{ field: 'rank', op: 'is', values: ['senior'] }} />)
    expect(screen.getByLabelText('Condition fact')).toHaveTextContent('Where rank is [senior]')
    expect(screen.queryByRole('combobox')).toBeNull()
  })
  it('reuses a cached operand resolution request', async () => {
    const { clearOperandResolutionCache, resolveOperands } = await import('./conditionAst')
    const request = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ results: [{ label: 'Team', display: 'Team A' }] }), { status: 200 }))
    clearOperandResolutionCache()
    const input = [{ field: 'team_id', operand: { kind: 'relative', token: 'my team' } }]
    await Promise.all([resolveOperands(input, { context: 'rule', collection: 'teams' }), resolveOperands(input, { context: 'rule', collection: 'teams' })])
    expect(request).toHaveBeenCalledTimes(1)
    request.mockRestore()
  })
})
