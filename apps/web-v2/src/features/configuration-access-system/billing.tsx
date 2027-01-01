import { useCallback, useState, type FormEvent, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import type {
  BillingAccount, BillingDetails, BillingDetailsInput, BillingOverview, BillingPlan, BillingPlanList,
  Command, CommandName, Decision, InvoiceSettings, InvoiceSettingsInput, InvoiceSettingsReply,
  PlanChoiceInput, PlanTerms, Subscription,
} from '../../contracts/types'
import { ApiError, command, isAccessDenied, request, requireSession, UnconfirmedSave } from '../../core/api/client'
import type { Session } from '../../core/auth/session'
import { pushToast } from '../../core/ui/toast'
import { scopedKey } from '../../core/query/client'
import { Bdi, Button, Dialog, Input, StatusBadge, Textarea, UnsavedGuard } from '../../ui/primitives'
import { CollectionPage } from '../../ui/shared/CollectionPage'
import { FALLBACK_DESCRIPTORS } from './descriptors'

const statusLabels = { none: 'No plan', trial: 'Trial', trial_ended: 'Trial ended', active: 'Active', ended: 'Ended' }

function money(minor: number, currency: string) {
  const format = new Intl.NumberFormat(undefined, { style: 'currency', currency, currencyDisplay: 'code' })
  return format.format(minor / 10 ** (format.resolvedOptions().maximumFractionDigits ?? 2))
}

function price(plan: PlanTerms) {
  const perPerson = plan.person_price_minor
  return `${money(plan.price_minor, plan.currency)}${perPerson ? ' + ' + money(perPerson, plan.currency) + ' per active person' : ''} / ${plan.interval}`
}

function PlanRow({ plan, children }: { plan: BillingPlan; children: ReactNode }) {
  return <li className="flex flex-wrap items-center justify-between gap-3 border-b border-line py-3">
    <div className="min-w-0">
      <strong><Bdi>{plan.name}</Bdi></strong>
      {plan.description && <p>{plan.description}</p>}
      <p className="tabular-nums">{price(plan)}</p>
      <p className="text-sm text-muted">Active people {plan.limits?.people ?? 'unlimited'} · Departments {plan.limits?.departments ?? 'unlimited'}</p>
    </div>
    <div className="flex flex-wrap items-center gap-2">{children}</div>
  </li>
}

type Action = { title: string; confirm: string; summary?: ReactNode } & (
  | { kind: 'billing.details.save'; target: BillingDetails | null; organisation: string }
  | { kind: 'billing.settings.save'; target: InvoiceSettings | null }
  | { kind: 'billing.plan.choose'; target: BillingPlan; trial: boolean; subscriptionRevision: number | null }
  | { kind: 'billing.subscription.end' | 'billing.subscription.resume'; target: Subscription }
)

function change(action: Action, form: FormData): Command & { kind: CommandName } {
  const value = (name: string) => String(form.get(name) ?? '').trim()
  const reason = value('reason')
  const { kind, target } = action
  let payload: BillingDetailsInput | InvoiceSettingsInput | PlanChoiceInput | Decision
  if (kind === 'billing.details.save' || kind === 'billing.settings.save') {
    const party = { name: value('name'), address: value('address'), tax_number: value('tax_number'), reason }
    payload = kind === 'billing.details.save' ? party : {
      ...party, tax_name: value('tax_name'), tax_rate_bp: Number(value('tax_rate_bp')),
      due_days: Number(value('due_days')), number_prefix: value('number_prefix'), bill_paused: form.has('bill_paused'),
    } satisfies InvoiceSettingsInput
  } else if (kind === 'billing.plan.choose') {
    payload = { trial: action.trial, subscription_revision: action.subscriptionRevision, reason } satisfies PlanChoiceInput
  } else payload = { reason }
  return { kind, target_id: target?.id, expected_revision: target?.revision, payload }
}

type Confirmation = { action: Action; close: () => void; reload: () => void; deny: (error: ApiError) => void; session: Session }

function ConfirmChange({ action, close, reload, deny, session }: Confirmation) {
  const [dirty, setDirty] = useState(false)
  const save = useMutation({
    gcTime: 0,
    mutationFn: async (form: FormData) => {
      await command('/api/commands', change(action, form), [], undefined, {
        generation: session.generation, receipts: !session.billingOnly,
      })
      requireSession(session.generation)
    },
    onError: error => { if (isAccessDenied(error)) deny(error) },
    onSuccess: () => { reload(); pushToast('Billing updated.') },
  })
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!save.isPending && !needsReload) save.mutate(new FormData(event.currentTarget))
  }
  const error = save.error instanceof ApiError ? save.error : undefined
  const fields = error?.refusal.fields ?? {}
  const needsReload = error instanceof UnconfirmedSave || error?.status === 409
  const dismiss = useCallback(() => {
    if (!save.isPending) (needsReload ? reload : close)()
  }, [close, reload, needsReload, save.isPending])
  const party = action.kind === 'billing.details.save' || action.kind === 'billing.settings.save'
  const field = (name: string, label: string, value?: string | number, required = true) => {
    const issue = fields[name] ?? fields[`payload.${name}`]
    const props = { name, disabled: save.isPending, defaultValue: value, required, 'aria-invalid': !!issue, 'aria-describedby': issue ? `error-${name}` : undefined }
    return <label className="grid gap-1">
      <span>{label}</span>
      {name === 'address' ? <Textarea {...props} /> : <Input {...props} type={typeof value === 'number' ? 'number' : 'text'} />}
      {issue && <span className="text-err" id={`error-${name}`}>{issue}</span>}
    </label>
  }
  return <Dialog open title={action.title} onOpenChange={dismiss}>
    <UnsavedGuard dirty={dirty}>
      <form className="mt-3 grid gap-3" onSubmit={submit} onChange={() => setDirty(true)}>
        {action.summary}
        {party && <>
          {field('name', 'Invoice name', action.target?.name ?? (action.kind === 'billing.details.save' ? action.organisation : ''))}
          {field('address', 'Address (optional)', action.target?.address, false)}
          {field('tax_number', 'Tax number (optional)', action.target?.tax_number, false)}
        </>}
        {action.kind === 'billing.settings.save' && <>
          {field('tax_name', 'Tax name', action.target?.tax_name)}
          {field('tax_rate_bp', 'Tax rate (basis points)', action.target?.tax_rate_bp ?? 0)}
          {field('due_days', 'Days to pay', action.target?.due_days ?? 0)}
          {field('number_prefix', 'Invoice prefix (optional)', action.target?.number_prefix, false)}
          <label><input type="checkbox" disabled={save.isPending} name="bill_paused" defaultChecked={action.target?.bill_paused} /> Bill paused days</label>
        </>}
        {field('reason', 'Reason')}
        {save.isError && <p role="alert" className="text-err">{error?.message ?? 'Could not save the change.'}</p>}
        <div className="flex flex-wrap justify-end gap-2">
          <Button onClick={dismiss} disabled={save.isPending}>Cancel</Button>
          {needsReload ? <Button onClick={reload}>Reload billing</Button> :
            <Button type="submit" variant={action.kind === 'billing.subscription.end' ? 'danger' : 'primary'} busy={save.isPending}>{action.confirm}</Button>}
        </div>
      </form>
    </UnsavedGuard>
  </Dialog>
}

function LoadState({ error, reload }: { error: unknown; reload: () => void }) {
  if (!error) return <p role="status">Loading billing…</p>
  return <div className="flex flex-wrap items-center gap-2">
    <p role="alert">{error instanceof ApiError ? error.message : 'Could not load billing.'}</p>
    {error instanceof ApiError && error.code === 'SESSION_CHANGED' ?
      <Button onClick={() => window.location.reload()}>Reload page</Button> : <Button onClick={reload}>Retry</Button>}
  </div>
}

function useBilling<T>(session: Session, scope: string, load: () => Promise<T>) {
  const client = useQueryClient()
  const [action, setAction] = useState<Action>()
  const [denied, setDenied] = useState<ApiError>()
  const queryKey = scopedKey(session.orgId, session.deptId, scope, session.id, session.generation)
  const query = useQuery({
    queryKey, enabled: !denied, retry: false,
    queryFn: async () => {
      requireSession(session.generation)
      const data = await load()
      requireSession(session.generation)
      return data
    },
  })
  const reload = () => { setAction(undefined); if (denied) setDenied(undefined); else void query.refetch() }
  const deny = (error: ApiError) => {
    setAction(undefined)
    setDenied(error)
    client.removeQueries({ queryKey, exact: true })
  }
  const dialog = action && !session.supportMode && <ConfirmChange action={action} session={session}
    close={() => setAction(undefined)} reload={reload} deny={deny} />
  return { query, setAction, dialog, error: denied ?? query.error, reload }
}

export function CustomerBilling({ session }: { session: Session }) {
  const { query, setAction, dialog, error, reload } = useBilling(session, 'billing', () =>
    Promise.all([request<BillingOverview>('/api/billing'), request<BillingAccount>('/api/billing/account')]))
  if (!query.data || error) return <LoadState error={error} reload={reload} />
  const [overview, account] = query.data
  const { subscription, status, usage } = overview
  const writable = !session.supportMode && !query.isFetching
  const choose = (plan: BillingPlan, trial: boolean) => {
    const total = plan.price_minor + (plan.person_price_minor ?? 0) * usage.people.used
    const switchingPaidPlan = !trial && status === 'active' && !!(subscription?.terms.price_minor || subscription?.terms.person_price_minor)
    setAction({
      kind: 'billing.plan.choose', target: plan, trial, subscriptionRevision: subscription?.revision ?? null,
      title: trial ? `Try ${plan.name}` : `Choose ${plan.name}`, confirm: trial ? 'Start trial' : 'Choose plan',
      summary: <div>
        <p>{price(plan)}</p>
        {trial ? <p>{status === 'trial' ? `Trial ends ${subscription?.trial_ends_on}.` : `${plan.trial_days} days free.`} No automatic charge.</p> :
          <p>Starting today, {money(total, plan.currency)} per full {plan.interval} for {usage.people.used} active people before tax.</p>}
        {switchingPaidPlan && <p>Your invoice will credit any charges for unused days on your previous plan. The total may be a credit.</p>}
      </div>,
    })
  }
  return <CollectionPage title={FALLBACK_DESCRIPTORS.billing.label} actions={writable &&
    <Button onClick={() => setAction({ kind: 'billing.details.save', title: 'Billing details', confirm: 'Save details',
      target: account.details, organisation: account.organisation_name })}>Billing details</Button>}>
    <div className="grid max-w-4xl gap-5 wrap-anywhere">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <p className="text-muted"><Bdi>{account.details?.name ?? account.organisation_name}</Bdi></p>
          {subscription && <strong><Bdi>{subscription.terms.name}</Bdi> · {price(subscription.terms)} </strong>}
          <StatusBadge status={status === 'active' ? 'ok' : 'neutral'}>{statusLabels[status]}</StatusBadge>
          {status === 'trial' && <p>Trial ends {subscription?.trial_ends_on}</p>}
          {status === 'active' && subscription?.ends_on && <p>Plan ends {subscription.ends_on}</p>}
          {account.currency && <p>Balance {money(account.balance_minor, account.currency)}</p>}
        </div>
        {writable && status === 'active' && subscription && (subscription.ends_on ?
          <Button onClick={() => setAction({ kind: 'billing.subscription.resume', target: subscription, title: 'Keep this plan?',
            confirm: 'Keep plan', summary: 'The plan continues at the same price.' })}>Keep plan</Button> :
          <Button onClick={() => setAction({ kind: 'billing.subscription.end', target: subscription, title: 'End this plan?',
            confirm: 'End plan', summary: `The plan ends on ${subscription.period_ends_on}. Choose a plan to add people or departments after that.` })}>End plan</Button>)}
      </div>
      <dl className="flex flex-wrap gap-5 border-y border-line py-3 tabular-nums">
        {(['people', 'departments'] as const).map(key => <div key={key}>
          <dt>{key === 'people' ? 'Active people' : 'Departments'}</dt>
          <dd>{usage[key].used}{usage[key].limit != null && ` of ${usage[key].limit}`}</dd>
        </div>)}
        <div><dt>Auto-schedule runs this month</dt><dd>{overview.auto_schedule_runs}</dd></div>
      </dl>
      <section>
        <h2 className="font-semibold">Plans</h2>
        {!overview.plans.length && <p>No plans available.</p>}
        <ul>{overview.plans.map(plan => {
          const same = plan.id === subscription?.plan_id
          const trial = !!plan.trial_days && (overview.trial_available || (status === 'trial' && !same))
          return <PlanRow key={plan.id} plan={plan}>
            {same && (status === 'active' || status === 'trial') && <StatusBadge status="info">Current</StatusBadge>}
            {writable && trial && <Button aria-label={`Start a trial of ${plan.name}`} onClick={() => choose(plan, true)}>Start trial</Button>}
            {writable && !(same && status === 'active') && <Button aria-label={`Choose ${plan.name}`} onClick={() => choose(plan, false)}>Choose</Button>}
          </PlanRow>
        })}</ul>
      </section>
      <section>
        <h2 className="font-semibold">Invoices</h2>
        {!account.invoices.length && <p>No invoices yet.</p>}
        <ul>{account.invoices.map(invoice => <li key={invoice.id} className="flex flex-wrap justify-between gap-2 border-b border-line py-2">
          <span>{invoice.number} · {invoice.issued_on}</span>
          <span>{money(invoice.total_minor, invoice.currency)} · {invoice.status}</span>
        </li>)}</ul>
      </section>
    </div>
    {dialog}
  </CollectionPage>
}

export function SystemPlans({ session }: { session: Session }) {
  const { query, setAction, dialog, error, reload } = useBilling(session, 'billing-plans', () =>
    Promise.all([request<BillingPlanList>('/api/billing/plans'), request<InvoiceSettingsReply>('/api/billing/settings')]))
  if (!query.data || error) return <LoadState error={error} reload={reload} />
  const [{ plans }, { settings }] = query.data
  return <CollectionPage title={FALLBACK_DESCRIPTORS.billing_plans.label} actions={!session.supportMode && !query.isFetching &&
    <Button onClick={() => setAction({ kind: 'billing.settings.save', title: 'Invoice settings', confirm: 'Save settings', target: settings })}>Invoice settings</Button>}>
    {!plans.length && <p>No plans available.</p>}
    <ul className="max-w-4xl wrap-anywhere">{plans.map(plan => <PlanRow key={plan.id} plan={plan}>
      <StatusBadge status={plan.available ? 'ok' : 'neutral'}>{plan.available ? 'Available' : 'Unavailable'}</StatusBadge>
    </PlanRow>)}</ul>
    {dialog}
  </CollectionPage>
}
