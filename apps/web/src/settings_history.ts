/** The one history of the settings: every settings page opens it at its own changes, and it shows all of them in one
 *  step. One row per save, newest first, under its day: what changed, from → to, why, who and when; the whole list and
 *  the reason in full when opened. The server answers only what this person may change (services/settings_history.py).
 *  Where a value was not kept the row says "changed"; it never guesses. Undo and Restore are the ones each setting
 *  already has. */
import {alive,announce,avatar,button,confirmAction,departmentTimeZone,departmentToday,duration,el,emptyLine,formatDay,formatTime,formButton,iconButton,moreWords,notify,plural,readFailed,segmented,toLocal,weekdayNames,withIcon} from './dom.js';
import {replacementWords} from './replacement_words.js';
import {skeleton} from './loading.js';
import {addDays} from './planner_logic.js';
import {command,get,onSessionReset,request,sessionChanged} from './api.js';
import {dockPanel} from './side_panel.js';
import {GENERATION_TIME_FIELDS,PWA_NOTIFICATION_EVENTS,SCORE_WEIGHT_LABELS,STRENGTH_LABELS,type SettingChange,type SettingsHistory,type SettingsHistoryEntry,type SettingsUndo} from './generated.js';
import {kindLabel} from './config_kinds.js';
import {LEAVE_DISPLAY_CHOICES} from './findings.js';
import {GENERATION_CHOICES} from './generation_options.js';
import {LOCK_SCREEN_CHOICES,NAME_MODES,SETTINGS,SWAP_KIND_WORDS,WISH_KIND_WORDS,type SettingDef} from './settings_defs.js';
import {hoursShort} from './settings_visuals.js';
import type {Row} from './types.js';

/** One change in words: the setting, which part of it (a weight, an alert), and its values; `said` where none were kept. */
export interface Said{setting:string;part?:string;was?:string;now?:string;said?:string}
type Words=Record<string,string>;
const words=(list:readonly {value:string;label:string}[]):Words=>Object.fromEntries(list.map(c=>[c.value,c.label]));
/** A choice's name, by the field that stores it. */
const CHOICES:Record<string,Words>={leave_reason_display:words(LEAVE_DISPLAY_CHOICES),names_default:NAME_MODES,lock_screen_detail:words(LOCK_SCREEN_CHOICES),swap_kinds_allowed:SWAP_KIND_WORDS,
  group_lookahead:{coupled:'Together',none:'Separately'},...Object.fromEntries(Object.entries(GENERATION_CHOICES).map(([k,list])=>[k,words(list)]))};
/** What an empty value means, where it means something. */
const EMPTY:Words={announcement_auto_reminder_days:'No reminders',operating_calendar_id:'Department weekend days',swap_review_route_id:'The rota review route',active_private_drafts_per_owner:'No limit',
  archive_after_days:'Never',swap_kinds_allowed:'No new swaps',invitation_email_domains:'Any domain',weekend_days:'No weekend',target_gap_percent:'Off',target_score:'Off',
  ...Object.fromEntries(['idle_minutes','max_hours','agent_idle_days','agent_max_days'].map(k=>[k,'Server default']))};
/** Names for what the settings pages do not list as a setting of their own. */
const NAMES:Record<string,Record<string,Partial<SettingDef>&{label:string}>>={
  auto_schedule:{weight_preset:{label:'Priority mix'},supervision_spread_tiebreak:{label:'Spread trainees evenly on ties'},generation_stop_grace_seconds:{label:'Time to finish after Stop',unit:'seconds'}},
  scheduling_groups:{scheduling_groups:{label:'Scheduling settings'},coordinator_identity_ids:{label:'Rota Coordinators'},active_private_drafts_per_owner:{label:'Private drafts per person'},archive_after_days:{label:'Archive private drafts after',unit:'days'},group_lookahead:{label:'Groups are planned'}},
  names:{person_label:{label:'Person label'},properties:{label:'Details beside names'},tags:{label:'Tags'}},
  organisation:{organisation:{label:'Organisation settings'}},
  notifications:{notifications:{label:'Notification settings'},'duty_reminder_range.minimum':SETTINGS.notifications.reminder_minimum,'duty_reminder_range.maximum':SETTINGS.notifications.reminder_maximum},
};
/** A change whose values are never kept, said by what happened. */
const EVENTS:Record<string,[string,string]>={provider:['AI provider','saved'],api_key:['API key','changed'],provider_deleted:['AI provider','deleted'],provider_restored:['AI provider','restored'],
  github_connected:['GitHub issues','connected'],github_disconnected:['GitHub issues','disconnected']};
const CHANNELS:Words={push:'alert',email:'email',urgency:'urgency'},STATES:Words={on:'On',off:'Off',inherit:'Default',normal:'Normal',high:'Urgent',low:'Low','very-low':'Very low'};
const WISH_PARTS:Words={allowed:'staff may ask',default_points:'default points',may_repeat:'weekly repeat'};
const plain=(key:string)=>key.split('.').at(-1)!.replaceAll('_',' ').replace(/^./,c=>c.toUpperCase());

/** The setting a stored field belongs to, and which part of it. */
function named(section:string,field:string):{def:Partial<SettingDef>&{label:string};part?:string}{
  const own=(SETTINGS as Record<string,Record<string,SettingDef>>)[section]?.[field]||NAMES[section]?.[field];if(own)return {def:own};
  const [head,...rest]=field.split('.'),tail=rest.at(-1)||'';
  if(section==='auto_schedule'){const s=SETTINGS.auto_schedule;
    if(field.startsWith('scoring.weights.'))return {def:s['scoring.weights'],part:(SCORE_WEIGHT_LABELS as Words)[tail]||plain(tail)};
    if(field.startsWith('scoring.strengths.'))return {def:s['scoring.strengths'],part:(STRENGTH_LABELS as Words)[tail]||plain(tail)};
    if(field==='scoring.preferences_mean_weight'||field==='scoring.preferences_worst_weight')return {def:s['scoring.preferences_blend'],part:field.includes('mean')?'Average':'Least satisfied'};
    if(head==='wishes')return {def:{label:'Kinds of wish'},part:`${(WISH_KIND_WORDS as Record<string,readonly string[]>)[rest[0]]?.[0]||plain(rest[0])}, ${WISH_PARTS[tail]||plain(tail).toLowerCase()}`};
    if(head==='animation')return {def:{label:'Run animation'},part:plain(tail)};
  }
  if(section==='notifications'&&head==='event_defaults')return {def:{label:PWA_NOTIFICATION_EVENTS.find(e=>e.id===rest[0])?.label||plain(rest[0])},part:CHANNELS[tail]||tail};
  return {def:{label:plain(field)}};
}
/** A stored value as its page says it. */
function valueWords(field:string,def:Partial<SettingDef>,v:unknown):string{
  if(v===undefined)return 'Default';
  if(v===null||v===''||Array.isArray(v)&&!v.length)return EMPTY[field]||'None';
  if(typeof v==='boolean')return v?'On':'Off';
  if(field==='week_start')return weekdayNames([Number(v)]);
  if(field==='weekend_days')return weekdayNames((v as number[]).map(Number),true);
  if(field==='cover_alert_lead_hours')return (v as number[]).map(hoursShort).join(', ');
  if(field==='print_min_scale')return `${Math.round(Number(v)*100)}%`;
  if(field.startsWith('event_defaults.'))return STATES[String(v)]||String(v);
  const time=field==='extension_minutes'?{unit:'minutes'}:(GENERATION_TIME_FIELDS as Record<string,{unit:string}>)[field];
  if(time&&typeof v==='number')return duration(v*(time.unit==='minutes'?60:1));
  const names=CHOICES[field];
  if(Array.isArray(v))return v.every(x=>typeof x!=='object')?v.map(x=>names?.[String(x)]||String(x)).join(', '):plural(v.length,'item');
  if(typeof v==='object')return 'Changed';
  if(names)return names[String(v)]||String(v);
  return `${v}${typeof v!=='number'||!def.unit||/^\d/.test(def.unit)?'':def.unit==='%'?'%':' '+def.unit}`;
}
type Named={name:string;code?:string;start?:string;colour?:string};
/** Named rows (times of day, tags) one by one, so an edited start is not "4 items → 4 items". */
function rowChanges(setting:string,was:unknown,now:unknown):Said[]|null{
  const rows=(v:unknown)=>Array.isArray(v)&&v.every(r=>r&&typeof r==='object'&&(r as Named).name)?v as Named[]:v===undefined?[]:null,a=rows(was),b=rows(now);if(!a||!b||was===undefined)return null;
  const parts=['code','start','colour'] as const,names=[...new Set([...a,...b].map(r=>r.name))];
  return names.flatMap((name):Said[]=>{const x=a.find(r=>r.name===name),y=b.find(r=>r.name===name),moved=parts.filter(k=>!x||!y||x[k]!==y[k]),say=(r:Named)=>moved.map(k=>r[k]).filter(Boolean).join(' · ')||'Kept';
    return moved.length?[{setting,part:name,was:x?say(x):'None',now:y?say(y):'Removed'}]:[];});
}
/** What one save changed, in words, in the settings' own order. */
export function changesInWords(changes:readonly SettingChange[]):Said[]{
  return changes.flatMap((c):Said[]=>{
    const event=EVENTS[c.field];if(event)return [{setting:c.about?`${event[0]} ${c.about}`:event[0],said:event[1]}];
    const {def,part}=named(c.section,c.field),base={setting:def.label,...(part?{part}:{})};
    if(!c.known)return [{...base,said:'changed'}];
    const rows=['times_of_day','tags'].includes(c.field)?rowChanges(c.field==='tags'?def.label:kindLabel('times_of_day'),c.was,c.now):null;if(rows?.length)return rows;
    if([c.was,c.now].some(v=>v&&typeof v==='object'&&(!Array.isArray(v)||v.some(x=>x&&typeof x==='object'))))return [{...base,said:'changed'}];
    return [{...base,was:valueWords(c.field,def,c.was),now:valueWords(c.field,def,c.now)}];});
}
/** What goes back together: said where the restore is confirmed. */
const TOGETHER:Record<string,string>={
  'department.display.restore':'Names & codes, Times of day and Page display go back together.',
  'score.settings.rollback':'Priorities and rule strengths go back. Scores of existing rotas are recalculated.',
  'notification.policy.undo':'All notification settings go back together.',
  'planning.settings.rollback':'Rota Coordinators and private draft limits go back together.',
  'branding.undo':'Every department shows the name and logos from before this change.',
  'auth.config.undo':'The settings before it come back, with the client secret they had.',
  'ai_provider.restore':'The provider comes back turned off, with its key.',
};
/** Sign-in is saved outside the command bus, so its Undo is its own address. */
const goBack=(u:SettingsUndo,reason:string)=>u.kind==='auth.config.undo'
  ?request<Row>('/api/admin/auth-config/undo',{method:'POST',body:JSON.stringify({expected_revision:u.expected_revision,confirmed:true,reason})})
  :command<Row>(u.kind,{...u.payload,reason},u.target_id||undefined,u.expected_revision);
/** Pages whose settings every department shares: a save from another one names it. */
const SHARED=['organisation','branding','sign_in'];

export interface HistoryHost{/** After an undo: takes the reply and draws the page again. */done:(result:Row)=>unknown;
  /** The page holds edits an undo would lose. */dirty?:()=>boolean}
// The page as it is drawn now, and the history open beside it: a page drawn again (a save, an undo) reads it again.
const hosts=new Map<string,HistoryHost>();let beside:{kind:string;again:()=>void}|null=null;
onSessionReset(()=>{hosts.clear();beside=null;});
/** The History button of a settings page. */
export function historyButton(kind:string,host:HistoryHost){
  hosts.set(kind,host);if(beside?.kind===kind)beside.again();
  return withIcon(formButton('History',()=>settingsHistory(kind),'ghost small'),'history');
}

function dayWords(day:string):string{
  const today=departmentToday();
  return day===today?'Today':day===addDays(today,-1)?'Yesterday':formatDay(day,undefined,day.slice(0,4)!==today.slice(0,4));
}
/** From → to, as two values with an arrow; read aloud as "from … to …". */
const step=(c:Said)=>el('span',{class:'sh-step'},c.part?el('span',{class:'sh-part'},c.part+' '):null,
  c.said?el('span',{class:'sh-said'},c.said):[el('span',{class:'sr-only'},'from '),el('span',{class:'sh-was'},c.was),el('span',{class:'sh-arrow','aria-hidden':'true'},' → '),el('span',{class:'sr-only'},' to '),el('b',{class:'sh-now'},c.now)]);
/** Value chips a closed row shows. */
const CHIPS=2;

/** Where a save belongs: the department it was made in, when another one, and in the whole list its page. */
export const placeWords=(e:Pick<SettingsHistoryEntry,'changes'|'department'>,all:boolean)=>[e.department?`from ${e.department}`:'',
  ...(all?[...new Set(e.changes.map(c=>c.section))].map(kindLabel):[])].filter(Boolean).join(' · ');

/** One save: a line that opens into every change and the reason in full. */
export function saveRow(e:SettingsHistoryEntry,all:boolean,undo:Node|null):HTMLElement{
  const said=changesInWords(e.changes),zone=departmentTimeZone(),time=formatTime(e.at,zone),first=said[0]?.setting,shown=said.filter(c=>c.setting===first).slice(0,CHIPS),rest=said.length-shown.length;
  const place=placeWords(e,all);
  const more=el('div',{class:'sh-more',hidden:true},
    said.length?el('dl',{class:'sh-list'},...said.flatMap((c,i)=>[el('dt',{},c.setting===said[i-1]?.setting?'':c.setting),el('dd',{},step(c))])):null,
    el('p',{class:'sh-why'},e.reason),
    e.no_restore?el('p',{class:'hint'},'This save can’t be restored: its settings were not found.'):null);
  const head=el('button',{type:'button',class:'sh-row','aria-expanded':'false'},
    el('span',{class:'sh-what'},el('b',{class:'sh-name'},first||'Settings saved'),said.length?el('b',{class:'sh-count'},plural(said.length,'change')):null,' ',...(first?shown.flatMap(c=>[step(c),' ']):[el('span',{class:'sh-said'},'earlier values were not kept')]),
      rest>0?el('span',{class:'sh-rest'},`+${rest}`,el('span',{class:'sr-only'},' more')):null),
    el('span',{class:'sh-time'},time),el('span',{class:'sh-meta'},avatar(e.actor,'small'),el('span',{class:'sh-who'},e.actor),' ',el('span',{class:'sh-reason'},e.reason),place?el('span',{class:'sh-place'},' ',place):null));
  head.addEventListener('click',()=>{more.hidden=!more.hidden;head.setAttribute('aria-expanded',String(!more.hidden));});
  return el('li',{class:'sh-item'},head,el('span',{class:'sh-undo'},undo),more);
}

/** Opens the settings history beside its page, at that page's changes. */
export function settingsHistory(kind:string){
  let all=false,serial=0;
  dockPanel({key:'settings-history',title:'Settings history',width:460,onClose:()=>{beside=null;},build:({body})=>{
    const list=el('div',{class:'sh-days'}),box=el('div',{class:'set-history'}),status=el('p',{class:'sr-only',role:'status'}),top=el('div',{class:'sh-top',hidden:true});
    const more=button('Show more',()=>void page(false),'secondary small',{hidden:true});
    let next:string|null=null,day='',count=0,group:HTMLElement|null=null;
    const undoOf=(u:SettingsUndo|null|undefined)=>{if(!u)return null;const label=u.latest?'Undo':'Restore',title=u.latest?'Undo this change':'Restore to this save';
      return iconButton(title,'undo',()=>{
        // Asked at the press: the page beside this list can be edited while it is open.
        if(hosts.get(kind)?.dirty?.()){notify('Save or discard your changes first.','info');return;}
        confirmAction(title,TOGETHER[u.kind]||'',async reason=>{
          const result=await goBack(u,reason);
          notify(u.latest?'Change undone.':'Earlier settings restored.');await hosts.get(kind)?.done(result);if(alive(box))void page(true);},label,undefined,false,u.kind==='auth.config.undo');},{class:'bare'});};
    const add=(e:SettingsHistoryEntry)=>{const at=toLocal(e.at,departmentTimeZone()).slice(0,10);
      if(at!==day){day=at;group=el('ul',{class:'sh-group'});list.append(el('h3',{class:'sh-day'},dayWords(at)),group);}
      group!.append(saveRow(e,all,undoOf(e.undo)));count++;};
    const page=async(fresh:boolean)=>{
      const mine=fresh?++serial:serial,query=new URLSearchParams({...(all?{}:{section:kind}),...(fresh||!next?{}:{cursor:next})});more.hidden=true;
      if(fresh){next=null;day='';count=0;if(!list.childElementCount)list.replaceChildren(skeleton('lines','Loading history…'));}
      let r:SettingsHistory;
      try{r=await get<SettingsHistory>(`/api/settings/history?${query}`,{fresh:true});}
      catch(e){if(mine!==serial||sessionChanged(e))return;const failed=readFailed('settings history',e,()=>{failed.remove();void page(fresh);});if(fresh)list.replaceChildren(failed);else list.append(failed);return;}
      if(mine!==serial||!alive(box))return;
      if(fresh)list.replaceChildren();
      r.entries.forEach(add);next=r.next_cursor;more.hidden=!next;top.hidden=r.sections.length<2;
      // A page can hold nothing for this section while older saves still may.
      if(!r.entries.length&&next){await page(false);return;}
      if(!count)list.replaceChildren(emptyLine('No changes yet.'));
      announce(plural(count,'saved change'),true);};
    const which=segmented('Changes to show',[['one',kindLabel(kind)],['all','All settings']],'one',v=>{all=v==='all';list.replaceChildren();void page(true);});
    top.append(which);
    box.append(top,list,more,...(SHARED.includes(kind)?[el('p',{class:'sh-foot'},'Shared by every department.')]:[]),status);
    body.append(box);beside={kind,again:()=>{if(alive(box))void page(true);}};void page(true);}});
}

// The audit log words its values as this history does; kept here so no page loads one more file.
/** The values an event was stored with (audit_log.py change_list), worded as the settings history words them. */
export const auditValues=(e:Row):Said[]=>changesInWords(((e.detail?.changes||[]) as {field:string;before:unknown;after:unknown}[])
  .map(c=>({section:'',field:c.field,known:true,was:c.before,now:c.after})));

/** Values a row of the log shows; the panel shows them all. */
const SHOWN=2;
export function auditValueLines(e:Row):HTMLElement[]{
  const said=auditValues(e),rest=said.length-SHOWN;
  return [...said.slice(0,SHOWN).map(c=>el('span',{class:'audit-value'},`${c.setting} `,step(c))),
    ...(rest>0?[el('span',{class:'audit-value'},moreWords(rest))]:[])];
}

/** What support needs to find an entry. */
export const auditReference=(e:Row)=>`Account ${e.actor_id} · Reference ${e.correlation_id} · ${e.action}`;
export async function copyAuditReference(e:Row){
  const ref=auditReference(e);
  try{await navigator.clipboard.writeText(ref);notify('Reference copied.');}
  catch{notify('Copying is blocked here. The reference is '+ref,'info');}
}

let auditDetailRequest = 0;
/** One audit entry in full, beside the log. `events`: the entry, or every repeat the log folded into one row, newest first. */
export async function openAuditDetail(events:Row[],summary:string,group?:string){
  const request = ++auditDetailRequest;
  let e=events[0];
  if(e.detail?.input_changes_truncated===true){
    const query=group==='organisation'?'?group=organisation':'';
    try{e={...e,...await get<Row>(`/api/audit/${encodeURIComponent(String(e.id))}${query}`,{fresh:true})};}
    catch(error){
      if(request!==auditDetailRequest||sessionChanged(error))return;
      const zone=departmentTimeZone();
      const at=(x:Row)=>`${formatDay(toLocal(x.created_at,zone).slice(0,10),undefined,true)}, ${formatTime(x.created_at,zone)}`;
      const line=(label:string,...value:(Node|string)[])=>[el('dt',{},label),el('dd',{},...value)];
      dockPanel({key:'audit-entry:'+e.id,title:'Audit entry',width:460,build:({body})=>{
        body.append(el('p',{class:'audit-said'},summary),
          readFailed('the audit entry',error,()=>void openAuditDetail(events,summary,group)),
          el('dl',{class:'sh-list'},...line(events.length>1?`When (${events.length})`:'When',...events.map(x=>el('div',{},at(x)))),
            ...(e.department?line('Department',e.department):[]),...(e.reason?line('Reason',e.reason):[]),
            ...line('Reference',el('span',{class:'mono'},e.correlation_id))),
          button('Copy reference',()=>void copyAuditReference(e),'secondary small'));
      }});
      return;
    }
  }
  if(request!==auditDetailRequest)return;
  const zone=departmentTimeZone(),said=auditValues(e);
  const at=(x:Row)=>`${formatDay(toLocal(x.created_at,zone).slice(0,10),undefined,true)}, ${formatTime(x.created_at,zone)}`;
  const line=(label:string,...value:(Node|string)[])=>[el('dt',{},label),el('dd',{},...value)];
  dockPanel({key:'audit-entry:'+e.id,title:'Audit entry',width:460,build:({body})=>{
    body.append(el('p',{class:'audit-said'},summary),
      e.detail?.worked_duty_ids?.length?el('p',{},replacementWords().corrections(e.detail.worked_duty_ids.length)):'',
      said.length?el('dl',{class:'sh-list audit-changes','aria-label':'What changed'},...said.flatMap(c=>line(c.setting,step(c)))):'',
      el('dl',{class:'sh-list'},...line(events.length>1?`When (${events.length})`:'When',...events.map(x=>el('div',{},at(x)))),
        ...(e.department?line('Department',e.department):[]),...(e.reason?line('Reason',e.reason):[]),
        ...line('Reference',el('span',{class:'mono'},e.correlation_id))),
      button('Copy reference',()=>void copyAuditReference(e),'secondary small'));
  }});
}
