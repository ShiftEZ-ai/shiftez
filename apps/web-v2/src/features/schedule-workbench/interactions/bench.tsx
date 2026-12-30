import { Bdi } from '../../../ui/primitives'
import { request } from '../../../core/api/client'
import type { SchedulePerson } from '../model'
export interface BenchOption { person: SchedulePerson; available: boolean; reason?: string }
export interface FillOptionsResponse { options: BenchOption[]; revision?: number }
export async function loadFillOptions(sessionId: string, signal?: AbortSignal): Promise<FillOptionsResponse> {
  return request<FillOptionsResponse>(`/api/schedule/sessions/${encodeURIComponent(sessionId)}/fill-options`, { signal })
}
export function PeopleBench({ options, onAssign }: { options: BenchOption[]; onAssign?: (person: SchedulePerson) => void }) { return <aside aria-label="People bench" className="rounded-panel border border-line bg-surface p-3"><div className="flex items-center justify-between"><h2 className="font-semibold">People bench</h2><span className="text-xs text-muted">{options.filter(option => option.available).length} available</span></div><ul className="mt-2 space-y-1">{options.map(option => <li key={option.person.id} className="flex items-center justify-between gap-2 rounded-control border border-line px-2 py-1"><span><Bdi>{option.person.displayName}</Bdi>{!option.available && option.reason ? <span className="ml-2 text-xs text-muted">{option.reason}</span> : null}</span><button type="button" className="v2-button" disabled={!option.available} onClick={() => onAssign?.(option.person)}>Assign</button></li>)}</ul><button type="button" className="v2-button mt-2" onClick={() => options.filter(option => option.available).forEach(option => onAssign?.(option.person))}>Cover all</button></aside> }
