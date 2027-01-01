import { QueryClient } from '@tanstack/react-query'
export const queryClient = new QueryClient({defaultOptions:{queries:{staleTime:30_000, retry:1}}})
export type Scope = string | number | null | undefined
export function scopedKey(orgId: Scope, deptId: Scope, scope: string, ...parts: Scope[]) { return ['org', orgId ?? 'none', 'dept', deptId ?? 'none', scope, ...parts] as const }
