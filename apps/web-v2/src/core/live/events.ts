import { queryClient } from '../query/client'
import { request } from '../api/client'
export type LiveScope={orgId:string;deptId?:string}
let source:EventSource|undefined
export function startLive(scope:LiveScope){ stopLive(); source=new EventSource('/api/events?notice_kinds=duty_reminder'); source.onmessage=event=>{try{const data=JSON.parse(event.data) as {scope?:LiveScope;queryKeys?:unknown[][]}; if(data.scope?.orgId!==scope.orgId)return; data.queryKeys?.forEach(key=>void queryClient.invalidateQueries({queryKey:key}))}catch{ /* malformed events are ignored safely */ }}; source.onerror=()=>{void request<{queryKeys?:unknown[][]}>('/api/pulse').then((data:{queryKeys?:unknown[][]}|undefined)=>data?.queryKeys?.forEach(key=>void queryClient.invalidateQueries({queryKey:key}))).catch(()=>undefined)} }
export function stopLive(){source?.close(); source=undefined}
