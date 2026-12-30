import { request } from '../../../core/api/client'
export type SolverStatus = 'OPTIMAL' | 'FEASIBLE' | 'INFEASIBLE' | 'UNKNOWN'
export interface SolverProgress { status?: SolverStatus; progress: number; message: string }
export function solverStatusLabel(status: SolverStatus): SolverStatus { return status }
export function isOptimal(status: SolverStatus | undefined): boolean { return status === 'OPTIMAL' }
export function parseSolverStatus(value: unknown): SolverStatus | undefined { return value === 'OPTIMAL' || value === 'FEASIBLE' || value === 'INFEASIBLE' || value === 'UNKNOWN' ? value : undefined }
export function parseSolverProgress(value: unknown): SolverProgress {
  const data = value && typeof value === 'object' ? value as Record<string, unknown> : {}
  return { status: parseSolverStatus(data.status), progress: typeof data.progress === 'number' ? Math.max(0, Math.min(1, data.progress)) : 0, message: typeof data.message === 'string' ? data.message : 'Solver progress updated' }
}
export function createAutoScheduleStream(path: string, onProgress: (progress: SolverProgress) => void, signal?: AbortSignal): EventSource | null {
  if (typeof EventSource === 'undefined') return null
  const source = new EventSource(path)
  source.addEventListener('progress', event => { try { onProgress(parseSolverProgress(JSON.parse((event as MessageEvent).data))) } catch { onProgress({ progress: 0, message: 'Could not read solver progress' }) } })
  source.addEventListener('complete', event => { try { onProgress(parseSolverProgress(JSON.parse((event as MessageEvent).data))) } catch {} source.close() })
  signal?.addEventListener('abort', () => source.close(), { once: true })
  return source
}
export interface AutoScheduleReceipt { runId: string; status: SolverStatus; revision: number; mandatoryRulesPreserved: boolean }
export async function startAutoSchedule(input: { rotaId: string; revision: number; scope?: string }): Promise<AutoScheduleReceipt> { return request<AutoScheduleReceipt>('/api/schedule/auto-schedule', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(input) }) }
