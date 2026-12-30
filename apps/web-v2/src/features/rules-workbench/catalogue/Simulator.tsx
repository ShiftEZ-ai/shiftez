import { useMemo, useState } from 'react'
import { Bdi, Button, Input, StatusBadge } from '../../../ui/primitives'
import type { ConditionFacts } from '../model/conditionAst'
import { evaluateCondition } from '../model/conditionAst'
import type { Rule } from '../model/ruleModel'
import { resolveRuleLines } from '../model/ruleModel'

type Props = {
  rules: Rule[]
  facts?: ConditionFacts
}

export function RuleSimulator({ rules, facts = {} }: Props) {
  const [personId, setPersonId] = useState('')
  const [date, setDate] = useState(() => new Date().toISOString().slice(0, 10))
  const [ran, setRan] = useState(false)
  const winning = useMemo(
    () =>
      ran
        ? rules.flatMap(rule =>
            resolveRuleLines(rule, date)
              .filter(
                line =>
                  line.active &&
                  (!line.who || evaluateCondition(line.who, { ...facts, person_id: personId })),
              )
              .map(line => ({ rule, line })),
          )
        : [],
    [date, facts, personId, ran, rules],
  )

  return (
    <section
      className="space-y-3 rounded-panel border border-line p-4"
      aria-labelledby="simulator-title"
    >
      <div className="flex items-center justify-between gap-2">
        <h2 id="simulator-title" className="font-semibold">Which rule applies?</h2>
        <StatusBadge status="info">Client simulator</StatusBadge>
      </div>
      <p className="text-sm text-muted">
        Run the client condition evaluator against every rule currently loaded for this department.
      </p>
      <div className="grid gap-3 sm:grid-cols-2">
        <label>
          <span className="text-sm">Person</span>
          <Input
            value={personId}
            onChange={event => setPersonId(event.target.value)}
            placeholder="Person ID"
          />
        </label>
        <label>
          <span className="text-sm">As of date</span>
          <Input
            type="text"
            inputMode="numeric"
            value={date}
            onChange={event => setDate(event.target.value)}
            placeholder="YYYY-MM-DD"
          />
        </label>
      </div>
      <Button variant="primary" onClick={() => setRan(true)}>
        Show winning rules
      </Button>
      {ran ? (
        <div aria-live="polite">
          {winning.length ? (
            winning.map(({ rule, line }) => (
              <p
                key={`${rule.id}-${line.id}`}
                className="rounded-panel bg-subtle px-3 py-2"
              >
                <Bdi>{rule.name ?? rule.kind}</Bdi>
                <span className="ml-2 text-muted">
                  {line.effectiveSeverity ?? line.severity ?? 'mandatory'} · {line.id}
                </span>
              </p>
            ))
          ) : (
            <p className="text-muted">No matching active rules for this person and date.</p>
          )}
        </div>
      ) : null}
    </section>
  )
}
