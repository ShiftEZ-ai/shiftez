import { isMandatorySafetyKind } from './safetyLock'
import type { ConditionNode } from './conditionAst'

export type RuleLine = { id: string; ruleId?: string; who?: ConditionNode | null; where?: ConditionNode | null; startsOn?: string | null; endsOn?: string | null; severity?: string; numbers?: Record<string, number | null>; inherited?: Record<string, unknown>; replacedBy?: string | null; [key: string]: unknown }
export type Rule = { id: string; kind: string; name?: string; family?: string; lines: RuleLine[]; startsOn?: string | null; endsOn?: string | null; inheritedFrom?: string | null; blueprintId?: string | null; blueprintRevision?: string | number | null; revision?: string | number | null; status?: string; proposed?: unknown; source?: unknown; [key: string]: unknown }
export type CatalogueEntry = { id: string; name?: string; family?: string; rule?: unknown; proposed?: unknown; [key: string]: unknown }

export type EffectiveDateState = 'active' | 'starts-later' | 'ended'
const day = (value: string | Date) => typeof value === 'string' ? value.slice(0, 10) : value.toISOString().slice(0, 10)
export function effectiveDate(item: Pick<RuleLine, 'startsOn' | 'endsOn'>, asOf: string | Date): EffectiveDateState {
  const at = day(asOf)
  if (item.startsOn && at < day(item.startsOn)) return 'starts-later'
  if (item.endsOn && at >= day(item.endsOn)) return 'ended'
  return 'active'
}
export const effectiveOf = effectiveDate

const rawRule = (value: unknown): Record<string, unknown> => {
  if (!value || typeof value !== 'object') return {}
  const row = value as Record<string, unknown>
  const definition = row.definition && typeof row.definition === 'object' ? row.definition as Record<string, unknown> : row
  return definition.rule && typeof definition.rule === 'object' ? definition.rule as Record<string, unknown> : definition
}
const normalizeLine = (value: unknown, index: number): RuleLine => {
  const line = value && typeof value === 'object' ? value as Record<string, unknown> : {}
  return { ...line, id: String(line.id ?? `line-${index + 1}`), startsOn: (line.startsOn ?? line.starts_on ?? null) as string | null, endsOn: (line.endsOn ?? line.ends_on ?? null) as string | null }
}
/** Convert the API's catalogue entry or policy definition into the small view model used by the editor. */
export function normalizeRule(value: unknown, fallbackId?: string): Rule {
  const row = value && typeof value === 'object' ? value as Record<string, unknown> : {}
  const raw = rawRule(value)
  const lines = Array.isArray(raw.lines) ? raw.lines.map(normalizeLine) : []
  return {
    ...row,
    ...raw,
    id: String(raw.id ?? row.id ?? fallbackId ?? ''),
    kind: String(raw.kind ?? row.kind ?? 'rule'),
    name: String(row.name ?? raw.name ?? row.label ?? row.id ?? fallbackId ?? 'Rule'),
    family: String(row.family ?? raw.family ?? ''),
    lines,
    startsOn: (raw.startsOn ?? raw.starts_on ?? row.startsOn ?? row.starts_on ?? null) as string | null,
    endsOn: (raw.endsOn ?? raw.ends_on ?? row.endsOn ?? row.ends_on ?? null) as string | null,
    revision: (row.revision ?? raw.revision ?? null) as string | number | null,
    blueprintRevision: (row.blueprintRevision ?? row.blueprint_revision ?? raw.blueprintRevision ?? raw.blueprint_revision ?? null) as string | number | null,
  }
}
export function ruleFromCatalogueEntry(entry: CatalogueEntry): Rule {
  const selected = entry.rule ?? entry.proposed ?? entry
  const rule = normalizeRule(selected, entry.id)
  return { ...rule, name: entry.name ?? rule.name, family: entry.family ?? rule.family, source: entry, proposed: entry.proposed }
}

export type ResolvedLine = RuleLine & { source: 'own' | 'inherited'; effectiveSeverity: string; active: boolean; replacement?: RuleLine }
export function resolveRuleLines(rule: Rule, asOf: string | Date, inherited: readonly RuleLine[] = []): ResolvedLine[] {
  const own = rule.lines.map(line => ({ ...line, source: 'own' as const }))
  const byId = new Map(inherited.map(line => [line.id, line]))
  own.forEach(line => byId.set(line.id, line))
  return [...byId.values()].map(line => {
    const active = effectiveDate(line, asOf) === 'active'
    const source = own.some(candidate => candidate.id === line.id) ? 'own' : 'inherited'
    const severity = isMandatorySafetyKind(rule.kind) ? 'mandatory' : line.severity ?? 'mandatory'
    const replacement = line.replacedBy ? byId.get(line.replacedBy) : undefined
    return { ...line, source, effectiveSeverity: severity, active, replacement }
  })
}
export const resolveInheritance = resolveRuleLines

export type Conflict = { kind: 'duplicate' | 'overlap' | 'invalid-date'; lineIds: string[]; message: string }
const sameCondition = (left: ConditionNode | null | undefined, right: ConditionNode | null | undefined) => JSON.stringify(left ?? null) === JSON.stringify(right ?? null)
const rangesOverlap = (a: RuleLine, b: RuleLine) => {
  const from = a.startsOn && b.endsOn ? day(a.startsOn) < day(b.endsOn) : true
  const to = b.startsOn && a.endsOn ? day(b.startsOn) < day(a.endsOn) : true
  return from && to
}
export function detectConflicts(lines: readonly RuleLine[], asOf?: string | Date): Conflict[] {
  const conflicts: Conflict[] = []
  for (let i = 0; i < lines.length; i += 1) {
    const left = lines[i]
    if (left.startsOn && left.endsOn && day(left.endsOn) <= day(left.startsOn)) conflicts.push({ kind: 'invalid-date', lineIds: [left.id], message: 'The end date must be after the start date' })
    if (asOf && effectiveDate(left, asOf) !== 'active') continue
    for (let j = i + 1; j < lines.length; j += 1) {
      const right = lines[j]
      if (asOf && effectiveDate(right, asOf) !== 'active') continue
      if (sameCondition(left.who, right.who) && sameCondition(left.where, right.where) && rangesOverlap(left, right)) conflicts.push({ kind: 'duplicate', lineIds: [left.id, right.id], message: 'These lines have the same Who and Where conditions' })
      else if (rangesOverlap(left, right) && (left.who || left.where) && (right.who || right.where)) conflicts.push({ kind: 'overlap', lineIds: [left.id, right.id], message: 'These dated conditions overlap' })
    }
  }
  return conflicts
}

export type BlueprintDrift = { drifted: boolean; expected?: string | number | null; actual?: string | number | null; message: string }
export function blueprintDrift(rule: Pick<Rule, 'blueprintRevision' | 'revision'> & { blueprint_revision?: string | number | null; blueprintRevision?: string | number | null }): BlueprintDrift {
  const expected = rule.blueprintRevision ?? rule.blueprint_revision ?? null
  const actual = rule.revision ?? null
  const drifted = expected != null && actual != null && String(expected) !== String(actual)
  return { drifted, expected, actual, message: drifted ? 'This rule differs from the organisation blueprint' : 'This rule matches the organisation blueprint' }
}
export const getBlueprintDrift = blueprintDrift

export function ruleDiff(before: Rule, after: Rule): Array<{ path: string; before: unknown; after: unknown }> {
  const changes: Array<{ path: string; before: unknown; after: unknown }> = []
  const walk = (left: unknown, right: unknown, path: string) => {
    if (JSON.stringify(left) === JSON.stringify(right)) return
    if (left && right && typeof left === 'object' && typeof right === 'object' && !Array.isArray(left) && !Array.isArray(right)) {
      const keys = new Set([...Object.keys(left as object), ...Object.keys(right as object)])
      keys.forEach(key => walk((left as Record<string, unknown>)[key], (right as Record<string, unknown>)[key], path ? `${path}.${key}` : key))
      return
    }
    changes.push({ path, before: left, after: right })
  }
  walk(before, after, '')
  return changes
}
