import { queryClient } from '../query/client'
export type Refusal = {code:string; message:string; fields?:Record<string,string>}
export class ApiError extends Error { constructor(public status:number, public refusal:Refusal, public response?:Response){super(refusal.message)} }
export type ApiClientOptions = { baseUrl?:string; sessionId?:string; onScopeReset?:()=>void }
let activeController = new AbortController()
let sessionGeneration = 0
let options:ApiClientOptions = {}
export function configureApi(next:ApiClientOptions) { options = {...options,...next} }
export function getSessionGeneration(){return sessionGeneration}
export function switchSession(sessionId:string, orgId?:string) { if(sessionId === options.sessionId && !orgId) return; options={...options,sessionId}; sessionGeneration++; activeController.abort(); activeController=new AbortController(); queryClient.clear(); try{sessionStorage.removeItem('shiftez:panel-stack')}catch{} options.onScopeReset?.() }
function csrf(){return document.cookie.match(/(?:^|; )(?:__Host-rota_csrf|rota_csrf)=([^;]+)/)?.[1] ?? ''}
function refusal(status:number, body:unknown):Refusal { const b=body as Record<string,unknown>|null; return {code:typeof b?.code==='string'?b.code:status===409?'STALE_REVISION':'HTTP_ERROR',message:typeof b?.message==='string'?b.message:'Request refused',fields:typeof b?.fields==='object'&&b.fields?b.fields as Record<string,string>:undefined} }
export async function request<T>(path:string, init:RequestInit={}) { const headers=new Headers(init.headers); headers.set('Accept','application/json'); headers.set('X-Rota-Client','web-v2'); if(options.sessionId) headers.set('X-Session-Id',options.sessionId); const token=csrf(); if(token) headers.set('X-CSRF-Token',token); const response=await fetch(`${options.baseUrl ?? ''}${path}`,{...init,headers,signal:init.signal ?? activeController.signal,credentials:'same-origin'}); const text=await response.text(); let body:unknown; try{body=text?JSON.parse(text):undefined}catch{body=text}; if(!response.ok) throw new ApiError(response.status,refusal(response.status,body),response); return body as T }
export function useCommand<TInput,TOutput>(path:string, invalidate:readonly unknown[][]=[]){ return async(input:TInput)=>{ const key=crypto.randomUUID(); const result=await request<TOutput>(path,{method:'POST',headers:{'Content-Type':'application/json','Idempotency-Key':key},body:JSON.stringify(input)}); invalidate.forEach(k=>void queryClient.invalidateQueries({queryKey:k})); return result } }
