/** One audit entry in full, beside the log: who, when, what changed from → to, why, and the reference for support. */
import {button,departmentTimeZone,el,formatDay,formatTime,moreWords,notify,toLocal,type Child} from './dom.js';
import {dockPanel} from './side_panel.js';
import {changeStep,changesInWords,type Said} from './settings_history.js';
import type {Row} from './types.js';

/** The values an event was stored with (audit_log.py change_list), worded as the settings history words them. */
export const auditValues=(e:Row):Said[]=>changesInWords(((e.detail?.changes||[]) as {field:string;before:unknown;after:unknown}[])
  .map(c=>({section:'',field:c.field,known:true,was:c.before,now:c.after})));

/** Values a row of the log shows; the panel shows them all. */
const SHOWN=2;
export function auditValueLines(e:Row):HTMLElement[]{
  const said=auditValues(e),rest=said.length-SHOWN;
  return [...said.slice(0,SHOWN).map(c=>el('span',{class:'audit-value'},`${c.setting} `,changeStep(c))),
    ...(rest>0?[el('span',{class:'audit-value'},moreWords(rest))]:[])];
}

/** What support needs to find an entry. */
export const auditReference=(e:Row)=>`Account ${e.actor_id} · Reference ${e.correlation_id} · ${e.action}`;
export async function copyAuditReference(e:Row){
  const ref=auditReference(e);
  try{await navigator.clipboard.writeText(ref);notify('Reference copied.');}
  catch{notify('Copying is blocked here. The reference is '+ref,'info');}
}

/** `events`: the entry, or every repeat the log folded into one row, newest first. */
export function openAuditDetail(events:Row[],summary:string){
  const e=events[0],zone=departmentTimeZone(),said=auditValues(e);
  const at=(x:Row)=>`${formatDay(toLocal(x.created_at,zone).slice(0,10),undefined,true)}, ${formatTime(x.created_at,zone)}`;
  const line=(label:string,...value:Child[])=>[el('dt',{},label),el('dd',{},...value)];
  dockPanel({key:'audit-entry:'+e.id,title:'Audit entry',width:460,build:({body})=>{
    body.append(el('p',{class:'audit-said'},summary),
      said.length?el('dl',{class:'sh-list audit-changes','aria-label':'What changed'},...said.flatMap(c=>line(c.setting,changeStep(c)))):'',
      el('dl',{class:'sh-list'},...line(events.length>1?`When (${events.length})`:'When',...events.map(x=>el('div',{},at(x)))),
        ...(e.department?line('Department',e.department):[]),...(e.reason?line('Reason',e.reason):[]),
        ...line('Reference',el('span',{class:'mono'},e.correlation_id))),
      button('Copy reference',()=>void copyAuditReference(e),'secondary small'));
  }});
}
