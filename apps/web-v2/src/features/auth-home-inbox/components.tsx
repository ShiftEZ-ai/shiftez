import { useState, type ReactNode } from 'react'
import { Button, Input, StatusBadge, Textarea } from '../../ui/primitives'
import { Bdi } from '../../ui/clinical'
import type { ApiRow, Notification } from './types'

export function Card({
  title,
  children,
  action,
}: {
  title: string
  children: ReactNode
  action?: ReactNode
}) {
  return (
    <section
      className="rounded-panel border border-line bg-surface p-4"
      aria-labelledby={`lane-${title.replaceAll(' ', '-')}`}
    >
      <header className="mb-3 flex items-center justify-between gap-3">
        <h2
          id={`lane-${title.replaceAll(' ', '-')}`}
          className="text-lg font-semibold"
        >
          <Bdi>{title}</Bdi>
        </h2>
        {action}
      </header>
      {children}
    </section>
  )
}
export function Empty({
  children = 'Nothing here yet.',
}: {
  children?: ReactNode
}) {
  return (
    <p className="text-sm text-muted" role="status">
      {children}
    </p>
  )
}
export function ErrorNotice({
  message,
  retry,
}: {
  message: string
  retry?: () => void
}) {
  return (
    <div
      className="rounded-control border border-err-line bg-err-soft p-3 text-sm text-err"
      role="alert"
    >
      <span>{message}</span>
      {retry ? (
        <Button className="ml-3" variant="secondary" onClick={retry}>
          Try again
        </Button>
      ) : null}
    </div>
  )
}
export function Row({ item, link }: { item: ApiRow; link?: string }) {
  const label = String(
    item.title ?? item.name ?? item.label ?? item.description ?? 'Update',
  )
  const content = (
    <>
      <Bdi>{label}</Bdi>
      {item.context ? (
        <span className="ml-2 text-sm text-muted">
          <Bdi>{String(item.context)}</Bdi>
        </span>
      ) : null}
    </>
  )
  return (
    <li className="flex min-h-11 items-center justify-between gap-3 border-b border-line py-2 last:border-b-0">
      {link ? (
        <a
          className="text-accent-text underline-offset-2 hover:underline"
          href={`#${link}`}
        >
          {content}
        </a>
      ) : (
        <span>{content}</span>
      )}
      {item.status ? (
        <StatusBadge status={String(item.status) === 'ok' ? 'ok' : 'neutral'}>
          {String(item.status)}
        </StatusBadge>
      ) : null}
    </li>
  )
}
export function List({
  rows,
  empty = 'Nothing here yet.',
}: {
  rows: ApiRow[]
  empty?: string
}) {
  return rows.length ? (
    <ul>
      {rows.map((item, index) => (
        <Row
          key={String(item.id ?? index)}
          item={item}
          link={
            typeof item.link_target === 'string' ? item.link_target : undefined
          }
        />
      ))}
    </ul>
  ) : (
    <Empty>{empty}</Empty>
  )
}
export function Person({ value }: { value: unknown }) {
  return <Bdi>{String(value ?? 'Someone')}</Bdi>
}
export function NotificationRow({
  item,
  onRead,
  busy,
}: {
  item: Notification
  onRead: (item: Notification) => void
  busy?: boolean
}) {
  const label = String(item.title ?? item.name ?? 'Notification')
  const target =
    typeof item.target === 'string'
      ? item.target
      : typeof item.destination === 'string'
        ? item.destination
        : undefined
  return (
    <li
      className={`flex min-h-11 items-start justify-between gap-3 border-b border-line py-3 ${item.read_at ? '' : 'bg-accent-soft/40'}`}
    >
      <div>
        <div className="font-medium">
          <Bdi>{label}</Bdi>
        </div>
        {item.message ? (
          <p className="text-sm text-muted">
            <Bdi>{String(item.message)}</Bdi>
          </p>
        ) : null}
        {target ? (
          <a
            className="text-sm text-accent-text underline-offset-2 hover:underline"
            href={`#${target}`}
          >
            Open
          </a>
        ) : null}
      </div>
      {item.read_at ? (
        <StatusBadge status="neutral">Read</StatusBadge>
      ) : (
        <Button
          variant="secondary"
          onClick={() => onRead(item)}
          busy={busy}
          disabledWhy={busy ? 'Waiting for the save receipt.' : undefined}
        >
          {busy ? 'Saving…' : 'Mark read'}
        </Button>
      )}
    </li>
  )
}
export function Receipt({ state }: { state: 'saved' | 'pending' | 'error' }) {
  const label =
    state === 'saved'
      ? 'Saved'
      : state === 'pending'
        ? 'Saving…'
        : 'Could not confirm save'
  return (
    <StatusBadge
      status={state === 'saved' ? 'ok' : state === 'error' ? 'err' : 'warn'}
    >
      {label}
    </StatusBadge>
  )
}
export function FeedbackForm({
  onSubmit,
  busy,
}: {
  onSubmit: (kind: string, message: string) => Promise<void>
  busy?: boolean
}) {
  return <FeedbackFields onSubmit={onSubmit} busy={busy} />
}
function FeedbackFields({
  onSubmit,
  busy,
}: {
  onSubmit: (kind: string, message: string) => Promise<void>
  busy?: boolean
}) {
  const [kind, setKind] = useState('problem')
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  return (
    <form
      className="grid gap-3"
      onSubmit={async (event) => {
        event.preventDefault()
        if (!message.trim()) {
          setError('Tell us what happened or what you would improve.')
          return
        }
        setError('')
        await onSubmit(kind, message.trim())
        setMessage('')
      }}
      noValidate
    >
      <label className="grid gap-1">
        <span>Type of feedback</span>
        <select
          className="v2-input"
          value={kind}
          onChange={(event) => setKind(event.target.value)}
        >
          <option value="problem">Problem</option>
          <option value="suggestion">Suggestion</option>
          <option value="confusing">Confusing</option>
          <option value="question">Question</option>
        </select>
      </label>
      <label className="grid gap-1">
        <span>Details</span>
        <Textarea
          value={message}
          onChange={(event) => setMessage(event.target.value)}
          aria-invalid={Boolean(error)}
          aria-describedby={error ? 'feedback-error' : undefined}
          maxLength={4000}
          required
        />
      </label>
      {error ? (
        <p id="feedback-error" className="text-sm text-err" role="alert">
          {error}
        </p>
      ) : null}
      <Button type="submit" variant="primary" busy={busy}>
        {busy ? 'Sending…' : 'Send feedback'}
      </Button>
    </form>
  )
}
