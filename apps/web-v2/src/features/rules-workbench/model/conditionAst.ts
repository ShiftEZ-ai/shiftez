import { request } from '../../../core/api/client'

export type RelativeOperand = { kind: 'relative'; token: string; n?: number; unit?: string; relation?: string }
export type AbsoluteOperand = { kind: 'absolute'; value: string | number | boolean | string[] | number[] }
export type Operand = string | number | boolean | AbsoluteOperand | RelativeOperand | [Operand, Operand]
export type ConditionOperator = 'any' | 'all' | 'none' | 'is' | 'is_not' | 'before' | 'after' | 'on_or_before' | 'on_or_after' | 'between' | 'within' | 'empty' | 'not_empty' | 'contains' | 'not_contains' | 'starts_with' | 'ends_with' | 'gt' | 'gte' | 'lt' | 'lte'
export type Condition = { field: string; op?: ConditionOperator; values?: Array<string | RelativeOperand>; value?: Operand | null; entry_names?: string[]; count?: 'together' | 'each' }
export type ConditionGroup = { match?: 'all' | 'any'; conditions: ConditionNode[]; count?: 'together' | 'each' }
export type ConditionNode = Condition | ConditionGroup
export type ConditionFacts = Record<string, unknown | unknown[]>
export type ResolveScope = { context: 'filter' | 'selection' | 'bulk' | 'rule' | 'audience'; tableKey?: string; collection?: string; targetId?: string; workspaceId?: string; asOf?: string; dutyDay?: string }
export type ResolvedOperand = { label: string; display: string; from?: string | null; to?: string | null; ids?: unknown[] | null; value?: unknown }

const OPERATORS = new Set<ConditionOperator>(['any', 'all', 'none', 'is', 'is_not', 'before', 'after', 'on_or_before', 'on_or_after', 'between', 'within', 'empty', 'not_empty', 'contains', 'not_contains', 'starts_with', 'ends_with', 'gt', 'gte', 'lt', 'lte'])
export const isConditionGroup = (node: ConditionNode): node is ConditionGroup => !!node && typeof node === 'object' && Array.isArray((node as ConditionGroup).conditions)
export const isRelativeOperand = (value: unknown): value is RelativeOperand => !!value && typeof value === 'object' && (value as RelativeOperand).kind === 'relative' && typeof (value as RelativeOperand).token === 'string'
export const isAbsoluteOperand = (value: unknown): value is AbsoluteOperand => !!value && typeof value === 'object' && (value as AbsoluteOperand).kind === 'absolute' && 'value' in value
export const absoluteOperand = (value: unknown): unknown => isAbsoluteOperand(value) ? value.value : value

function validNode(value: unknown): value is ConditionNode {
  if (!value || typeof value !== 'object') return false
  if (Array.isArray((value as ConditionGroup).conditions)) return (value as ConditionGroup).conditions.every(validNode)
  const condition = value as Condition
  return typeof condition.field === 'string' && (!condition.op || OPERATORS.has(condition.op)) && (!condition.values || Array.isArray(condition.values))
}
export function serializeCondition(node: ConditionNode | null | undefined): string { return JSON.stringify(node ?? null) }
export function deserializeCondition(serialized: string): ConditionNode | null {
  let parsed: unknown
  try { parsed = JSON.parse(serialized) } catch { throw new Error('Invalid condition AST JSON') }
  if (parsed === null) return null
  if (!validNode(parsed)) throw new Error('Invalid condition AST')
  return structuredClone(parsed)
}
export const serializeConditionAst = serializeCondition
export const parseConditionAst = deserializeCondition

const list = (value: unknown): unknown[] => Array.isArray(value) ? value : value === undefined || value === null ? [] : [value]
const comparable = (value: unknown) => String(absoluteOperand(value)).toLowerCase()
const wantedFor = (condition: Condition): unknown[] => condition.value !== undefined && condition.value !== null ? (Array.isArray(condition.value) && !(condition.value.length === 2 && condition.value.some(isRelativeOperand)) ? condition.value : [condition.value]) : condition.values ?? []
const toNumber = (value: unknown) => typeof value === 'number' ? value : Number(value)
const toDate = (value: unknown) => { const time = Date.parse(String(absoluteOperand(value))); return Number.isNaN(time) ? null : time }

function compare(actual: unknown, expected: unknown, op: ConditionOperator): boolean {
  const a = absoluteOperand(actual), b = absoluteOperand(expected)
  if (['gt', 'gte', 'lt', 'lte'].includes(op)) {
    const left = toNumber(a), right = toNumber(b)
    if (Number.isFinite(left) && Number.isFinite(right)) return op === 'gt' ? left > right : op === 'gte' ? left >= right : op === 'lt' ? left < right : left <= right
  }
  if (['before', 'after', 'on_or_before', 'on_or_after'].includes(op)) {
    const left = toDate(a), right = toDate(b)
    if (left !== null && right !== null) return op === 'before' ? left < right : op === 'after' ? left > right : op === 'on_or_before' ? left <= right : left >= right
  }
  const left = comparable(a), right = comparable(b)
  return op === 'contains' ? left.includes(right) : op === 'not_contains' ? !left.includes(right) : op === 'starts_with' ? left.startsWith(right) : op === 'ends_with' ? left.endsWith(right) : left === right
}

export function evaluateCondition(node: ConditionNode, facts: ConditionFacts, resolved: ReadonlyMap<string, ResolvedOperand> = new Map()): boolean {
  if (isConditionGroup(node)) {
    const results = node.conditions.map(child => evaluateCondition(child, facts, resolved))
    return node.match === 'any' ? results.some(Boolean) : results.every(Boolean)
  }
  const actual = list(facts[node.field]), wanted = wantedFor(node), op = node.op ?? 'any'
  if (op === 'empty' || op === 'not_empty') return op === 'empty' ? actual.length === 0 : actual.length > 0
  const relative = wanted.find(isRelativeOperand)
  if (relative) {
    const resolvedValue = resolved.get(`${node.field}:${JSON.stringify(relative)}`)
    const expected = resolvedValue?.ids ?? (resolvedValue?.value === undefined ? [] : [resolvedValue.value])
    return op === 'all' ? expected.length > 0 && expected.every(item => actual.some(candidate => comparable(candidate) === comparable(item))) : expected.some(item => actual.some(candidate => comparable(candidate) === comparable(item)))
  }
  if (op === 'none' || op === 'is_not' || op === 'not_contains') return !wanted.some(expected => actual.some(candidate => compare(candidate, expected, op)))
  if (op === 'all') return wanted.length > 0 && wanted.every(expected => actual.some(candidate => compare(candidate, expected, 'is')))
  if (op === 'between') return wanted.length >= 2 && actual.some(candidate => compare(candidate, wanted[0], 'gte') && compare(candidate, wanted[1], 'lte'))
  return wanted.length > 0 && wanted.some(expected => actual.some(candidate => compare(candidate, expected, op === 'any' ? 'is' : op)))
}
export const treeMatches = evaluateCondition

const OPERATOR_WORDS: Record<string, string> = { any: 'is any of', all: 'has all of', none: 'is not', is: 'is', is_not: 'is not', before: 'is before', after: 'is after', on_or_before: 'is on or before', on_or_after: 'is on or after', between: 'is between', within: 'is within', empty: 'is empty', not_empty: 'is not empty', contains: 'contains', not_contains: 'does not contain', starts_with: 'starts with', ends_with: 'ends with' }
export function conditionFactsText(condition: Condition, labels: Record<string, string> = {}): string {
  const field = labels[condition.field] ?? condition.field
  const raw = condition.values ?? (condition.value === undefined || condition.value === null ? [] : [condition.value])
  const values = raw.map(value => `[${isRelativeOperand(value) ? value.token : String(absoluteOperand(value))}]`).join(' ')
  return `${field} ${OPERATOR_WORDS[condition.op ?? 'any'] ?? condition.op ?? 'is'}${values ? ` ${values}` : ''}`
}
export function renderConditionFact(node: ConditionNode, labels: Record<string, string> = {}): string {
  if (isConditionGroup(node)) return node.conditions.map(child => renderConditionFact(child, labels).replace(/^Where /, '')).join(node.match === 'any' ? ' or ' : ' and ')
  return `Where ${conditionFactsText(node, labels)}`
}
export const conditionFactLine = renderConditionFact

const resolutionCache = new Map<string, Promise<ResolvedOperand[]>>()
const stable = (value: unknown): string => {
  if (Array.isArray(value)) return `[${value.map(stable).join(',')}]`
  if (value && typeof value === 'object') return `{${Object.entries(value as Record<string, unknown>).sort(([left], [right]) => left.localeCompare(right)).map(([key, item]) => `${JSON.stringify(key)}:${stable(item)}`).join(',')}}`
  return JSON.stringify(value)
}
export function resolveOperands(items: Array<{ field?: string | null; operand: unknown }>, scope: ResolveScope): Promise<ResolvedOperand[]> {
  const key = stable([scope, items]); const current = resolutionCache.get(key); if (current) return current
  const promise = request<{ results: ResolvedOperand[] }>('/api/conditions/resolve-operands', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ context: scope.context, collection: scope.collection, table_key: scope.tableKey, target_id: scope.targetId, workspace_id: scope.workspaceId, as_of: scope.asOf, duty_day: scope.dutyDay, operands: items }) }).then(result => result.results)
  resolutionCache.set(key, promise)
  promise.catch(() => { if (resolutionCache.get(key) === promise) resolutionCache.delete(key) })
  return promise
}
export const clearOperandResolutionCache = () => resolutionCache.clear()
