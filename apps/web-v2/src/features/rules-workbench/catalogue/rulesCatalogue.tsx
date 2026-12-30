import { useDeferredValue, useEffect, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { bootstrapSession, type Session } from '../../../core/auth/session'
import { request } from '../../../core/api/client'
import { scopedKey } from '../../../core/query/client'
import { Bdi, Button, Input, Legend, StatusBadge } from '../../../ui/primitives'
import type { Rule } from '../model/ruleModel'
import {
  blueprintDrift,
  detectConflicts,
  effectiveDate,
  resolveRuleLines,
  ruleFromCatalogueEntry,
  type CatalogueEntry,
} from '../model/ruleModel'

export type RulesResponse = {
  rules?: Rule[]
  entries?: CatalogueEntry[]
  day?: string
  health?: { conflicts?: number; warnings?: number; drift?: number }
  catalogue_version?: number
}

export const rulesQueryKey = (orgId?: string, deptId?: string) =>
  scopedKey(orgId, deptId, 'rules-workbench', 'catalogue')

const ruleLabel = (rule: Rule) => rule.name ?? rule.kind.replaceAll('_', ' ')

const tokenParts = (text: string, query: string) => {
  const needle = query.trim()
  if (!needle) return <Bdi>{text}</Bdi>
  const lower = text.toLowerCase()
  const at = lower.indexOf(needle.toLowerCase())
  if (at < 0) return <Bdi>{text}</Bdi>
  return (
    <Bdi>
      {text.slice(0, at)}
      <mark className="rounded-control bg-accent-soft px-1">
        {text.slice(at, at + needle.length)}
      </mark>
      {text.slice(at + needle.length)}
    </Bdi>
  )
}

export function RuleHealthStrip({
  rules,
  day,
  health,
}: {
  rules: Rule[]
  day: string
  health?: RulesResponse['health']
}) {
  const conflicts =
    health?.conflicts ??
    rules.reduce(
      (count, rule) => count + detectConflicts(resolveRuleLines(rule, day), day).length,
      0,
    )
  const drift = health?.drift ?? rules.filter(rule => blueprintDrift(rule).drifted).length
  const warnings =
    health?.warnings ??
    rules.reduce(
      (count, rule) =>
        count + rule.lines.filter(line => effectiveDate(line, day) !== 'active').length,
      0,
    )
  return (
    <div
      className="flex flex-wrap items-center gap-3 rounded-panel border border-line bg-subtle px-3 py-2"
      aria-label="Rules health"
    >
      <StatusBadge status={conflicts ? 'warn' : 'ok'}>
        {conflicts ? `${conflicts} conflicts` : 'Rules healthy'}
      </StatusBadge>
      <StatusBadge status={warnings ? 'info' : 'neutral'}>
        {warnings ? `${warnings} dated notices` : 'No dated notices'}
      </StatusBadge>
      <StatusBadge status={drift ? 'warn' : 'neutral'}>
        {drift ? `${drift} blueprint drift` : 'Blueprints aligned'}
      </StatusBadge>
      <Legend
        items={[
          { label: 'Mandatory safety', color: 'bg-err' },
          { label: 'Advisory', color: 'bg-info' },
        ]}
      />
    </div>
  )
}

export function RulesExplained({ rules, day }: { rules: Rule[]; day: string }) {
  return (
    <section
      className="space-y-3 rounded-panel border border-line bg-subtle p-4"
      aria-labelledby="rules-explained-title"
    >
      <div className="flex items-center justify-between gap-2">
        <h2 id="rules-explained-title" className="font-semibold">
          Rules explained
        </h2>
        <StatusBadge status="info">{day}</StatusBadge>
      </div>
      {rules.length ? (
        <ul className="space-y-2">
          {rules.map(rule => (
            <li
              key={rule.id}
              className="rounded-panel border border-line bg-surface px-3 py-2"
            >
              <Bdi>{ruleLabel(rule)}</Bdi>
              <span className="ml-2 text-sm text-muted">
                {rule.lines.length} lines ·{' '}
                {resolveRuleLines(rule, day).filter(line => line.active).length} active
              </span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-muted">No rules are available for this day.</p>
      )}
    </section>
  )
}

export function RulesPack({
  rules,
  day,
  onClose,
}: {
  rules: Rule[]
  day: string
  onClose: () => void
}) {
  return (
    <section
      className="space-y-3 rounded-panel border border-line p-4"
      aria-labelledby="rules-pack-title"
    >
      <div className="flex items-center justify-between gap-2">
        <h2 id="rules-pack-title" className="font-semibold">
          Rules pack
        </h2>
        <Button variant="ghost" onClick={onClose}>
          Close
        </Button>
      </div>
      <p className="text-sm text-muted">
        Effective rule lines for {day}. This view is generated from the same catalogue rows used
        by the editor.
      </p>
      <ol className="space-y-2">
        {rules.flatMap(rule =>
          resolveRuleLines(rule, day)
            .filter(line => line.active)
            .map(line => (
              <li
                key={`${rule.id}-${line.id}`}
                className="rounded-panel border border-line bg-subtle px-3 py-2"
              >
                <Bdi>{ruleLabel(rule)}</Bdi>
                <span className="ml-2 text-sm text-muted">
                  {line.effectiveSeverity} · {line.id}
                </span>
              </li>
            )),
        )}
      </ol>
    </section>
  )
}

type RulesCatalogueProps = {
  onSelect?: (rule: Rule) => void
  onRules?: (rules: Rule[]) => void
  orgId?: string
  deptId?: string
  session?: Session
}

export function RulesCatalogue({
  onSelect,
  onRules,
  orgId,
  deptId,
  session,
}: RulesCatalogueProps) {
  const sessionQuery = useQuery({
    queryKey: ['v2', 'session'],
    queryFn: bootstrapSession,
    enabled: !session,
  })
  const activeSession = session ?? sessionQuery.data
  const activeOrgId = orgId ?? activeSession?.orgId
  const activeDeptId = deptId ?? activeSession?.deptId
  const catalogueQuery = useQuery({
    queryKey: rulesQueryKey(activeOrgId, activeDeptId),
    queryFn: async () => {
      const params = new URLSearchParams({ version: '2', include_hidden: 'true' })
      if (activeOrgId) params.set('organisation_id', activeOrgId)
      if (activeDeptId) params.set('department_id', activeDeptId)
      return request<RulesResponse>(`/api/rules/catalogue?${params.toString()}`)
    },
    enabled: Boolean(activeOrgId || activeDeptId),
  })
  const result = catalogueQuery.data
  const rules = useMemo(
    () => result?.rules ?? result?.entries?.map(entry => ruleFromCatalogueEntry(entry)) ?? [],
    [result],
  )
  const [day, setDay] = useState(() => new Date().toISOString().slice(0, 10))
  const [query, setQuery] = useState('')
  const [showExplained, setShowExplained] = useState(false)
  const [showPack, setShowPack] = useState(false)
  const deferredQuery = useDeferredValue(query)

  useEffect(() => {
    if (result?.day) setDay(result.day)
    onRules?.(rules)
  }, [onRules, result?.day, rules])

  const visible = useMemo(() => {
    const needle = deferredQuery.trim().toLowerCase()
    return rules.filter(
      rule =>
        !needle ||
        [
          ruleLabel(rule),
          rule.kind,
          rule.family,
          ...rule.lines.map(line => JSON.stringify([line.who, line.where])),
        ]
          .join(' ')
          .toLowerCase()
          .includes(needle),
    )
  }, [deferredQuery, rules])
  const families = useMemo(() => {
    const groups = new Map<string, Rule[]>()
    visible.forEach(rule => {
      const key = rule.family || 'Rules'
      groups.set(key, [...(groups.get(key) ?? []), rule])
    })
    return [...groups.entries()]
  }, [visible])
  const today = () => setDay(new Date().toISOString().slice(0, 10))
  const error = catalogueQuery.isError ? 'Rules could not be loaded. Try again.' : ''

  return (
    <section aria-labelledby="v2-rules-title" className="space-y-4">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 id="v2-rules-title" className="text-xl font-semibold">
            Rules workbench
          </h1>
          <p className="mt-1 text-muted">Review effective rules, safety locks, and blueprint drift.</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" onClick={today}>
            Today
          </Button>
          <Button
            variant="outline"
            onClick={() => {
              setShowExplained(value => !value)
              setShowPack(false)
            }}
          >
            {showExplained ? 'Hide explained' : 'Rules explained'}
          </Button>
          <Button
            variant="outline"
            onClick={() => {
              setShowPack(value => !value)
              setShowExplained(false)
            }}
          >
            {showPack ? 'Hide pack' : 'Rules pack'}
          </Button>
        </div>
      </div>
      <RuleHealthStrip rules={rules} day={day} health={result?.health} />
      {rules.some(rule => blueprintDrift(rule).drifted) ? (
        <div
          className="rounded-panel border border-warn-line bg-warn-soft px-3 py-2"
          role="status"
        >
          <StatusBadge status="warn">Blueprint drift</StatusBadge>
          <span className="ml-2 text-sm">
            Some rules differ from the organisation blueprint. Open a rule to review and propose an
            update.
          </span>
        </div>
      ) : null}
      <label className="block max-w-xl">
        <span className="v2-sr-only">Search rules</span>
        <Input value={query} onChange={event => setQuery(event.target.value)} placeholder="Search rules" />
      </label>
      {error ? <p role="alert" className="text-err">{error}</p> : null}
      {showExplained ? <RulesExplained rules={visible} day={day} /> : null}
      {showPack ? <RulesPack rules={visible} day={day} onClose={() => setShowPack(false)} /> : null}
      <div className="space-y-4">
        {families.map(([family, items]) => (
          <section
            key={family}
            aria-labelledby={`family-${family}`}
            className="overflow-auto rounded-panel border border-line"
          >
            <h2 id={`family-${family}`} className="border-b border-line bg-subtle px-3 py-2 font-medium">
              <Bdi>{family}</Bdi>
            </h2>
            <table className="w-full border-collapse text-left text-sm">
              <thead className="bg-subtle">
                <tr>
                  <th scope="col" className="border-b border-line px-3 py-2">Rule</th>
                  <th scope="col" className="border-b border-line px-3 py-2">Lines</th>
                  <th scope="col" className="border-b border-line px-3 py-2">State</th>
                  <th scope="col" className="border-b border-line px-3 py-2">Blueprint</th>
                </tr>
              </thead>
              <tbody>
                {items.map(rule => {
                  const lines = resolveRuleLines(rule, day)
                  const drift = blueprintDrift(rule)
                  return (
                    <tr key={rule.id} className="hover:bg-subtle">
                      <td className="border-b border-line px-3 py-2">
                        <Button variant="ghost" onClick={() => onSelect?.(rule)}>
                          {tokenParts(ruleLabel(rule), deferredQuery)}
                        </Button>
                        <div className="text-xs text-muted"><Bdi>{rule.kind}</Bdi></div>
                      </td>
                      <td className="border-b border-line px-3 py-2">
                        {lines.filter(line => line.active).length} active
                      </td>
                      <td className="border-b border-line px-3 py-2">
                        {rule.lines.some(line => line.severity === 'mandatory') ? (
                          <StatusBadge status="info">Mandatory</StatusBadge>
                        ) : (
                          <StatusBadge status="neutral">Configured</StatusBadge>
                        )}
                      </td>
                      <td className="border-b border-line px-3 py-2">
                        {drift.drifted ? (
                          <StatusBadge status="warn">Drifted</StatusBadge>
                        ) : (
                          <StatusBadge status="ok">Aligned</StatusBadge>
                        )}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </section>
        ))}
        {!visible.length && !error ? (
          <p className="rounded-panel border border-line p-6 text-muted">No rules match this search.</p>
        ) : null}
      </div>
    </section>
  )
}
