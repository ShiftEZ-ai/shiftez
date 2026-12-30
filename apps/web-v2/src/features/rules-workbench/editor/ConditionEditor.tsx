import { useMemo } from 'react'
import { Bdi, Button, Input, Select, StatusBadge } from '../../../ui/primitives'
import type { Condition, ConditionNode, RelativeOperand } from '../model/conditionAst'
import { conditionFactLine, isConditionGroup, isRelativeOperand } from '../model/conditionAst'

const operators = [
  { value: 'any', label: 'is any of' },
  { value: 'all', label: 'has all of' },
  { value: 'none', label: 'is not' },
  { value: 'contains', label: 'contains' },
  { value: 'empty', label: 'is empty' },
  { value: 'not_empty', label: 'is not empty' },
]
const relative: RelativeOperand[] = [
  { kind: 'relative', token: 'my department' },
  { kind: 'relative', token: 'my team' },
  { kind: 'relative', token: 'this rota' },
]

export type ConditionEditorProps = {
  value: ConditionNode
  onChange?: (value: ConditionNode) => void
  readOnly?: boolean
  labels?: Record<string, string>
  facts?: Record<string, string[]>
}

function Token({ children, onRemove }: { children: string; onRemove?: () => void }) {
  return (
    <span className="inline-flex items-center gap-1 rounded-control border border-line bg-subtle px-2 py-1">
      <Bdi>{children}</Bdi>
      {onRemove ? (
        <Button variant="ghost" aria-label={`Remove ${children}`} onClick={onRemove}>
          ×
        </Button>
      ) : null}
    </span>
  )
}

function Leaf({ value, onChange, readOnly, labels, facts }: Omit<ConditionEditorProps, 'value'> & { value: Condition }) {
  const values = (value.values ?? (value.value === undefined || value.value === null ? [] : [value.value])) as Array<string | RelativeOperand>
  const options = useMemo(
    () => facts?.[value.field]?.map(item => ({ value: item, label: item })) ?? [],
    [facts, value.field],
  )
  if (readOnly) {
    return (
      <p className="rounded-panel border border-line bg-subtle px-3 py-2" aria-label="Condition fact">
        <Bdi>{conditionFactLine(value, labels)}</Bdi>
      </p>
    )
  }
  const update = (patch: Partial<Condition>) => onChange?.({ ...value, ...patch })
  const add = (operand: string | RelativeOperand) =>
    update({ values: [...values, operand as string | RelativeOperand] })

  return (
    <div className="space-y-2 rounded-panel border border-line p-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-muted">Where</span>
        <Token>{labels?.[value.field] ?? value.field}</Token>
        <Select
          ariaLabel="Condition operator"
          value={value.op ?? 'any'}
          options={operators}
          onValueChange={op => update({ op: op as Condition['op'] })}
        />
      </div>
      {values.length ? (
        <div className="flex flex-wrap gap-2" aria-label="Condition values">
          {values.map((item, index) => (
            <Token
              key={`${String(item)}-${index}`}
              onRemove={() =>
                update({ values: values.filter((_, at) => at !== index) as Array<string | RelativeOperand> })
              }
            >
              {isRelativeOperand(item) ? item.token : String(item)}
            </Token>
          ))}
        </div>
      ) : (
        <p className="text-sm text-muted">Choose at least one value.</p>
      )}
      <div className="flex flex-wrap gap-2">
        <span className="text-sm text-muted">Add</span>
        {options.map(option => (
          <Button key={option.value} variant="outline" onClick={() => add(option.value)}>
            {option.label}
          </Button>
        ))}
        {relative.map(item => (
          <Button key={item.token} variant="outline" onClick={() => add(item)}>
            {item.token}
          </Button>
        ))}
        <label className="sr-only" htmlFor={`condition-value-${value.field}`}>
          Value
        </label>
        <Input
          id={`condition-value-${value.field}`}
          placeholder="Type a value"
          onKeyDown={event => {
            if (event.key === 'Enter' && event.currentTarget.value.trim()) {
              add(event.currentTarget.value.trim())
              event.currentTarget.value = ''
            }
          }}
        />
      </div>
    </div>
  )
}

export function ConditionEditor({ value, onChange, readOnly = false, labels = {}, facts = {} }: ConditionEditorProps) {
  if (!isConditionGroup(value)) {
    return <Leaf value={value} onChange={onChange} readOnly={readOnly} labels={labels} facts={facts} />
  }
  const updateChild = (index: number, child: ConditionNode) =>
    onChange?.({
      ...value,
      conditions: value.conditions.map((item, at) => (at === index ? child : item)),
    })
  const addCondition = (kind: 'relative' | 'fact') =>
    onChange?.({
      ...value,
      conditions: [
        ...value.conditions,
        kind === 'relative'
          ? { field: 'scope', op: 'any', values: ['my department'] }
          : { field: Object.keys(facts)[0] ?? 'person_id', op: 'any', values: [] },
      ],
    })

  return (
    <div className="space-y-2 rounded-panel border border-line p-3" aria-label="Condition group">
      <div className="flex flex-wrap items-center gap-2">
        <StatusBadge status="neutral">
          {value.match === 'any' ? 'Any' : 'All'} conditions
        </StatusBadge>
        {!readOnly ? (
          <Button
            variant="ghost"
            onClick={() => onChange?.({ ...value, match: value.match === 'any' ? 'all' : 'any' })}
          >
            Toggle match
          </Button>
        ) : null}
      </div>
      {value.conditions.map((child, index) => (
        <ConditionEditor
          key={index}
          value={child}
          onChange={next => updateChild(index, next)}
          readOnly={readOnly}
          labels={labels}
          facts={facts}
        />
      ))}
      {!readOnly ? (
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" onClick={() => addCondition('relative')}>
            Add relative condition
          </Button>
          <Button variant="outline" onClick={() => addCondition('fact')}>
            Add condition
          </Button>
        </div>
      ) : null}
    </div>
  )
}
