import type { LivePulse } from '../../contracts/types'
import { queryClient } from '../query/client'
import { request } from '../api/client'
export type LiveScope={orgId:string;deptId?:string}
let source:EventSource|undefined
export function startLive(scope:LiveScope){ stopLive(); source=new EventSource('/api/events?notice_kinds=duty_reminder'); source.onmessage=event=>{try{const data=JSON.parse(event.data) as {scope?:LiveScope;queryKeys?:unknown[][]}; if(data.scope?.orgId!==scope.orgId)return; data.queryKeys?.forEach(key=>void queryClient.invalidateQueries({queryKey:key}))}catch{ /* malformed events are ignored safely */ }}; source.onerror=()=>{void request<{queryKeys?:unknown[][]}>('/api/pulse').then((data:{queryKeys?:unknown[][]}|undefined)=>data?.queryKeys?.forEach(key=>void queryClient.invalidateQueries({queryKey:key}))).catch(()=>undefined)} }
export function stopLive(){source?.close(); source=undefined}

/** The server sends named pulse events. A lost stream cannot vouch for an open review. */
export function listenForChanges(onChange: (changes: LivePulse['changes']) => void, onExpired: () => void,
  onLive?: (live: boolean) => void) {
  const stream = source
  const controller = new AbortController()
  const { signal } = controller
  const pulse = (event: MessageEvent<string>) => {
    let data: LivePulse
    try { data = JSON.parse(event.data) } catch { onChange(null); return }
    onChange(Array.isArray(data?.changes) ? data.changes : null)
  }
  let live = !!stream && stream.readyState === EventSource.OPEN
  onLive?.(live)
  // Invalidate on each edge of a gap, not on every failed reconnect.
  const connection = (connected: boolean) => {
    if (live === connected) return
    live = connected
    onLive?.(live)
    onChange(null)
  }
  stream?.addEventListener('open', () => connection(true), { signal })
  stream?.addEventListener('error', () => connection(false), { signal })
  stream?.addEventListener('pulse', pulse, { signal })
  stream?.addEventListener('expired', onExpired, { signal })
  return () => controller.abort()
}
