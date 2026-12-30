import {useEffect,useState} from 'react'
import {request,switchSession} from '../api/client'
export type Capability=string
export type Session={id:string;orgId:string;deptId?:string;capabilities?:Capability[];billingOnly?:boolean;phone?:boolean}
export async function bootstrapSession(){const session=await request<Session>('/api/me'); switchSession(session.id,session.orgId); return session}
export function can(session:Session|undefined,cap:Capability){return !!session?.capabilities?.includes(cap)}
export function usePhoneViewport(billingOnly=false){const [phone,setPhone]=useState(()=>typeof matchMedia!=='undefined'&&matchMedia('(max-width: 720px)').matches); useEffect(()=>{const m=matchMedia('(max-width: 720px)'); const on=()=>setPhone(m.matches); m.addEventListener('change',on); return()=>m.removeEventListener('change',on)},[]); return phone && !billingOnly}
export async function switchUiPreference(preference:'v1'|'v2'|'auto'){return request('/api/ui-preference',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({preference})})}
