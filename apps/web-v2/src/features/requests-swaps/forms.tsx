import { TZDate } from '@date-fns/tz'
import { format, isValid, parse } from 'date-fns'
import {
  useEffect,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from 'react'
import { ApiError } from '../../core/api/client'
import { Button, Combobox, Input, Select, Textarea } from '../../ui/primitives'
import { readLeaveTypes, readSwapChoices } from './api'
import type {
  LeaveBalance,
  RequestKind,
  SessionLike,
  SwapOption,
  SwapOptions,
} from './types'

type FieldProps = {
  label: string
  required?: boolean
  error?: string
  children: ReactNode
}

function Field({ label, required, error, children }: FieldProps) {
  return (
    <div className="space-y-1">
      <label className="block text-sm font-medium">
        <span>
          {label}{' '}
          <span className="text-muted">
            ({required ? 'required' : 'optional'})
          </span>
        </span>
        {children}
      </label>
      {error ? (
        <p role="alert" className="text-sm text-err">
          {error}
        </p>
      ) : null}
    </div>
  )
}

export function localDateLabel(value: string, timezone = 'UTC') {
  if (!value) return ''
  const parsed = new TZDate(`${value}T12:00:00`, timezone)
  return isValid(parsed) ? format(parsed, 'd MMM yyyy') : value
}

type DateFieldProps = {
  label: string
  value: string
  onChange: (value: string) => void
  required?: boolean
  error?: string
}

function DateField({ label, value, onChange, required, error }: DateFieldProps) {
  const valid = !value || isValid(parse(value, 'yyyy-MM-dd', new Date()))
  const message = error ?? (!valid ? 'Use YYYY-MM-DD.' : undefined)
  return (
    <Field label={label} required={required} error={message}>
      <Input
        type="text"
        inputMode="numeric"
        placeholder="YYYY-MM-DD"
        value={value}
        onChange={event => onChange(event.target.value)}
        aria-label={label}
        aria-invalid={message ? 'true' : undefined}
      />
    </Field>
  )
}

type TimeFieldProps = {
  label: string
  value: string
  onChange: (value: string) => void
  required?: boolean
  error?: string
}

function TimeField({ label, value, onChange, required, error }: TimeFieldProps) {
  return (
    <Field label={label} required={required} error={error}>
      <Input
        type="text"
        inputMode="numeric"
        placeholder="HH:MM"
        value={value}
        onChange={event => onChange(event.target.value)}
        aria-label={label}
        aria-invalid={error ? 'true' : undefined}
      />
    </Field>
  )
}

const nextDate = (value: string) => {
  const parsed = parse(value, 'yyyy-MM-dd', new Date())
  if (!isValid(parsed)) return value
  parsed.setDate(parsed.getDate() + 1)
  return format(parsed, 'yyyy-MM-dd')
}

const validDate = (value: string) =>
  !!value && isValid(parse(value, 'yyyy-MM-dd', new Date()))

const validTime = (value: string) =>
  /^([01]\d|2[0-3]):[0-5]\d$/.test(value) || value === '24:00'

const WEEKDAYS = [
  'Monday',
  'Tuesday',
  'Wednesday',
  'Thursday',
  'Friday',
  'Saturday',
  'Sunday',
]

const weekdayValues = (value: string) =>
  value
    .split(',')
    .map(item => item.trim().toLowerCase())
    .filter(Boolean)
    .map(item => {
      const index = WEEKDAYS.findIndex(
        day =>
          day.toLowerCase() === item || day.slice(0, 3).toLowerCase() === item,
      )
      return index
    })
    .filter(index => index >= 0)

export type Submission = {
  kind: string
  payload: Record<string, unknown>
}

type RequestFormProps = {
  kind: RequestKind
  balances: LeaveBalance[]
  swapOptions: SwapOptions
  session?: SessionLike
  onSubmit: (submission: Submission) => Promise<void>
  onCancel: () => void
}

export function RequestForm({
  kind,
  balances,
  swapOptions,
  session,
  onSubmit,
  onCancel,
}: RequestFormProps) {
  const [start, setStart] = useState('')
  const [end, setEnd] = useState('')
  const [from, setFrom] = useState('08:00')
  const [until, setUntil] = useState('16:00')
  const [leaveType, setLeaveType] = useState('')
  const [reason, setReason] = useState('')
  const [wishKind, setWishKind] = useState('prefer_off')
  const [dutyType, setDutyType] = useState('')
  const [days, setDays] = useState('')
  const [duty, setDuty] = useState('')
  const [recipient, setRecipient] = useState('')
  const [message, setMessage] = useState('')
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [serverError, setServerError] = useState('')
  const firstInvalid = useRef<HTMLDivElement>(null)
  const [leaveTypes, setLeaveTypes] = useState<Array<{ id: string; name: string }>>(
    [],
  )
  const [recipients, setRecipients] = useState<SwapOption[]>([])
  const [checking, setChecking] = useState(false)

  useEffect(() => {
    if (kind !== 'leave') return
    void readLeaveTypes()
      .then(setLeaveTypes)
      .catch(() => setLeaveTypes([]))
  }, [kind])

  useEffect(() => {
    if (kind !== 'swap' || !duty) {
      setRecipients([])
      return
    }
    setChecking(true)
    void readSwapChoices(duty)
      .then(value =>
        setRecipients((value.recipients ?? []).filter(row => row.eligible !== false)),
      )
      .catch(() => setRecipients([]))
      .finally(() => setChecking(false))
  }, [kind, duty])

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    setServerError('')
    const next: Record<string, string> = {}
    const weekdayList = weekdayValues(days)

    if (!validDate(start)) next.start = 'Enter a valid start date.'
    if (!validDate(end || start)) next.end = 'Enter a valid end date.'
    if (start && end && end < start) {
      next.end = 'End date must be on or after the start date.'
    }
    if (
      (kind === 'leave' || kind === 'overtime' || kind === 'availability') &&
      (!validTime(from) || !validTime(until))
    ) {
      next.from = 'Use HH:MM for both times.'
    }
    if (
      (kind === 'leave' || kind === 'overtime' || kind === 'availability') &&
      validTime(from) &&
      validTime(until) &&
      until <= from
    ) {
      next.until = 'Until must be after From.'
    }
    if (kind === 'leave' && !leaveType) next.leaveType = 'Choose a leave type.'
    if (kind === 'leave' && reason.trim().length < 3) {
      next.reason = 'Enter at least 3 characters.'
    }
    if (
      kind === 'wish' &&
      ['prefer_shift_type', 'avoid_shift_type'].includes(wishKind) &&
      !dutyType.trim()
    ) {
      next.dutyType = 'Choose a duty type.'
    }
    if (kind !== 'swap' && !session?.personId) {
      next.person = 'Your person link is required to submit this request.'
    }
    if (
      (kind === 'availability' || kind === 'overtime') &&
      !weekdayList.length
    ) {
      next.days = 'Enter weekdays such as Monday, Wednesday.'
    }
    if (kind === 'swap' && (!duty || checking || !recipients.length)) {
      next.duty = checking
        ? 'Checking eligible colleagues…'
        : 'Choose a duty with an eligible colleague.'
    }
    if (kind === 'swap' && !recipient) next.recipient = 'Choose a colleague.'
    setErrors(next)
    if (Object.keys(next).length) {
      requestAnimationFrame(() => firstInvalid.current?.focus())
      return
    }

    const dateEnd = end || start
    const personId = session?.personId
    const assignment = (swapOptions.assignments ?? []).find(
      row => (row.assignment_id ?? row.id) === duty,
    )
    const swapExpiry =
      assignment?.expires_at ??
      assignment?.start ??
      new Date(Date.now() + 24 * 60 * 60 * 1000).toISOString()
    const submission: Submission =
      kind === 'leave'
        ? {
            kind: 'request.create',
            payload: {
              kind: 'leave',
              person_id: personId,
              start: `${start}T00:00:00Z`,
              end: `${nextDate(dateEnd)}T00:00:00Z`,
              leave_type_id: leaveType,
              private_reason: reason.trim(),
            },
          }
        : kind === 'wish'
          ? {
              kind: 'wish.create',
              payload: {
                person_id: personId,
                first_day: start,
                last_day: dateEnd,
                kind: wishKind,
                assignment_type_id: [
                  'prefer_shift_type',
                  'avoid_shift_type',
                ].includes(wishKind)
                  ? dutyType || null
                  : null,
                points: 1,
                note: reason.trim(),
              },
            }
          : kind === 'overtime'
            ? {
                kind: 'request.create',
                payload: {
                  kind: 'overtime_availability',
                  person_id: personId,
                  starts_on: start,
                  ends_on: nextDate(dateEnd),
                  weekdays: weekdayList,
                  start_time: from,
                  end_time: until,
                  assignment_type_id: dutyType || null,
                  note: reason.trim(),
                },
              }
            : kind === 'availability'
              ? {
                  kind: 'availability_pattern.propose',
                  payload: {
                    person_id: personId,
                    weekdays: weekdayList,
                    start_time: from,
                    end_time: until,
                    starts_on: start,
                    ends_on: end || null,
                    note: reason.trim(),
                  },
                }
              : {
                  kind: 'swap.offer',
                  payload: {
                    kind: 'exchange',
                    publication_id: assignment?.publication_id,
                    assignment_id: duty,
                    recipient_person_id: recipient,
                    expires_at: swapExpiry,
                    reason: message.trim(),
                  },
                }

    try {
      await onSubmit(submission)
    } catch (cause) {
      if (cause instanceof ApiError) {
        setErrors(current => ({ ...current, ...(cause.refusal.fields ?? {}) }))
        setServerError(cause.refusal.message)
      } else {
        setServerError('Request refused. Review the highlighted fields and try again.')
      }
    }
  }

  const dutyOptions = (swapOptions.assignments ?? [])
    .map(row => ({
      value: row.assignment_id ?? row.id ?? '',
      label: row.label ?? row.name ?? row.type ?? row.assignment_id ?? 'Duty',
    }))
    .filter(row => row.value)
  const recipientOptions = recipients
    .map(row => ({
      value: row.id ?? '',
      label: row.display_name ?? row.name ?? row.id ?? 'Colleague',
    }))
    .filter(row => row.value)

  return (
    <form
      onSubmit={submit}
      noValidate
      className="space-y-4"
      aria-label={`${kind} submission form`}
    >
      <div ref={firstInvalid} tabIndex={-1} className="grid gap-4 sm:grid-cols-2">
        {kind === 'leave' || kind === 'overtime' || kind === 'availability' ? (
          <>
            <DateField
              label="Starting date"
              value={start}
              onChange={setStart}
              required
              error={errors.start}
            />
            <DateField
              label={
                kind === 'overtime'
                  ? 'Ending date (exclusive)'
                  : 'Ending date (included)'
              }
              value={end}
              onChange={setEnd}
              required={kind !== 'availability'}
              error={errors.end}
            />
          </>
        ) : null}
        {kind === 'wish' ? (
          <>
            <DateField
              label="First preference date"
              value={start}
              onChange={setStart}
              required
              error={errors.start}
            />
            <DateField
              label="Last preference date (included)"
              value={end}
              onChange={setEnd}
              required
              error={errors.end}
            />
          </>
        ) : null}
        {kind === 'leave' ? (
          <Field label="Leave type" required error={errors.leaveType}>
            <Select
              ariaLabel="Leave type"
              value={leaveType}
              onValueChange={setLeaveType}
              options={leaveTypes.map(row => ({ value: row.id, label: row.name }))}
              placeholder="Choose a leave type"
            />
          </Field>
        ) : null}
        {kind === 'wish' ? (
          <>
            <Field label="Preference" required error={errors.wishKind}>
              <Select
                ariaLabel="Preference"
                value={wishKind}
                onValueChange={setWishKind}
                options={[
                  { value: 'prefer_off', label: 'Prefer time off' },
                  { value: 'prefer_on', label: 'Prefer working' },
                  {
                    value: 'prefer_shift_type',
                    label: 'Prefer a duty type',
                  },
                  {
                    value: 'avoid_shift_type',
                    label: 'Avoid a duty type',
                  },
                  {
                    value: 'max_days_in_row',
                    label: 'Limit consecutive days',
                  },
                ]}
              />
            </Field>
            <Field
              label="Duty type"
              required={
                wishKind === 'prefer_shift_type' || wishKind === 'avoid_shift_type'
              }
              error={errors.dutyType}
            >
              <Input
                value={dutyType}
                onChange={event => setDutyType(event.target.value)}
                placeholder="Choose a duty type ID"
                aria-label="Duty type"
              />
            </Field>
          </>
        ) : null}
        {kind === 'availability' || kind === 'overtime' ? (
          <Field label="Weekdays" required error={errors.days}>
            <Input
              value={days}
              onChange={event => setDays(event.target.value)}
              placeholder="Monday, Wednesday"
              aria-label="Weekdays"
            />
          </Field>
        ) : null}
        {kind === 'swap' ? (
          <>
            <Field label="Your published duty" required error={errors.duty}>
              <Select
                ariaLabel="Your published duty"
                value={duty}
                onValueChange={setDuty}
                options={dutyOptions}
                placeholder="Choose a duty"
              />
            </Field>
            <Field label="Eligible colleague" required error={errors.recipient}>
              <Combobox
                ariaLabel="Eligible colleague"
                value={recipient}
                onValueChange={setRecipient}
                options={recipientOptions}
                placeholder={checking ? 'Checking eligibility…' : 'Search colleagues'}
              />
            </Field>
          </>
        ) : null}
        {kind === 'leave' || kind === 'overtime' || kind === 'availability' ? (
          <>
            <TimeField
              label="From"
              value={from}
              onChange={setFrom}
              required
              error={errors.from}
            />
            <TimeField
              label="Until"
              value={until}
              onChange={setUntil}
              required
              error={errors.until}
            />
          </>
        ) : null}
      </div>
      {serverError ? (
        <p role="alert" className="rounded-control border border-err p-3 text-err">
          {serverError}
        </p>
      ) : null}
      {kind === 'leave' && balances.length ? (
        <p role="status" className="rounded-control border border-line bg-subtle p-3 text-sm">
          Leave balance{' '}
          {balances
            .map(
              balance =>
                `${balance.name ?? 'Leave'} ${balance.remaining ?? balance.available ?? 0}${balance.unit ? ` ${balance.unit}` : ''}`,
            )
            .join(' · ')}
        </p>
      ) : null}
      <Field
        label={kind === 'swap' ? 'Message to colleague' : 'Reason'}
        required={kind === 'leave'}
        error={errors.reason}
      >
        <Textarea
          value={kind === 'swap' ? message : reason}
          onChange={event =>
            kind === 'swap'
              ? setMessage(event.target.value)
              : setReason(event.target.value)
          }
          placeholder={
            kind === 'leave'
              ? 'Tell the approver why this leave is needed'
              : 'Add context for the approver'
          }
          aria-label={kind === 'swap' ? 'Message to colleague' : 'Reason'}
        />
      </Field>
      <div className="flex flex-wrap justify-end gap-2">
        <Button variant="secondary" onClick={onCancel}>
          Cancel
        </Button>
        <Button variant="primary" type="submit">
          Submit {kind}
        </Button>
      </div>
    </form>
  )
}
