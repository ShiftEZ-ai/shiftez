import { useQuery } from '@tanstack/react-query'
import { ApiError, command, request } from '../../core/api/client'
import { scopedKey } from '../../core/query/client'
import type { FeedbackList, FeatureRolloutList, HomeData, NotificationList, ReleaseList, Scope } from './types'

export const messageOf = (error: unknown) =>
  error instanceof ApiError && error.message
    ? error.message
    : 'Couldn’t complete that request. Try again.'

export const queryScope = (scope: Scope) => ({ orgId: scope.orgId ?? 'none', deptId: scope.deptId ?? 'none' })
export function useLaneQuery<T>(scope: Scope, name: string, path: string, enabled = true) {
  const ids = queryScope(scope)
  return useQuery({ queryKey: scopedKey(ids.orgId, ids.deptId, name), queryFn: () => request<T>(path), enabled })
}
export const useHome = (scope: Scope) => useLaneQuery<HomeData>(scope, 'home', '/api/home')
export const useNotifications = (scope: Scope, unread: boolean) => useLaneQuery<NotificationList>(scope, 'notifications', `/api/notifications${unread ? '?unread=true' : ''}`)
export const useFeedback = (scope: Scope) => useLaneQuery<FeedbackList>(scope, 'feedback', '/api/feedback?mine=true')
export const useReleases = (scope: Scope) => useLaneQuery<ReleaseList>(scope, 'releases', '/api/releases')
export const useRollouts = (scope: Scope, enabled: boolean) => useLaneQuery<FeatureRolloutList>(scope, 'feature-rollouts', '/api/feature-rollouts', enabled)
export const invalidateHome = (scope: Scope) => [scopedKey(scope.orgId, scope.deptId, 'home')] as unknown as unknown[][]
export const markNotificationRead = (id: string, revision: number | undefined, scope: Scope) => command('/api/commands', {
  kind: 'notification.ack', target_id: id, expected_revision: revision, payload: { reason: 'Read notification' },
}, [scopedKey(scope.orgId, scope.deptId, 'notifications'), ...invalidateHome(scope)] as unknown as unknown[][])
export const markAllNotificationsRead = (scope: Scope) => command('/api/commands', {
  kind: 'notification.ack_all', payload: { reason: 'Read all in Inbox' },
}, [scopedKey(scope.orgId, scope.deptId, 'notifications'), ...invalidateHome(scope)] as unknown as unknown[][])
