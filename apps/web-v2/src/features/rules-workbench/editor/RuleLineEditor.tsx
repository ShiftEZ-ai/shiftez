import { useMemo, useState } from 'react'
import { useCommand } from '../../../core/api/client'
import { can, type Session } from '../../../core/auth/session'
import { pushToast } from '../../../core/ui/toast'
import { ArmedConfirm, Bdi, Button, Input, Select, StatusBadge } from '../../../ui/primitives'
import type { ConditionNode } from '../model/conditionAst'
import type { Rule, RuleLine } from '../model/ruleModel'
import { ruleDiff } from '../model/ruleModel'
import { enforceSafetySeverity, safetyLockFor, type RuleSeverity } from '../model/safetyLock'
import { ConditionEditor } from './ConditionEditor'

const blankGroup = (field: string): ConditionNode => ({
  match: 'all',
  conditions: [{ field, op: 'any', values: [] }],
})

type Props = {
  rule: Rule
  line: RuleLine
  readOnly?: boolean
  onChange?: (line: RuleLine) => void
  session?: Session
}

export function RuleLineEditor({ rule, line, readOnly = false, onChange, session }: Props) {
  const [draft, setDraft] = useState(line)
  const [showDiff, setShowDiff] = useState(false)
  const [showException, setShowException] = useState(false)
  const [exceptionPerson, setExceptionPerson] = useState('')
  const [error, setError] = useState('')
  const lock = safetyLockFor(
    { kind: rule.kind, severity: draft.severity as RuleSeverity },
    rule.kind === 'minimum_cover',
  )
  const propose = useCommand<Record<string, unknown>, unknown>('/api/commands')
  const set = (next: RuleLine) => {
    setDraft(next)
    onChange?.(next)
  }
  const diff = useMemo(
    () => ruleDiff({ ...rule, lines: [line] }, { ...rule, lines: [draft] }),
    [draft, line, rule],
  )
  const proposalDisabledWhy = !session
    ? 'Checking permissions.'
    : can(session, 'rule.propose')
      ? undefined
      : 'You need rule.propose permission to propose a rule change.'
  const exceptionDisabledWhy = !session
    ? 'Checking permissions.'
    : can(session, 'exception.create')
      ? undefined
      : 'You need exception.create permission to propose an exception.'

  const submit = async () => {
    setError('')
    try {
      const safeSeverity = enforceSafetySeverity({
        kind: rule.kind,
        severity: draft.severity as RuleSeverity | undefined,
      }).severity
      const safeDraft = { ...draft, severity: safeSeverity }
      await propose({
        kind: 'rule.propose',
        target_id: rule.id,
        expected_revision: Number(rule.revision) || undefined,
        payload: { lines: [safeDraft] },
      })
      pushToast('Proposal saved', () => setDraft(line))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'The proposal could not be saved.')
    }
  }

  const exception = async () => {
    if (!exceptionPerson.trim()) return
    try {
      await propose({
        kind: 'exception.create',
        target_id: rule.id,
        payload: {
          person_id: exceptionPerson.trim(),
          line_id: draft.id,
          starts_on: draft.startsOn,
          ends_on: draft.endsOn,
        },
      })
      pushToast('Exception proposal saved')
      setExceptionPerson('')
      setShowException(false)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'The exception could not be saved.')
    }
  }

  const setCondition = (key: 'who' | 'where', value: ConditionNode) =>
    set({ ...draft, [key]: value })

  return (
    <article
      className="space-y-4 rounded-panel border border-line bg-surface p-4"
      aria-label="Rule line editor"
    >
      <header className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="font-semibold">Rule line</h2>
          <p className="text-sm text-muted"><Bdi>{draft.id}</Bdi></p>
        </div>
        {lock.isMandatory ? (
          <StatusBadge status="err">Safety · mandatory</StatusBadge>
        ) : (
          <StatusBadge status="neutral">{draft.severity ?? 'mandatory'}</StatusBadge>
        )}
      </header>
      {lock.isMandatory ? (
        <p className="rounded-panel border border-err-line bg-err-soft px-3 py-2 text-sm" role="note">
          {lock.explanation}. Advisory severity is unavailable for this rule kind.
        </p>
      ) : null}
      <div className="grid gap-3 sm:grid-cols-2">
        <label>
          <span className="text-sm">Starts on</span>
          <Input
            type="text"
            inputMode="numeric"
            placeholder="YYYY-MM-DD"
            value={draft.startsOn ?? ''}
            onChange={event => set({ ...draft, startsOn: event.target.value || null })}
            readOnly={readOnly}
          />
        </label>
        <label>
          <span className="text-sm">Ends on</span>
          <Input
            type="text"
            inputMode="numeric"
            placeholder="YYYY-MM-DD"
            value={draft.endsOn ?? ''}
            onChange={event => set({ ...draft, endsOn: event.target.value || null })}
            readOnly={readOnly}
          />
        </label>
      </div>
      <div>
        <h3 className="mb-2 text-sm font-medium">Who</h3>
        {draft.who ? (
          <ConditionEditor value={draft.who} onChange={value => setCondition('who', value)} readOnly={readOnly} />
        ) : (
          <p className="text-muted">Everyone</p>
        )}
        {!readOnly ? (
          <Button variant="ghost" onClick={() => set({ ...draft, who: blankGroup('person_id') })}>
            Add Who condition
          </Button>
        ) : null}
      </div>
      <div>
        <h3 className="mb-2 text-sm font-medium">Where</h3>
        {draft.where ? (
          <ConditionEditor value={draft.where} onChange={value => setCondition('where', value)} readOnly={readOnly} />
        ) : (
          <p className="text-muted">Every location</p>
        )}
        {!readOnly ? (
          <Button variant="ghost" onClick={() => set({ ...draft, where: blankGroup('location_id') })}>
            Add Where condition
          </Button>
        ) : null}
      </div>
      <label className="max-w-xs">
        <span className="text-sm">Severity</span>
        {lock.isMandatory || readOnly ? (
          <p className="v2-input" aria-describedby="safety-severity-reason">Mandatory</p>
        ) : (
          <Select
            ariaLabel="Rule severity"
            value={lock.effectiveSeverity}
            options={[
              { value: 'mandatory', label: 'Mandatory' },
              { value: 'medium', label: 'Advisory' },
              { value: 'low', label: 'Low advisory' },
            ]}
            onValueChange={severity => set({ ...draft, severity })}
          />
        )}
      </label>
      <div id="safety-severity-reason" className="text-sm text-muted">{lock.explanation}</div>
      <div className="flex flex-wrap gap-2">
        {!readOnly ? (
          <Button variant="secondary" onClick={() => setShowDiff(value => !value)}>
            {showDiff ? 'Hide diff' : 'Review diff'}
          </Button>
        ) : null}
        {!readOnly ? (
          exceptionDisabledWhy ? (
            <Button variant="outline" disabled disabledWhy={exceptionDisabledWhy}>
              Exceptions
            </Button>
          ) : (
            <Button variant="outline" onClick={() => setShowException(value => !value)}>
              Exceptions
            </Button>
          )
        ) : null}
        {!readOnly ? (
          proposalDisabledWhy ? (
            <Button disabled disabledWhy={proposalDisabledWhy}>
              Propose change
            </Button>
          ) : (
            <ArmedConfirm onConfirm={() => void submit()} label="Confirm proposal">
              Propose change
            </ArmedConfirm>
          )
        ) : null}
      </div>
      {showException ? (
        <div className="space-y-2 rounded-panel border border-line bg-subtle p-3">
          <h3 className="font-medium">Per-person relaxation</h3>
          <p className="text-sm text-muted">
            Propose a dated exception for one person. The safety lock still applies to the base rule.
          </p>
          <Input
            aria-label="Person ID"
            value={exceptionPerson}
            onChange={event => setExceptionPerson(event.target.value)}
            placeholder="Person ID"
          />
          <ArmedConfirm onConfirm={() => void exception()} label="Confirm exception">
            Propose exception
          </ArmedConfirm>
        </div>
      ) : null}
      {showDiff ? (
        <div role="region" aria-label="Rule line diff" className="rounded-panel border border-line bg-subtle p-3">
          <h3 className="font-medium">Proposal diff</h3>
          {diff.length ? (
            diff.map(change => (
              <p key={change.path} className="text-sm">
                <code>{change.path}</code> changed
              </p>
            ))
          ) : (
            <p className="text-muted">No changes</p>
          )}
        </div>
      ) : null}
      {error ? <p role="alert" className="text-err">{error}</p> : null}
    </article>
  )
}
