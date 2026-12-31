import { request, useCommand } from '../../core/api/client'
import { scopedKey } from '../../core/query/client'
import type {
  LeaveBalance,
  RequestDetail,
  RequestList,
  SessionLike,
  SwapOptions,
} from './types'

export const requestsKey = (
  session: SessionLike | undefined,
  kind: string,
  status: string,
  search: string,
) => scopedKey(session?.orgId, session?.deptId, 'requests', kind, status, search)

export async function readRequests(
  kind: string,
  status: string,
  search: string,
  signal?: AbortSignal,
) {
  const params = new URLSearchParams({ limit: '200', offset: '0' })
  if (kind && kind !== 'fact') {
    params.set(
      'type',
      kind === 'availability'
        ? 'weekly'
        : kind === 'overtime' || kind === 'fact'
          ? 'other'
          : kind,
    )
  }
  if (status) params.set('status', status)
  if (search.trim()) params.set('q', search.trim())
  const result = await request<RequestList>(
    `/api/requests/all?${params.toString()}`,
    { signal },
  )
  return result.items ?? []
}

export async function readRequestDetail(id: string, signal?: AbortSignal) {
  const result = await request<RequestDetail>(
    `/api/requests/all?id=${encodeURIComponent(id)}&limit=1`,
    { signal },
  )
  return result.item ?? result.items?.[0] ?? null
}

export const readBalances = (signal?: AbortSignal) =>
  request<LeaveBalance[]>('/api/my-leave-balances', { signal })

export const readLeaveTypes = (signal?: AbortSignal) =>
  request<Array<{ id: string; name: string }>>('/api/leave-types', { signal })

export const readSwapOptions = (signal?: AbortSignal) =>
  request<SwapOptions>('/api/swaps/options', { signal })

export const readSwapChoices = (
  assignmentId: string,
  signal?: AbortSignal,
) =>
  request<SwapOptions>(
    `/api/swaps/options?${new URLSearchParams({
      kind: 'exchange',
      assignment_id: assignmentId,
    })}`,
    { signal },
  )

export type CommandInput = {
  kind: string
  target_id: string | null
  expected_revision: number | null
  payload: Record<string, unknown>
}

export type CommandResult = {
  undo?: CommandInput
  record?: Record<string, unknown>
  pattern?: Record<string, unknown>
  swap?: Record<string, unknown>
  fact?: Record<string, unknown>
  [key: string]: unknown
}

export function useRequestCommands(session: SessionLike | undefined) {
  const invalidate = [Array.from(requestsKey(session, '', '', ''))]
  const execute = useCommand<CommandInput, CommandResult>('/api/commands', invalidate)
  return async (
    kind: string,
    payload: Record<string, unknown>,
    targetId?: string,
    revision?: number,
  ) =>
    execute({
      kind,
      target_id: targetId ?? null,
      expected_revision: revision ?? null,
      payload,
    })
}

export function statusTone(
  status?: string,
): 'ok' | 'warn' | 'err' | 'info' | 'neutral' {
  if (status === 'approved' || status === 'accepted') return 'ok'
  if (status === 'declined' || status === 'withdrawn' || status === 'expired') {
    return 'err'
  }
  if (status === 'waiting' || status === 'reply' || status === 'open') return 'warn'
  return 'neutral'
}

export function statusLabel(status?: string) {
  return (
    {
      waiting: 'Pending',
      approved: 'Approved',
      declined: 'Declined',
      withdrawn: 'Withdrawn',
      reply: 'Waiting for reply',
      accepted: 'Accepted',
      open: 'Open',
      expired: 'Expired',
    } as Record<string, string>
  )[status ?? ''] ?? 'Unknown'
}
