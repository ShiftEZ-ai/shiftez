import { useEffect, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ApiError, request } from '../../core/api/client'
import { usePhoneViewport, type Session } from '../../core/auth/session'
import { ExcelImport } from '../../ui/shared/ExcelImport'
import { pushToast } from '../../core/ui/toast'
import { scopedKey } from '../../core/query/client'
import { navigate } from '../../routes/RouterProvider'
import {
  ArmedConfirm,
  Bdi,
  Button,
  Dialog,
  Input,
  Select,
  StatusBadge,
} from '../../ui/primitives'
import { DetailsPanel } from '../../ui/shared/RecordDetail'
import {
  readBalances,
  readRequestDetail,
  readRequests,
  readSwapOptions,
  requestsKey,
  statusLabel,
  statusTone,
  useRequestCommands,
  type CommandInput,
  type CommandResult,
} from './api'
import { RequestForm, type Submission } from './forms'
import {
  REQUEST_TABS,
  STATUS_FILTERS,
  type RequestKind,
  type RequestRecord,
  type SessionLike,
} from './types'

export type RequestsSwapsProps = {
  session?: Session & SessionLike
  initialItems?: RequestRecord[]
}

type SessionResponse = Record<string, unknown>

const capability = (session: SessionLike | undefined, name: string) =>
  !session?.capabilities || session.capabilities.includes(name)

const normalizeSession = (value: SessionResponse | undefined): SessionLike | undefined => {
  if (!value) return undefined
  const orgId = value.orgId ?? value.org_id
  const deptId = value.deptId ?? value.dept_id
  const personId = value.person_id ?? value.personId
  const permissions = value.permissions ?? value.capabilities
  return {
    orgId: typeof orgId === 'string' ? orgId : undefined,
    deptId: typeof deptId === 'string' ? deptId : undefined,
    personId: typeof personId === 'string' ? personId : undefined,
    capabilities: Array.isArray(permissions)
      ? permissions.filter((item): item is string => typeof item === 'string')
      : undefined,
    billingOnly: value.billingOnly === true || value.billing_only === true,
  }
}

const kindFor = (row: RequestRecord): RequestKind =>
  row.source === 'swap' || row.type === 'swap'
    ? 'swap'
    : row.source === 'wish' || row.type === 'wish'
      ? 'wish'
      : row.source === 'pattern' || row.type === 'weekly'
        ? 'availability'
        : row.source === 'scheduling_fact'
          ? 'fact'
          : row.kind === 'overtime_availability'
            ? 'overtime'
            : 'leave'

const requestTitle = (row: RequestRecord) =>
  String(row.detail ?? row.reason ?? row.leave_type_name ?? row.kind ?? row.type ?? 'Request')

const impactText = (row: RequestRecord) => {
  const impact = row.schedule_impact
  const count = impact?.count ?? row.impact_count ?? 0
  if (!impact && row.impact_count === undefined) {
    return 'Schedule impact will be checked before decision.'
  }
  return count
    ? `Affects ${count} ${count === 1 ? 'duty' : 'duties'}${
        impact?.draft_count ? ` · ${impact.draft_count} in draft rotas` : ''
      }`
    : 'No duty affected'
}

const actionable = (row: RequestRecord) =>
  row.stage === 'waiting' || ['offered', 'counteroffered'].includes(String(row.effective_status ?? ''))

const factFamily = (kind?: string) =>
  kind === 'workload' || kind === 'target'
    ? 'person.workload'
    : kind === 'overtime_offer'
      ? 'person.overtime'
      : kind === 'protected_time'
        ? 'calendar.protection'
        : null

const recordFrom = (result: CommandResult) =>
  (result.record ?? result.pattern ?? result.swap ?? result.fact) as
    | Record<string, unknown>
    | undefined

const inverseFor = (
  kind: string,
  result: CommandResult,
  targetId?: string,
  revision?: number,
): CommandInput | undefined => {
  if (result.undo) return result.undo
  const saved = recordFrom(result)
  const id = String(saved?.id ?? targetId ?? '')
  const nextRevision = Number(saved?.revision ?? revision ?? 0)
  if (!id) return undefined
  if (kind === 'request.create') {
    return {
      kind: 'request.decide',
      target_id: id,
      expected_revision: nextRevision,
      payload: { decision: 'withdraw', reason: 'Undo submission' },
    }
  }
  if (kind === 'wish.create') {
    return {
      kind: 'wish.withdraw',
      target_id: id,
      expected_revision: nextRevision,
      payload: { reason: 'Undo submission' },
    }
  }
  if (kind === 'availability_pattern.propose') {
    return {
      kind: 'availability_pattern.end',
      target_id: id,
      expected_revision: nextRevision,
      payload: { reason: 'Undo submission' },
    }
  }
  if (kind === 'swap.offer') {
    return {
      kind: 'swap.withdraw',
      target_id: id,
      expected_revision: nextRevision,
      payload: { reason: 'Undo submission' },
    }
  }
  if (kind === 'request.decide') {
    return {
      kind: 'request.undo',
      target_id: id,
      expected_revision: nextRevision,
      payload: { reason: 'Undo decision' },
    }
  }
  if (kind === 'availability_pattern.decide') {
    return {
      kind: 'availability_pattern.undo',
      target_id: id,
      expected_revision: nextRevision,
      payload: { reason: 'Undo decision' },
    }
  }
  if (kind.endsWith('.activate') || kind.endsWith('.decline')) {
    return {
      kind: `${kind.split('.').slice(0, 2).join('.')}.undo`,
      target_id: id,
      expected_revision: nextRevision,
      payload: {
        reason: 'Undo decision',
        fact_id: id,
        expected_revision: nextRevision,
      },
    }
  }
  if (kind.startsWith('swap.')) {
    return {
      kind: 'swap.undo',
      target_id: id,
      expected_revision: nextRevision,
      payload: { reason: 'Undo change' },
    }
  }
  return undefined
}

export default function RequestsSwaps({
  session,
  initialItems,
}: RequestsSwapsProps = {}) {
  const [tab, setTab] = useState<RequestKind>('leave')
  const [status, setStatus] = useState('')
  const [search, setSearch] = useState('')
  const [dialog, setDialog] = useState<RequestKind | null>(null)
  const [selected, setSelected] = useState<RequestRecord | null>(null)
  const [decisionImpact, setDecisionImpact] = useState<RequestRecord | null>(null)
  const [error, setError] = useState('')
  const liveSession = useQuery({
    queryKey: scopedKey('session', 'session', 'me'),
    queryFn: () => request<SessionResponse>('/api/me'),
    enabled: !session,
    staleTime: 60_000,
  })
  const sessionLike = useMemo(
    () => (session ? (session as SessionLike) : normalizeSession(liveSession.data)),
    [liveSession.data, session],
  )
  usePhoneViewport(sessionLike?.billingOnly)
  const key = requestsKey(sessionLike, tab, status, search)
  const query = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => readRequests(tab, status, search, signal),
    initialData: initialItems,
    enabled: !initialItems,
    staleTime: 15_000,
  })
  const balances =
    useQuery({
      queryKey: requestsKey(sessionLike, 'balances', '', ''),
      queryFn: ({ signal }) => readBalances(signal),
      enabled: dialog === 'leave',
    }).data ?? []
  const swapOptions =
    useQuery({
      queryKey: requestsKey(sessionLike, 'swap-options', '', ''),
      queryFn: ({ signal }) => readSwapOptions(signal),
      enabled: dialog === 'swap',
    }).data ?? {}
  const execute = useRequestCommands(sessionLike)
  const rows = useMemo(
    () => (query.data ?? []).filter(row => kindFor(row) === tab),
    [query.data, tab],
  )

  useEffect(() => {
    if (!selected) return
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setSelected(null)
    }
    document.addEventListener('keydown', closeOnEscape)
    return () => document.removeEventListener('keydown', closeOnEscape)
  }, [selected])

  const notifySaved = (
    label: string,
    commandKind: string,
    result: CommandResult,
    targetId?: string,
    revision?: number,
  ) => {
    const undo = inverseFor(commandKind, result, targetId, revision)
    pushToast(
      label,
      undo
        ? () => {
            void execute(
              undo.kind,
              undo.payload,
              undo.target_id ?? undefined,
              undo.expected_revision ?? undefined,
            )
              .then(() => {
                pushToast('Change undone.')
                void query.refetch()
              })
              .catch(() => pushToast('Undo could not be applied. Refresh and try again.'))
          }
        : undefined,
    )
  }

  const submit = async ({ kind, payload }: Submission) => {
    const result = await execute(kind, payload)
    setDialog(null)
    notifySaved('Request submitted.', kind, result)
    void query.refetch()
  }

  const prepareDecision = async (row: RequestRecord) => {
    setError('')
    setDecisionImpact(null)
    try {
      const fresh = await readRequestDetail(row.id)
      if (!fresh) {
        setError('The request could not be refreshed. No decision was made.')
        return
      }
      setDecisionImpact(fresh)
    } catch (cause) {
      setError(
        cause instanceof ApiError
          ? cause.refusal.message
          : 'The live schedule impact could not be checked. No decision was made.',
      )
    }
  }

  const decisionCommand = (
    row: RequestRecord,
    decision: 'approve' | 'reject',
  ) => {
    if (kindFor(row) === 'fact') {
      const family = factFamily(row.kind)
      return family
        ? {
            kind: `${family}.${decision === 'approve' ? 'activate' : 'decline'}`,
            payload: {
              fact_id: row.id,
              reason: decision === 'approve' ? 'Approved' : 'Declined',
            },
          }
        : null
    }
    if (kindFor(row) === 'availability') {
      return {
        kind: 'availability_pattern.decide',
        payload: {
          decision,
          reason: decision === 'approve' ? 'Approved' : 'Declined',
        },
      }
    }
    if (kindFor(row) === 'swap') {
      return {
        kind:
          decision === 'approve'
            ? row.effective_status === 'counteroffered'
              ? 'swap.confirm'
              : 'swap.accept'
            : 'swap.reject',
        payload: { reason: decision === 'approve' ? 'Accepted' : 'Declined' },
      }
    }
    return {
      kind: 'request.decide',
      payload: {
        decision,
        reason: decision === 'approve' ? 'Approved' : 'Declined',
      },
    }
  }

  const decide = async (row: RequestRecord, decision: 'approve' | 'reject') => {
    const command = decisionCommand(row, decision)
    if (!command) return
    try {
      const result = await execute(command.kind, command.payload, row.id, row.revision)
      setDecisionImpact(null)
      notifySaved(
        decision === 'approve' ? 'Request approved.' : 'Request declined.',
        command.kind,
        result,
        row.id,
        row.revision,
      )
      void query.refetch()
    } catch (cause) {
      setError(
        cause instanceof ApiError
          ? cause.refusal.message
          : 'Decision refused. The request was not changed.',
      )
    }
  }

  const withdraw = async (row: RequestRecord) => {
    const command =
      kindFor(row) === 'wish'
        ? 'wish.withdraw'
        : kindFor(row) === 'availability'
          ? 'availability_pattern.end'
          : kindFor(row) === 'swap'
            ? 'swap.withdraw'
            : 'request.decide'
    try {
      const result = await execute(
        command,
        command === 'request.decide'
          ? { decision: 'withdraw', reason: 'Withdrawn' }
          : { reason: 'Withdrawn' },
        row.id,
        row.revision,
      )
      notifySaved('Request withdrawn.', command, result, row.id, row.revision)
      void query.refetch()
    } catch (cause) {
      setError(cause instanceof ApiError ? cause.refusal.message : 'Withdrawal refused.')
    }
  }

  const createPermission =
    tab === 'wish'
      ? 'wish.create'
      : tab === 'availability'
        ? 'availability_pattern.propose'
        : undefined
  const canCreate =
    tab !== 'fact' &&
    (createPermission
      ? capability(sessionLike, createPermission)
      : Boolean(sessionLike?.personId))
  const newRequestDisabledWhy =
    tab === 'fact'
      ? 'Person-fact approvals are decided from existing records and cannot be created here.'
      : !canCreate
        ? 'An authenticated person link is required to submit this request.'
        : undefined

  return (
    <section aria-labelledby="v2-requests-title" className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 id="v2-requests-title" className="text-2xl font-semibold">
            Requests
          </h1>
          <p className="text-muted">
            Leave, wishes, overtime, availability, and swaps in one queue.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <ExcelImport area="requests" />
          <Button
            variant="primary"
            onClick={() => setDialog(tab)}
            disabled={!canCreate}
            disabledWhy={newRequestDisabledWhy}
          >
            New request
          </Button>
        </div>
      </div>
      <div className="flex flex-wrap gap-2" role="tablist" aria-label="Request type">
        {REQUEST_TABS.map(item => (
          <Button
            key={item.value}
            role="tab"
            aria-selected={tab === item.value}
            variant={tab === item.value ? 'primary' : 'secondary'}
            onClick={() => setTab(item.value)}
          >
            {item.label}
          </Button>
        ))}
      </div>
      <div className="flex flex-wrap gap-3">
        <label className="min-w-48 flex-1 text-sm">
          Search
          <Input
            className="mt-1"
            value={search}
            onChange={event => setSearch(event.target.value)}
            placeholder="Search requester, reason, or rota"
            aria-label="Search requests"
          />
        </label>
        <label className="text-sm">
          Status
          <Select
            ariaLabel="Filter by status"
            value={status}
            onValueChange={setStatus}
            options={STATUS_FILTERS.map(item => ({
              value: item.value,
              label: item.label,
            }))}
          />
        </label>
        <Button
          variant="secondary"
          className="self-end"
          onClick={() => navigate('/schedule')}
        >
          Open rota
        </Button>
      </div>
      {error ? (
        <p role="alert" className="rounded-control border border-err p-3 text-err">
          {error}
        </p>
      ) : null}
      {query.isLoading ? <p role="status">Loading requests…</p> : null}
      {query.isError ? (
        <p role="alert">Requests could not be loaded. Try again.</p>
      ) : null}
      {!query.isLoading && !rows.length ? (
        <div className="rounded-panel border border-dashed border-line p-8 text-center text-muted">
          No {REQUEST_TABS.find(item => item.value === tab)?.label.toLowerCase()} requests match these filters.
        </div>
      ) : (
        <div className="space-y-3">
          {rows.map(row => {
            const rowKind = kindFor(row)
            const decisionPermission =
              rowKind === 'availability'
                ? 'availability_pattern.decide'
                : rowKind === 'fact'
                  ? `${factFamily(row.kind) ?? ''}.activate`
                  : rowKind === 'swap'
                    ? undefined
                    : 'request.decide'
            const disabledWhy =
              row.can_decide === false ||
              (decisionPermission && !capability(sessionLike, decisionPermission))
                ? 'You do not have permission to decide this request.'
                : undefined
            return (
              <article
                key={row.id}
                className="rounded-panel border border-line bg-surface p-4"
              >
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0">
                    <h2 className="font-medium">
                      <Bdi>{requestTitle(row)}</Bdi>
                    </h2>
                    <p className="text-sm text-muted">
                      <Bdi>{row.requester_name ?? row.person_name ?? 'Requester'}</Bdi>
                      {row.starts_on || row.start
                        ? ` · ${row.starts_on ?? row.start}${
                            row.ends_on && row.ends_on !== row.starts_on
                              ? `–${row.ends_on}`
                              : ''
                          }`
                        : ''}
                    </p>
                  </div>
                  <StatusBadge status={statusTone(row.stage ?? row.effective_status)}>
                    {statusLabel(row.stage ?? row.effective_status)}
                  </StatusBadge>
                </div>
                <p className="mt-3 text-sm">{impactText(row)}</p>
                <div className="mt-3 flex flex-wrap gap-2">
                  <Button variant="secondary" onClick={() => setSelected(row)}>
                    Details
                  </Button>
                  {actionable(row) ? (
                    <>
                      <Button
                        variant="primary"
                        onClick={() => void prepareDecision(row)}
                        disabled={Boolean(disabledWhy)}
                        disabledWhy={disabledWhy}
                      >
                        {rowKind === 'swap' && row.effective_status === 'counteroffered'
                          ? 'Accept counteroffer'
                          : 'Approve'}
                      </Button>
                      <Button
                        variant="secondary"
                        onClick={() => void prepareDecision(row)}
                        disabled={Boolean(disabledWhy)}
                        disabledWhy={disabledWhy}
                      >
                        Decline
                      </Button>
                    </>
                  ) : null}
                  {row.can_withdraw ? (
                    <ArmedConfirm label="Withdraw" onConfirm={() => void withdraw(row)}>
                      Withdraw
                    </ArmedConfirm>
                  ) : null}
                </div>
              </article>
            )
          })}
        </div>
      )}
      <DetailsPanel
        open={Boolean(selected)}
        title="Request details"
        kind="request-details"
        onClose={() => setSelected(null)}
      >
        {selected ? (
          <>
            <p className="mt-4">
              <Bdi>{requestTitle(selected)}</Bdi>
            </p>
            <p className="mt-2 text-muted">{impactText(selected)}</p>
            {selected.schedule_impact?.duties?.length ? (
              <ul className="mt-3 list-disc pl-5 text-sm">
                {selected.schedule_impact.duties.map((duty, index) => (
                  <li key={duty.id ?? index}>
                    {[duty.day, duty.start && duty.end ? `${duty.start}–${duty.end}` : '', duty.type, duty.rota_name]
                      .filter(Boolean)
                      .join(' · ')}
                  </li>
                ))}
              </ul>
            ) : null}
          </>
        ) : null}
      </DetailsPanel>
      <Dialog
        open={Boolean(decisionImpact)}
        onOpenChange={open => {
          if (!open) setDecisionImpact(null)
        }}
        title="Live schedule impact"
      >
        {decisionImpact ? (
          <>
            <p className="mt-3">{impactText(decisionImpact)}</p>
            <p className="mt-2 text-sm text-muted">
              This preview was checked immediately before saving. Review it before deciding.
            </p>
            <div className="mt-4 flex justify-end gap-2">
              <Button variant="secondary" onClick={() => setDecisionImpact(null)}>
                Cancel
              </Button>
              <Button
                variant="primary"
                onClick={() => void decide(decisionImpact, 'approve')}
              >
                {kindFor(decisionImpact) === 'swap' &&
                decisionImpact.effective_status === 'counteroffered'
                  ? 'Accept counteroffer'
                  : 'Approve'}
              </Button>
              <ArmedConfirm
                label="Decline"
                onConfirm={() => void decide(decisionImpact, 'reject')}
              >
                Decline
              </ArmedConfirm>
            </div>
          </>
        ) : null}
      </Dialog>
      <Dialog
        open={Boolean(dialog)}
        onOpenChange={open => {
          if (!open) setDialog(null)
        }}
        title={dialog ? `New ${dialog} request` : undefined}
        className="max-h-screen w-full max-w-3xl overflow-auto"
      >
        {dialog ? (
          <RequestForm
            kind={dialog}
            balances={balances}
            swapOptions={swapOptions}
            session={sessionLike}
            onSubmit={submit}
            onCancel={() => setDialog(null)}
          />
        ) : null}
      </Dialog>
    </section>
  )
}

export { RequestForm } from './forms'
export * from './types'
