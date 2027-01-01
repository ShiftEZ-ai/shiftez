import { useEffect, useState } from 'react'
import type { LivePulse } from '../../contracts/types'
import { queryClient } from '../query/client'
import { getSessionSignal, request } from '../api/client'
export type LiveScope={orgId:string;deptId?:string}
let source:EventSource|undefined
export function startLive(scope:LiveScope){ stopLive(); source=new EventSource('/api/events?notice_kinds=duty_reminder'); source.onmessage=event=>{try{const data=JSON.parse(event.data) as {scope?:LiveScope;queryKeys?:unknown[][]}; if(data.scope?.orgId!==scope.orgId)return; data.queryKeys?.forEach(key=>void queryClient.invalidateQueries({queryKey:key}))}catch{ /* malformed events are ignored safely */ }}; source.onerror=()=>{void request<{queryKeys?:unknown[][]}>('/api/pulse').then((data:{queryKeys?:unknown[][]}|undefined)=>data?.queryKeys?.forEach(key=>void queryClient.invalidateQueries({queryKey:key}))).catch(()=>undefined)} }
export function stopLive(){source?.close(); source=undefined}

/** The server sends named pulse events. A lost stream cannot vouch for an open review. */
export function listenForChanges(onChange: (changes: LivePulse['changes']) => void, onExpired: () => void) {
  const stream = source
  const pulse = (event: MessageEvent<string>) => {
    let data: LivePulse
    try { data = JSON.parse(event.data) } catch { onChange(null); return }
    onChange(Array.isArray(data?.changes) ? data.changes : null)
  }
  const lost = () => onChange(null)
  stream?.addEventListener('pulse', pulse)
  stream?.addEventListener('error', lost)
  stream?.addEventListener('expired', onExpired)
  return () => {
    stream?.removeEventListener('pulse', pulse)
    stream?.removeEventListener('error', lost)
    stream?.removeEventListener('expired', onExpired)
  }
}

/** Close account-bound tools on a session reset or an access change. */
export function useAccessExpired() {
  const [expired, setExpired] = useState(false)
  useEffect(() => {
    const expire = () => setExpired(true)
    const signal = getSessionSignal()
    signal.addEventListener('abort', expire)
    const stop = listenForChanges(changes => {
      if (changes?.some(change => change.scope === 'access')) expire()
    }, expire)
    return () => {
      signal.removeEventListener('abort', expire)
      stop()
    }
  }, [])
  return expired
}
