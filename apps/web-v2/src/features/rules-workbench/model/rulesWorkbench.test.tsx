// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { ConditionEditor } from '../editor/ConditionEditor'
import { RuleLineEditor } from '../editor/RuleLineEditor'
import { RuleSimulator } from '../catalogue/Simulator'
import * as apiClient from '../../../core/api/client'
import { evaluateCondition, parseConditionAst, serializeConditionAst, type ConditionNode } from './conditionAst'
import { effectiveDate, resolveRuleLines } from './ruleModel'
import { ALWAYS_MANDATORY_KINDS, assertSafetySeverity, enforceSafetySeverity } from './safetyLock'

describe('rules workbench model', () => {
  afterEach(() => cleanup())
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
  it('matches any condition against every expected value', () => {
    expect(evaluateCondition({ field: 'department', op: 'any', values: ['icu', 'ed'] }, { department: 'ed' })).toBe(true)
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
  it('remounts the line editor when the selected line changes', () => {
    const rule = { id: 'rule', kind: 'custom', lines: [{ id: 'first' }, { id: 'second' }] }
    function Harness() {
      const [lineId, setLineId] = useState('first')
      const line = rule.lines.find(item => item.id === lineId)
      return (
        <>
          <button onClick={() => setLineId('second')}>Switch line</button>
          {line ? <RuleLineEditor key={`${rule.id}:${line.id}`} rule={rule} line={line} /> : null}
        </>
      )
    }
    render(<Harness />)
    expect(screen.getByText('first')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Switch line' }))
    expect(screen.getByText('second')).toBeInTheDocument()
    expect(screen.queryByText('first')).toBeNull()
  })
  it('normalizes a safety severity in the proposal command payload', async () => {
    const command = vi.fn().mockResolvedValue(undefined)
    const commandSpy = vi.spyOn(apiClient, 'useCommand').mockReturnValue(command)
    render(
      <RuleLineEditor
        session={{ id: 'session', orgId: 'org', capabilities: ['rule.propose', 'exception.create'] }}
        rule={{ id: 'rule', kind: 'min_rest', revision: 3, lines: [] }}
        line={{ id: 'line', severity: 'low' }}
      />,
    )
    const proposeButton = screen.getAllByRole('button', { name: 'Propose change' }).find(button => !button.hasAttribute('disabled'))
    expect(proposeButton).toBeDefined()
    fireEvent.click(proposeButton!)
    fireEvent.click(screen.getByRole('button', { name: 'Confirm proposal' }))
    await vi.waitFor(() => expect(command).toHaveBeenCalled())
    expect(command.mock.calls[0][0].payload.lines[0].severity).toBe('mandatory')
    commandSpy.mockRestore()
  })
  it('simulates every loaded rule, not only the selected rule', () => {
    render(
      <RuleSimulator
        rules={[
          { id: 'rule-a', kind: 'custom', name: 'Rule A', lines: [{ id: 'line-a' }] },
          { id: 'rule-b', kind: 'custom', name: 'Rule B', lines: [{ id: 'line-b' }] },
        ]}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Show winning rules' }))
    expect(screen.getByText('Rule A')).toBeInTheDocument()
    expect(screen.getByText('Rule B')).toBeInTheDocument()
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
