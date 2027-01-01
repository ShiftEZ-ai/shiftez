/** The public page has no app startup or session-aware request client. */
import type {PublicStatus,PublicStatusComponent,PublicStatusNotice,StatusIntakeCreate,StatusIntakeCreated} from './generated.js';
import {READ_TIMEOUT} from './loading.js';
import {validId} from './signin_recovery.js';

export const choices:{[K in keyof StatusIntakeCreate]:Record<StatusIntakeCreate[K],string>}={
  kind:{support:'Ask for help',incident:'Report an incident'},
  area:{sign_in:'Sign-in',schedule:'Schedule',requests:'Requests',notifications:'Notifications',calendar:'Calendar',other:'Other'},
  symptom:{unavailable:'Unavailable',slow:'Slow response',error:'Error message',missing_update:'Missing update',help:'I need help'},
};
const components:Record<PublicStatusComponent['name'],string>={api:'API',database:'Database',worker:'Background worker'};
const checks:Record<PublicStatus['status'],string>={operational:'Operational',outage:'Outage',unknown:'Unknown'};
const kinds:Record<PublicStatusNotice['kind'],string>={incident:'Incident',maintenance:'Maintenance'};
const states:Record<PublicStatusNotice['state'],string>={
  investigating:'Investigating',identified:'Identified',monitoring:'Monitoring',resolved:'Resolved',
  scheduled:'Scheduled',in_progress:'In progress',completed:'Completed',
};

export function isChoice<T extends string>(options:Record<T,string>,value:unknown):value is T{
  return typeof value==='string'&&Object.hasOwn(options,value);
}
function label<T extends string>(options:Record<T,string>,value:T){
  if(!isChoice(options,value))throw new Error('Unknown status value');
  return options[value];
}
const when=new Intl.DateTimeFormat(undefined,{dateStyle:'medium',timeStyle:'long'});
export function localTime(instant:string){
  if(typeof instant!=='string'||!/(Z|[+-]\d\d:\d\d)$/.test(instant))throw new Error('Missing timestamp');
  return when.format(new Date(instant));
}

export function statusView(data:PublicStatus){
  const observed=localTime(data.observed_at);
  const services=data.components.map(item=>({
    name:label(components,item.name),state:label(checks,item.status),tone:item.status,
  }));
  if(!services.length)throw new Error('Missing service checks');
  const updates=data.notices.map(item=>({
    name:label(kinds,item.kind)+' · '+label(components,item.component),state:label(states,item.state),
    window:localTime(item.starts_at)+(item.ends_at==null?'':' – '+localTime(item.ends_at)),
  }));
  // Liveness and notices are independent. A working heartbeat cannot resolve an incident.
  const headlines:string[]=[];
  label(checks,data.status);
  if(data.status==='outage'||services.some(item=>item.tone==='outage'))headlines.push('Service outage');
  if(data.status==='unknown'||services.some(item=>item.tone==='unknown'))headlines.push('Service status unknown');
  if(data.notices.some(n=>['investigating','identified','monitoring'].includes(n.state)))headlines.push('Active incident');
  if(data.notices.some(n=>n.state==='in_progress'))headlines.push('Maintenance in progress');
  return {observed,services,updates,summary:headlines.join(' · ')||'Service checks operational'};
}

// Suppress the referring URL while keeping the same-origin POST Origin check intact.
const anonymous=():RequestInit=>({
  credentials:'omit',cache:'no-store',mode:'same-origin',redirect:'error',referrer:'',referrerPolicy:'same-origin',
  signal:AbortSignal.timeout(READ_TIMEOUT),
});
export async function readStatus(){
  const response=await fetch('/api/status',anonymous());
  if(response.status!==200)throw new Error('Status unavailable');
  return statusView(await response.json());
}

export async function sendReport({kind,area,symptom}:StatusIntakeCreate){
  if(!isChoice(choices.kind,kind)||!isChoice(choices.area,area)||!isChoice(choices.symptom,symptom))
    throw new Error('Invalid report choice');
  // A lost reply may mean a saved report. Never replay or imply that it failed.
  const response=await fetch('/api/status/intake',{...anonymous(),method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify({kind,area,symptom})});
  if(response.status===429)return {limited:true} as const;
  if(response.status!==201)throw new Error('Report unconfirmed');
  const receipt:StatusIntakeCreated=await response.json();
  if(typeof receipt.id!=='string'||!validId(receipt.id))throw new Error('Invalid receipt');
  return {limited:false,id:receipt.id,received:localTime(receipt.received_at)} as const;
}
