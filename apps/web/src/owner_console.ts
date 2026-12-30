/** System Owner Console. Reads are endpoint-shaped and fail closed when Goal 2 APIs are absent. */
import {area,badge,el,field,formButton,formDialog,formatDate,formatTime,notify,sectionHead,select,table,unavailableNote,type Child} from './dom.js';
import {ApiError,get,request,sessionChanged} from './api.js';
import {skeleton} from './loading.js';
import {dockPanel} from './side_panel.js';
import {SUPPORT_HOURS,type PlatformOrganisationList} from './generated.js';
import {OWNER_CONSOLE_ENDPOINTS,isMissingOwnerEndpoint,supportRequestBody} from './owner_console_contracts.js';

type Hook={zone:string;query:URLSearchParams;navigate:(route:string)=>unknown;setQuery:(q:URLSearchParams)=>void};
type Health={observed_at:string;build?:{release?:string;commit?:string|null;image_digest?:string|null};worker_state?:{worker_liveness?:string;workers_running?:number;worker_last_seen_age_seconds?:number|null};organisations?:{id:string;timezone:string;department_count:number;active_jobs:number;failed_jobs_24h:number;outbox_due:number;outbox_failed:number}[];organisations_truncated?:boolean;job_states?:Record<string,number>;outbox_states?:Record<string,number>;incidents_24h?:{up:number;down:number}};
type Org={id:string;name?:string;timezone?:string;residency?:string;residency_tag?:string;tags?:string[];paused_at?:string|null};
type Usage={organisation_id:string;name?:string;period?:{starts_on:string;ends_on:string};metrics?:Record<string,{used:number;limit:number|null;unit?:string}>;entitlements?:Record<string,{value:number|null;source?:string}>;residency?:string;tags?:string[]};
type SupportContext={departments:{id:string;name:string}[]};

const api=(path:string,body?:unknown)=>request<unknown>(path,{method:'POST',...(body===undefined?{}:{body:JSON.stringify(body)})});
const short=(id:string)=>id.length>12?id.slice(0,8)+'…':id;
const stamp=(value:string|undefined,zone:string)=>value?`${formatDate(value,zone)} ${formatTime(value,zone)}`:'—';
const panel=(...children:Child[])=>el('section',{class:'panel owner-panel'},...children);
const count=(value:unknown)=>typeof value==='number'?String(value):'—';
const endpointMissing=(error:unknown)=>error instanceof ApiError&&isMissingOwnerEndpoint(error);
const endpointGap=(label:string,path:string,retry?:()=>void,after?:string)=>panel(
  sectionHead(`${label} unavailable`,'The matching owner-console backend endpoint is not present.'),
  unavailableNote(label,new ApiError('OWNER_ENDPOINT_MISSING',`${path} is not available on this server.`,404),{
    sentence:`${label} is unavailable because ${path} is not available on this server. Deploy the matching Goal 2 API, then retry.`,
    retry,what:label,after,
  }),el('code',{class:'muted'},path));

export async function ownerHealthPage(target:HTMLElement,o:Hook){
  target.append(skeleton('line','Loading deployment health…'));
  try{const d=await get<Health>(OWNER_CONSOLE_ENDPOINTS.overview);if(!target.isConnected)return;
    const w=d.worker_state||{},bad=(w.worker_liveness||'unknown')!=='running'||(d.incidents_24h?.down||0)>0;
    target.replaceChildren(el('div',{class:'ov-stats ops-stats'},
      el('div',{class:'ov-stat ops-tile '+(bad?'warn':'ok')},el('span',{class:'ov-stat-label'},'Service'),el('strong',{},bad?'Attention':'Operational'),el('small',{},`Release ${d.build?.release||'unreported'}`)),
      el('div',{class:'ov-stat ops-tile '+(bad?'warn':'ok')},el('span',{class:'ov-stat-label'},'Workers'),el('strong',{},w.worker_liveness==='running'?count(w.workers_running):'Not responding'),el('small',{},w.worker_last_seen_age_seconds==null?'No recent heartbeat':`Last seen ${count(w.worker_last_seen_age_seconds)} s ago`)),
      el('div',{class:'ov-stat ops-tile '+((d.incidents_24h?.down||0)?'err':'ok')},el('span',{class:'ov-stat-label'},'Monitor incidents'),el('strong',{},count(d.incidents_24h?.down||0)),el('small',{},`${count(d.incidents_24h?.up||0)} up in 24 h`)),
      el('div',{class:'ov-stat ops-tile ok'},el('span',{class:'ov-stat-label'},'Organisations'),el('strong',{},count(d.organisations?.length||0)+(d.organisations_truncated?' +':'')),el('small',{},'Identifiers only'))),
      panel(sectionHead('Cross-organisation health','Redacted operational metadata only'),d.organisations?.length?table(['Organisation','Departments','Active jobs','Failed · 24 h','Notifications due'],d.organisations.map(r=>[short(r.id),count(r.department_count),count(r.active_jobs),badge(count(r.failed_jobs_24h),r.failed_jobs_24h?'err':'ok'),badge(count(r.outbox_due),r.outbox_due?'warn':'ok')])):el('p',{class:'muted'},'No organisation health was reported.')),
      panel(sectionHead('Owner support',''),formButton('Open support intake',()=>supportIntake(), 'secondary'),el('span',{class:'muted'},'Attach technical context only. Rota content and personal details stay out unless added by the requester.')),
      el('footer',{class:'page-status'},`Observed ${stamp(d.observed_at,o.zone)}`));
  }catch(e){if(!sessionChanged(e)&&target.isConnected)target.replaceChildren(endpointMissing(e)
    ?endpointGap('Deployment health',OWNER_CONSOLE_ENDPOINTS.overview,()=>void ownerHealthPage(target,o))
    :unavailableNote('deployment health',e,{what:'deployment health',retry:()=>void ownerHealthPage(target,o)}));}
}

function supportIntake(){
  formDialog('Contact support','Include a short description. Technical context is attached automatically without rota content or personal details.',form=>{
    const subject=field('Subject','text','',{required:true,maxLength:160}),message=area('What happened');message.input.required=true;message.input.minLength=10;message.input.maxLength=4000;form.append(subject.wrap,message.wrap);
    return async()=>{await api('/api/feedback',{kind:'question',message:`${subject.input.value.trim()}\n\n${message.input.value.trim()}`,route:'#console',page_title:'System Owner Console',viewport:{w:window.innerWidth,h:window.innerHeight}});notify('Support request sent.');};
  },'Send request');
}

async function ownerRows<T>(path:string,target:HTMLElement,draw:(rows:T[])=>HTMLElement,label:string,retry:()=>void,after?:string){
  try{const data=await get<T[]|{rows?:T[];organisations?:T[];grants?:T[];usage?:T[]}>(path);if(!target.isConnected)return;
    const rows=Array.isArray(data)?data:(data.rows||data.organisations||data.grants||data.usage||[]) as T[];target.replaceChildren(draw(rows));
  }catch(e){if(!sessionChanged(e)&&target.isConnected)target.replaceChildren(endpointMissing(e)
    ?endpointGap(label,path,retry,after)
    :unavailableNote(label,e,{what:label,retry,after}));}
}

export async function ownerUsagePage(target:HTMLElement){
  target.append(skeleton('line','Loading usage and entitlements…'));
  await ownerRows<Usage>(OWNER_CONSOLE_ENDPOINTS.usage,target,rows=>panel(sectionHead('Usage & entitlements','Values are deployment-owner controls and remain auditable'),rows.length?table(['Organisation','Period','Usage','Entitlement','Residency'],rows.map(r=>{
    const metric=Object.entries(r.metrics||{})[0], entitlement=metric&&r.entitlements?.[metric[0]];
    return [r.name||short(r.organisation_id),r.period?`${r.period.starts_on} – ${r.period.ends_on}`:'Current',metric?`${metric[0]} · ${metric[1].used}`:'—',entitlement?`${metric[0]} · ${entitlement.value??'unlimited'}`:'—',r.residency||'Unreported'];
  })):el('p',{class:'muted'},'No usage data is available.'),
    endpointGap('Entitlement overrides and step-up verification',`${OWNER_CONSOLE_ENDPOINTS.entitlementOverride} and ${OWNER_CONSOLE_ENDPOINTS.stepUp}`,undefined,'No destructive controls are enabled.')),
    'Usage and entitlements',()=>void ownerUsagePage(target),'Entitlement override controls stay disabled until their audited write endpoint and step-up route are deployed.');
}

export async function ownerResidencyPage(target:HTMLElement){
  target.append(skeleton('line','Loading residency tags…'));
  await ownerRows<Org>(OWNER_CONSOLE_ENDPOINTS.residency,target,rows=>panel(sectionHead('Data residency','Tags describe placement. They never expose infrastructure addresses.'),rows.length?table(['Organisation','Residency tag','Region status','Updated'],rows.map(r=>[r.name||short(r.id),r.residency_tag||r.residency||'Unreported',r.tags?.join(', ')||'—','—'])):el('p',{class:'muted'},'No residency tags are available.')),
    'Data residency',()=>void ownerResidencyPage(target));
}

export async function ownerSupportPage(target:HTMLElement,o:Hook){
  target.append(skeleton('line','Loading support requests…'));
  try{
    const data=await get<PlatformOrganisationList>('/api/platform/organisations');
    if(!target.isConnected)return;
    const organisations=data.organisations.filter(row=>!row.own);
    target.replaceChildren(panel(
      sectionHead('Ticket-bound support access','Requests use the existing per-organisation support API and expire on the server.'),
      formButton('Request access',chooseSupportOrganisation,'secondary'),
      organisations.length?table(['Organisation','Status',''],organisations.map(row=>[
        row.name,row.paused_at?'Paused':'Active',formButton('Request access',()=>supportDrawer(row.id),'secondary small'),
      ])):el('p',{class:'muted'},'No other organisations are available for support access.'),
      el('p',{class:'muted'},'Existing grants and approvals remain visible in each organisation’s support panel.')));
  }catch(e){if(!sessionChanged(e)&&target.isConnected)target.replaceChildren(unavailableNote('organisations for support access',e,{what:'organisations for support access',retry:()=>void ownerSupportPage(target,o)}));}
}

function chooseSupportOrganisation(){
  void get<PlatformOrganisationList>('/api/platform/organisations').then(data=>{
    const organisations=data.organisations.filter(row=>!row.own);
    if(!organisations.length){notify('No other organisations are available for support access.','info');return;}
    formDialog('Choose an organisation','The request will be bound to a ticket, one department, and a server-managed expiry.',form=>{
      const organisation=select('Organisation',organisations.map(row=>({value:row.id,label:row.name})));form.append(organisation.wrap);
      return async()=>supportDrawer(organisation.input.value);
    },'Open support drawer');
  }).catch(e=>{if(!sessionChanged(e))notify('Organisations could not be loaded.','error');});
}

function supportDrawer(organisationId:string){
  const path=`/api/platform/organisations/${encodeURIComponent(organisationId)}/support`;
  dockPanel({key:'owner-support-access',title:`Support access · ${short(organisationId)}`,build:d=>{
    const draw=(data:SupportContext)=>{
      const department=select('Department',data.departments.map(x=>({value:x.id,label:x.name}))),duration=select('Duration',SUPPORT_HOURS.map(n=>({value:String(n),label:`${n} ${n===1?'hour':'hours'}`})),'4');
      const ticket=field('Ticket or case reference','text','',{required:true,minLength:3,maxLength:160}),justification=area('Justification');
      justification.input.required=true;justification.input.minLength=3;justification.input.maxLength=500;
      const send=data.departments.length?formButton('Send request',async()=>{
        const hours=Number(duration.input.value);
        await api(path,supportRequestBody({departmentId:department.input.value,hours,ticket:ticket.input.value,justification:justification.input.value}));
        d.body.replaceChildren(el('p',{class:'muted'},`Request sent. The organisation must approve it before access opens. If approved, it expires after ${hours} ${hours===1?'hour':'hours'}.`));
        notify('Ticket-bound support request sent.');
      },'primary'):null;
      d.body.replaceChildren(el('p',{class:'muted'},'Read-only access is limited to the approved department and expires automatically.'),...(data.departments.length?[department.wrap,duration.wrap,ticket.wrap,justification.wrap,el('div',{class:'form-footer'},send!)]:[el('p',{class:'muted'},'No department is available for this organisation.')]))
    };
    d.body.replaceChildren(skeleton('line','Loading support access…'));
    void get<SupportContext>(path).then(draw).catch(e=>{if(!sessionChanged(e))d.body.replaceChildren(unavailableNote('support access',e,{what:'support access',retry:()=>supportDrawer(organisationId)}));});
  }});
}

/** Kept as a fail-closed compatibility guard for any caller of the previous override helper. */
export function stepUpOverride(_organisationId:string,_action:()=>Promise<unknown>){
  notify(`Entitlement overrides are unavailable until ${OWNER_CONSOLE_ENDPOINTS.stepUp} and the audited override endpoint are deployed.`,'warning');
}

export function ownerConsolePage(target:HTMLElement,tab:string,o:Hook){
  if(tab==='usage')return ownerUsagePage(target);if(tab==='residency')return ownerResidencyPage(target);if(tab==='support')return ownerSupportPage(target,o);return ownerHealthPage(target,o);
}
