/** System Owner Console. Reads are intentionally endpoint-shaped so the owner UI can move with the Goal 2 APIs. */
import {area,badge,el,field,formButton,formDialog,formatDate,formatTime,notify,sectionHead,select,table,unavailableNote,type Child} from './dom.js';
import {get,request,sessionChanged} from './api.js';
import {skeleton} from './loading.js';
import {dockPanel} from './side_panel.js';

type Hook={zone:string;query:URLSearchParams;navigate:(route:string)=>unknown;setQuery:(q:URLSearchParams)=>void};
type Health={observed_at:string;build?:{release?:string;commit?:string|null;image_digest?:string|null};worker_state?:{worker_liveness?:string;workers_running?:number;worker_last_seen_age_seconds?:number|null};organisations?:{id:string;timezone:string;department_count:number;active_jobs:number;failed_jobs_24h:number;outbox_due:number;outbox_failed:number}[];organisations_truncated?:boolean;job_states?:Record<string,number>;outbox_states?:Record<string,number>;incidents_24h?:{up:number;down:number}};
type Org={id:string;name?:string;timezone?:string;residency?:string;residency_tag?:string;tags?:string[];paused_at?:string|null};
type Usage={organisation_id:string;name?:string;period?:{starts_on:string;ends_on:string};metrics?:Record<string,{used:number;limit:number|null;unit?:string}>;entitlements?:Record<string,{value:number|null;source?:string}>;residency?:string;tags?:string[]};
type Grant={id:string;organisation_id?:string;department:string;requested_by:string;ticket:string;justification?:string;state:string;duration_minutes?:number;expires_at?:string|null;created_at:string};
type SupportContext={departments:{id:string;name:string}[];grants?:Grant[]};

const api=(path:string,body?:unknown)=>request<unknown>(path,{method:'POST',...(body===undefined?{}:{body:JSON.stringify(body)})});
const short=(id:string)=>id.length>12?id.slice(0,8)+'…':id;
const stamp=(value:string|undefined,zone:string)=>value?`${formatDate(value,zone)} ${formatTime(value,zone)}`:'—';
const panel=(...children:Child[])=>el('section',{class:'panel owner-panel'},...children);
const count=(value:unknown)=>typeof value==='number'?String(value):'—';

export async function ownerHealthPage(target:HTMLElement,o:Hook){
  target.append(skeleton('line','Loading deployment health…'));
  try{const d=await get<Health>('/api/console/overview');if(!target.isConnected)return;
    const w=d.worker_state||{},bad=(w.worker_liveness||'unknown')!=='running'||(d.incidents_24h?.down||0)>0;
    target.replaceChildren(el('div',{class:'ov-stats ops-stats'},
      el('div',{class:'ov-stat ops-tile '+(bad?'warn':'ok')},el('span',{class:'ov-stat-label'},'Service'),el('strong',{},bad?'Attention':'Operational'),el('small',{},`Release ${d.build?.release||'unreported'}`)),
      el('div',{class:'ov-stat ops-tile '+(bad?'warn':'ok')},el('span',{class:'ov-stat-label'},'Workers'),el('strong',{},w.worker_liveness==='running'?count(w.workers_running):'Not responding'),el('small',{},w.worker_last_seen_age_seconds==null?'No recent heartbeat':`Last seen ${count(w.worker_last_seen_age_seconds)} s ago`)),
      el('div',{class:'ov-stat ops-tile '+((d.incidents_24h?.down||0)?'err':'ok')},el('span',{class:'ov-stat-label'},'Monitor incidents'),el('strong',{},count(d.incidents_24h?.down||0)),el('small',{},`${count(d.incidents_24h?.up||0)} up in 24 h`)),
      el('div',{class:'ov-stat ops-tile ok'},el('span',{class:'ov-stat-label'},'Organisations'),el('strong',{},count(d.organisations?.length||0)+(d.organisations_truncated?' +':'')),el('small',{},'Identifiers only'))),
      panel(sectionHead('Cross-organisation health','Redacted operational metadata only'),d.organisations?.length?table(['Organisation','Departments','Active jobs','Failed · 24 h','Notifications due'],d.organisations.map(r=>[short(r.id),count(r.department_count),count(r.active_jobs),badge(count(r.failed_jobs_24h),r.failed_jobs_24h?'err':'ok'),badge(count(r.outbox_due),r.outbox_due?'warn':'ok')])):el('p',{class:'muted'},'No organisation health was reported.')),
      panel(sectionHead('Owner support',''),formButton('Open support intake',()=>supportIntake(), 'secondary'),el('span',{class:'muted'},'Attach technical context only. Rota content and personal details stay out unless added by the requester.')),
      el('footer',{class:'page-status'},`Observed ${stamp(d.observed_at,o.zone)}`));
  }catch(e){if(!sessionChanged(e)&&target.isConnected)target.replaceChildren(unavailableNote('deployment health',e,{what:'deployment health',retry:()=>void ownerHealthPage(target,o)}));}
}

function supportIntake(){
  formDialog('Contact support','Include a short description. Technical context is attached automatically without rota content or personal details.',form=>{
    const subject=field('Subject','text','',{required:true,maxLength:160}),message=area('What happened');message.input.required=true;message.input.minLength=10;message.input.maxLength=4000;form.append(subject.wrap,message.wrap);
    return async()=>{await api('/api/feedback',{kind:'question',message:`${subject.input.value.trim()}\n\n${message.input.value.trim()}`,route:'#console',page_title:'System Owner Console',viewport:{w:window.innerWidth,h:window.innerHeight}});notify('Support request sent.');};
  },'Send request');
}

async function ownerRows<T>(path:string,target:HTMLElement,draw:(rows:T[])=>HTMLElement){
  try{const data=await get<T[]|{rows?:T[];organisations?:T[];grants?:T[];usage?:T[]}>(path);if(!target.isConnected)return;
    const rows=Array.isArray(data)?data:(data.rows||data.organisations||data.grants||data.usage||[]) as T[];target.replaceChildren(draw(rows));
  }catch(e){if(!sessionChanged(e)&&target.isConnected)target.replaceChildren(unavailableNote('owner data',e,{what:'owner data',retry:()=>void ownerRows(path,target,draw)}));}
}

export async function ownerUsagePage(target:HTMLElement){
  target.append(skeleton('line','Loading usage and entitlements…'));
  await ownerRows<Usage>('/api/platform/organisations/usage',target,rows=>panel(sectionHead('Usage & entitlements','Values are deployment-owner controls and remain auditable'),rows.length?table(['Organisation','Period','Usage','Entitlement','Residency',''],rows.map(r=>{
    const metric=Object.entries(r.metrics||{})[0], entitlement=metric&&r.entitlements?.[metric[0]];
    return [r.name||short(r.organisation_id),r.period?`${r.period.starts_on} – ${r.period.ends_on}`:'Current',metric?`${metric[0]} · ${metric[1].used}`:'—',entitlement?`${metric[0]} · ${entitlement.value??'unlimited'}`:'—',r.residency||'Unreported',formButton('Override',()=>entitlementOverride(r,metric?.[0]||'usage'),'secondary small')];
  })):el('p',{class:'muted'},'No usage data is available.')));
}

function entitlementOverride(row:Usage, defaultResource:string){
  formDialog('Override an entitlement','This deployment-owner change is audited and requires a recent phishing-resistant MFA check.',form=>{
    const resource=field('Resource','text',defaultResource,{required:true,maxLength:80}),limit=field('Limit','number','',{required:true,min:0,max:100000000}),reason=area('Reason');
    reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
    form.append(resource.wrap,limit.wrap,reason.wrap);
    return async()=>stepUpOverride(row.organisation_id,async()=>{
      await api(`/api/platform/organisations/${encodeURIComponent(row.organisation_id)}/entitlements/override`,{
        resource:resource.input.value.trim(),limit:Number(limit.input.value),reason:reason.input.value.trim(),
      });
    });
  },'Continue to MFA');
}

export async function ownerResidencyPage(target:HTMLElement){
  target.append(skeleton('line','Loading residency tags…'));
  await ownerRows<Org>('/api/platform/organisations/residency',target,rows=>panel(sectionHead('Data residency','Tags describe placement. They never expose infrastructure addresses.'),rows.length?table(['Organisation','Residency tag','Region status','Updated'],rows.map(r=>[r.name||short(r.id),r.residency_tag||r.residency||'Unreported',r.tags?.join(', ')||'—','—'])):el('p',{class:'muted'},'No residency tags are available.')));
}

export async function ownerSupportPage(target:HTMLElement){
  target.append(skeleton('line','Loading support requests…'));
  await ownerRows<Grant>('/api/platform/organisations/support',target,rows=>panel(sectionHead('Ticket-bound support access','Every grant is time-limited and tied to a ticket.',formButton('Request access',chooseSupportOrganisation,'secondary')),rows.length?table(['Organisation','Department','Ticket','Requested by','Status','Expires',''],rows.map(r=>[short(r.organisation_id||''),r.department,r.ticket,r.requested_by,badge(r.state,r.state==='active'?'warn':r.state==='pending'?'neutral':'ok'),stamp(r.expires_at||undefined,'UTC'),r.organisation_id?formButton('Request access',()=>supportDrawer(r.organisation_id!), 'secondary small'):''])):el('p',{class:'muted'},'No support requests are open.')));
}

function chooseSupportOrganisation(){
  void get<Health>('/api/console/overview').then(data=>{
    const organisations=data.organisations||[];
    if(!organisations.length){notify('No organisations are available for support access.','info');return;}
    formDialog('Choose an organisation','The request will be bound to a ticket, one department, and a short expiry.',form=>{
      const organisation=select('Organisation',organisations.map(row=>({value:row.id,label:short(row.id)})));form.append(organisation.wrap);
      return async()=>supportDrawer(organisation.input.value);
    },'Open support drawer');
  }).catch(e=>{if(!sessionChanged(e))notify('Organisations could not be loaded.','error');});
}

function supportDrawer(organisationId:string){
  const path=`/api/platform/organisations/${encodeURIComponent(organisationId)}/support`;
  dockPanel({key:'owner-support-access',title:`Support access · ${short(organisationId)}`,build:d=>{
    const draw=(data:SupportContext)=>{
      const department=select('Department',data.departments.map(x=>({value:x.id,label:x.name}))),duration=select('Duration',[15,30].map(n=>({value:String(n),label:`${n} minutes`})),'30');
      const ticket=field('Ticket or case reference','text','',{required:true,minLength:3,maxLength:160}),justification=area('Justification');
      justification.input.required=true;justification.input.minLength=3;justification.input.maxLength=500;
      const send=formButton('Send request',async()=>{
        await api(path,{department_id:department.input.value,duration_minutes:Number(duration.input.value),ticket:ticket.input.value.trim(),justification:justification.input.value.trim()});
        d.body.replaceChildren(el('p',{class:'muted'},'Request sent. The organisation must approve it before access opens.'));
        notify('Ticket-bound support request sent.');
      },'primary');
      d.body.replaceChildren(el('p',{class:'muted'},'Read-only access is limited to the approved department and expires automatically.'),department.wrap,duration.wrap,ticket.wrap,justification.wrap,el('div',{class:'form-footer'},send));
    };
    d.body.replaceChildren(skeleton('line','Loading support access…'));
    void get<SupportContext>(path).then(draw).catch(e=>{if(!sessionChanged(e))d.body.replaceChildren(unavailableNote('support access',e,{what:'support access',retry:()=>supportDrawer(organisationId)}));});
  }});
}

/** Sensitive overrides always pass through a step-up prompt. The server remains the authority and may reject the action. */
export function stepUpOverride(organisationId:string,action:()=>Promise<unknown>){
  formDialog('Verify your identity','A step-up check is required before changing an entitlement. This check expires shortly.',form=>{
    const code=field('Verification code','text','',{required:true,minLength:6,maxLength:12,autocomplete:'one-time-code'});form.append(code.wrap);
    return async()=>{await api('/api/auth/step-up',{code:code.input.value.trim()});await action();notify(`Override saved for ${short(organisationId)}.`);};
  },'Verify and continue');
}

export function ownerConsolePage(target:HTMLElement,tab:string,o:Hook){
  if(tab==='usage')return ownerUsagePage(target);if(tab==='residency')return ownerResidencyPage(target);if(tab==='support')return ownerSupportPage(target);return ownerHealthPage(target,o);
}
