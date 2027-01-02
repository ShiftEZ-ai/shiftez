// The Schedule's views, ranges and periods and what a session in them allows: known to the address, Home and the forms
// without the views themselves (schedule.ts).
import {grants,el,note,badge,formatDate,formatDay,plural,statusLabel} from './dom.js';
import {keptAnswers,keptRead,pageReadSignal,request} from './api.js';
import {addDays} from './planner_logic.js';
import {AVAILABILITY_RANGE_MAX_DAYS} from './generated.js';
import {dateInput,dateValue,lastIncludedDate} from './date_picker.js';
import type {Capability,IconName} from './dom.js';
import type {AvailabilityList,ScheduleWindow} from './generated.js';
import type {Me,Row,DutyRevisions} from './types.js';
import type {OverlapValue,Overlaps,Period,SchedRange,PhoneScheduleScope,PhoneScheduleScopeInput,ScheduleLanding,ScheduleLandingInput,SchedView} from './schedule.js';

export const SCHED_VIEWS:{key:SchedView;label:string;glyph:IconName;letter:string}[]=[
  {key:'year',label:'Year',glyph:'calendar',letter:'Y'},{key:'month',label:'Month',glyph:'layers',letter:'M'},
  {key:'week',label:'Week',glyph:'calendar',letter:'W'},{key:'day',label:'Day',glyph:'clock',letter:'D'},{key:'timeline',label:'Timeline',glyph:'menu',letter:'T'},
  {key:'people',label:'People',glyph:'people',letter:'P'},{key:'coverage',label:'Coverage',glyph:'grid',letter:'C'},
  {key:'list',label:'List',glyph:'menu',letter:'L'}];
export const LIVE=['draft','submitted','approved'];
const ACTS_ON:Readonly<Record<string,readonly Capability[]>>={approved:['workspace.publish'],draft:['planning.draft']};
export const actsOn=(status:string,roles:readonly string[])=>(ACTS_ON[status]||[]).some(k=>grants(roles,k));
/** Open the next actionable rota, closest to publication first. Submitted rota IDs come from the server. */
export function defaultRota(rotas:readonly Row[],roles:readonly string[],reviews:ReadonlySet<string>){
  for(const status of ['approved','submitted','draft']){
    const rota=rotas.find(w=>w.status===status&&(status==='submitted'?reviews.has(w.id):actsOn(status,roles)));
    if(rota)return rota;
  }
}
/** Single source for Schedule's initial rota/published landing across desktop and phone.
 *  - Explicit draft/review links (`?edit=<id>`, `?approve=<id>`, `New rota`, `Open rota`) always target that rota.
 *  - Explicit published links (`?edit=none`, `?source=`, `?person=`) stay on the published schedule.
 *  - Bare `#schedule` always lands on the published department schedule at both desktop and phone widths for every role
 *    so width never silently diverges into an empty or overlapping draft at desktop while showing published at phone.
 *  - Explicit planning view/date links (`#planner` → `#schedule/week`, `#schedule/<view>/<day>`) pick the covering or
 *    next actionable draft when the screen allows automatic draft opening, else stay on the published schedule. */
export function scheduleDefaultLanding(input:ScheduleLandingInput):ScheduleLanding{
  if(input.explicitEdit&&input.explicitEdit!=='none')
    return {mode:'explicit-draft',workspaceId:input.explicitEdit,draftNone:false,jumpToDraft:!input.datedRoute,draftWhy:'',needsReviewCheck:false};
  if(input.explicitEdit==='none'||input.hasSource||input.hasPerson)
    return {mode:'published',workspaceId:'',draftNone:true,jumpToDraft:false,draftWhy:'',needsReviewCheck:false};
  if(input.bareSchedule)
    return {mode:'published',workspaceId:'',draftNone:input.plannerRole,jumpToDraft:false,draftWhy:'',needsReviewCheck:false};
  if(!input.plannerRole||!input.canAutoOpenDraft)
    return {mode:'published',workspaceId:'',draftNone:false,jumpToDraft:false,draftWhy:'',needsReviewCheck:false};
  const drafts=input.rotas.filter(w=>LIVE.includes(String(w.status))&&!w.archived_at);
  // The days of the default Week around the anchor, whatever view opens (S-30): an undated Year or Month link must not
  // pick a draft months away and jump there. A dated Year or Month link keeps the day it names (LIVE-43).
  const shown=input.datedRoute&&['year','month'].includes(input.view)?[input.planDay]:periodFor('week',input.planDay||input.today,input.weekStart).days;
  const covering=drafts.filter(w=>shown.some(d=>String(w.starts_on)<=d&&d<String(w.ends_on))&&
    // F-11/F19: an undated Schedule over a published week shows it as published; an amendment opens from its link or switcher.
    !(w.base_publication_id&&!input.datedRoute));
  const publishedToday=!input.datedRoute&&input.rotas.some(w=>w.status==='published'&&String(w.starts_on)<=input.today&&input.today<String(w.ends_on));
  const pool=input.datedRoute||publishedToday||covering.length?covering:drafts;
  const picked=defaultRota(pool,input.roles,input.reviewIds??new Set());
  const needsReviewCheck=!input.reviewIds&&picked?.status!=='approved'&&pool.some(w=>w.status==='submitted');
  if(!picked)
    return {mode:'published',workspaceId:'',draftNone:input.datedRoute||drafts.length>0,jumpToDraft:false,draftWhy:'',needsReviewCheck};
  const draftWhy=input.datedRoute?'covers the linked day':pool===covering?'covers today':`your newest ${picked.status==='draft'?'draft':'rota in review'}`;
  return {mode:'auto-draft',workspaceId:String(picked.id),draftNone:false,jumpToDraft:true,draftWhy,needsReviewCheck};
}
/** The footer's left side for the rota on screen: the published layer's own status (its health, who is now away) unless a
 *  rota in work is open. A published rota is never a draft to check: no check pill, no "Check again". */
export const footerIsPublished=(w?:{[key:string]:unknown}|null)=>!w||!LIVE.includes(String(w.status));
/** Format session unit totals concisely (2, 1.5, never 2.0). */
export function formatScheduleSessionUnits(value:number):string{
  const rounded=Math.round(value*10000)/10000;
  return String(Object.is(rounded,-0)?0:rounded);
}
/** The browser projection of the server's canonical participant session-unit rule. */
export function participantSessionUnits(shift:Row,p:Row):number{
  const def=(shift.type_snapshot?.definition||{}) as Row;
  const raw=def.session_units??shift.session_units;
  const base=typeof raw==='number'&&Number.isFinite(raw)?raw:1;
  if(def.session_unit_basis!=='proportional')return base;
  const shiftMs=Date.parse(String(shift.end))-Date.parse(String(shift.start));
  if(shiftMs<=0)return 0;
  const segs=Array.isArray(p.segments)&&p.segments.length?p.segments as {start:string;end:string}[]:[{start:String(p.start||shift.start),end:String(p.end||shift.end)}];
  const presentMs=segs.reduce((m,g)=>m+Math.max(0,Date.parse(g.end)-Date.parse(g.start)),0);
  return base*(presentMs/shiftMs);
}
/** Total session units across visible live sessions for a person (or across all visible sessions when personId is omitted),
 *  matching quotas.py / planner_totals.ts fixed and proportional calculations. */
export function visibleSessionUnits(shifts:readonly Row[],personId?:string|null):number{
  let total=0;
  for(const s of shifts){
    if(s.cancelled||s.closed||s.context)continue;
    if(personId){
      const p=((s.participants||[]) as Row[]).find(x=>String(x.person_id)===personId);
      if(!p)continue;
      total+=participantSessionUnits(s,p);
    }else{
      const def=(s.type_snapshot?.definition||{}) as Row;
      const raw=def.session_units??s.session_units;
      const base=typeof raw==='number'&&Number.isFinite(raw)?raw:1;
      total+=base;
    }
  }
  return Math.round(total*10000)/10000;
}
/** Concise footer span showing total session units for the visible schedule window without altering `.footer-total`. */
export function sessionUnitsBadge(shifts:readonly Row[],personId?:string|null):HTMLElement|''{
  if(!shifts.length)return '';
  const units=visibleSessionUnits(shifts,personId);
  if(units<=0)return '';
  return el('span',{class:'muted footer-units'},`${formatScheduleSessionUnits(units)} ${units===1?'session unit':'session units'}`);
}
/** Single source for phone Schedule own-duty defaults, published scope toggle, planning-badge hiding and footer unit.
 *  - On normal phone published Schedule (`phoneLite && !phoneDraftOpen`), every linked role defaults to own published
 *    duties (`ownOnly: true`) unless explicitly browsing Everyone (`?duties=all`) or opening a targeted session/colleague.
 *  - Unlinked non-staff accounts keep read-only published schedule visibility without desktop planning badges.
 *  - Explicit phone review links (`?approve=<id>`, `?rota=<id>`) keep full rota review and planning status intact. */
export function phoneScheduleScope(input:PhoneScheduleScopeInput):PhoneScheduleScope{
  const linked=!!input.personId;
  const phonePublished=input.phoneLite&&!input.phoneDraftOpen;
  const staffSelfBrowse=linked&&input.staff&&!input.team&&!input.hasSource;
  const phoneTeamBrowse=linked&&phonePublished&&input.team&&!input.hasSource;
  const canTogglePublishedScope=staffSelfBrowse||phoneTeamBrowse;
  const showingEveryone=canTogglePublishedScope&&(input.allDuties||(phoneTeamBrowse&&input.explicitTarget));
  const ownOnly=!linked?false
    :!input.team?!input.allDuties&&!input.hasSource
    :phonePublished?!input.allDuties&&!input.explicitTarget&&!input.hasSource
    :input.mineOnly;
  const hidePlanningBadges=phonePublished;
  const footerUnit:'duty'|'session'=ownOnly||!input.plannerRole?'duty':'session';
  return {phonePublished,ownOnly,canTogglePublishedScope,showingEveryone,hidePlanningBadges,footerUnit};
}
export const VIEW_RANGE:Record<SchedView,SchedRange>={year:'year',month:'month',week:'week',day:'day',timeline:'month',people:'2weeks',coverage:'week',list:'month'};
export const RANGE_NAMES:[SchedRange,string][]=[['day','Day'],['3days','3 days'],['week','Week'],['2weeks','2 weeks'],['month','Month'],['custom','Custom']];
export const UNIT:Record<SchedRange,string>={year:'year',month:'month','2weeks':'2 weeks',week:'week','3days':'3 days',day:'day',custom:'period'};
/** Days a range moves by (Year and Month move by the calendar). A custom range is `days` long. */
const STEP:Partial<Record<SchedRange,number>>={day:1,'3days':3,week:7,'2weeks':14};
// Year needs day totals and source fingerprints, never the individual absence warnings.
export const scheduleDaysPath=(first:string,end:string,view:'year'|'month'|'week')=>
  `/api/schedule/days?start=${first}&end=${end}`+(view==='year'?'&include_warnings=false':'');
/** The first day of the department's week holding `day` (organisation week_start: Monday 0 … Sunday 6). */
export const weekOf=(day:string,weekStart:number)=>{const js=(weekStart+1)%7,dow=new Date(day+'T12:00:00Z').getUTCDay();return addDays(day,-((dow-js+7)%7));};
/** Whether a ?shift= address that opens on its session's day says the session moved. A link to the session (Show on
 *  schedule, Home, a profile) names the day it was on (`namesDay`): any other day is a move. A session panel's own address
 *  names only the day in view, where the session was shown in that week: only another week is a move, never another day
 *  of the same week. */
export const linkMoved=(viewDay:string,sessionDay:string,weekStart:number,namesDay:boolean)=>
  !!viewDay&&viewDay!==sessionDay&&(namesDay||weekOf(viewDay,weekStart)!==weekOf(sessionDay,weekStart));
export const monthStart=(day:string,move=0)=>{const d=new Date(day.slice(0,7)+'-01T12:00:00Z');d.setUTCMonth(d.getUTCMonth()+move);return d.toISOString().slice(0,10);};
/** The days a range shows around its anchor day. There is no rota boundary: the timeline is continuous. Day and 3 days
 *  start on the anchor; weeks, 2 weeks and a custom range on the week's first day. */
export function periodFor(view:SchedRange,anchor:string,weekStart:number,days=7):Period{
  let first=weekOf(anchor,weekStart),length=view==='custom'?days:STEP[view]||7;
  if(view==='3days')first=anchor;
  if(view==='year'){first=anchor.slice(0,4)+'-01-01';length=Math.round((Date.parse(`${Number(anchor.slice(0,4))+1}-01-01`)-Date.parse(first))/864e5);}
  else if(view==='month'){first=monthStart(anchor);length=Math.round((Date.parse(monthStart(anchor,1))-Date.parse(first))/864e5);}
  else if(view==='day'){first=anchor;length=1;}
  return {page:0,has_previous:true,has_next:true,unit:UNIT[view],label:first,weekStart,days:Array.from({length},(_,i)=>addDays(first,i))};
}
/** The days of `days` inside `span` (first and last day, both included); null keeps them all. */
export const clipDays=(days:string[],span:readonly [string,string]|null)=>span?days.filter(d=>d>=span[0]&&d<=span[1]):days;
/** Pages per week or month: the first day of each week or month holding one of `days`, in order. */
export const chunkStarts=(days:string[],chunk:'week'|'month',weekStart:number)=>[...new Set(days.map(d=>chunk==='week'?weekOf(d,weekStart):d.slice(0,8)+'01'))];
/** [start, end) cut into pieces of at most `max` days, in order: one read of the published sessions each. */
export const sessionPieces=(start:string,end:string,max:number)=>{const out:[string,string][]=[];
  for(let a=start;a<end;a=addDays(a,max))out.push([a,[addDays(a,max),end].sort()[0]]);return out;};
/** Leave is no part of a draft: an edit of one never reads it again. Four, so that going back a week, or opening a day,
 *  finds what was read. */
const LEAVE_READS={cap:4,scopes:['availability','catalogue','access','settings'],pastDraftEdits:true} as const;
/** One shared leave read for the drawn days. Large export ranges use the same bounded pieces as session reads. Kept per
 *  reader and leave display setting: the server discloses a type as both allow (leave_disclosure.py), so an account
 *  whose setting changed reads again before any live change forgets the kept reply. */
export function scheduleLeave(me:Me,start:string,end:string,source:DutyRevisions){
  const reader=JSON.stringify([me.identity_id,me.person_id,me.department.id,me.roles,me.department.leave_reason_display,me.organisation.timezone,
    Math.max(me.organisation.input_revision,source.current_input_revision),
    Math.max(me.organisation.availability_revision,source.current_availability_revision)])+'|';
  // What was read under another setting or revision goes at once: it is never asked for again.
  const held=keptAnswers(LEAVE_READS);for(const k of [...held.keys()])if(!k.startsWith(reader))held.delete(k);
  return keptRead(`${reader}${start}|${end}`,()=>{
    const reads=sessionPieces(start,end,AVAILABILITY_RANGE_MAX_DAYS).map(([start,end])=>
      request<AvailabilityList>('/api/availability?'+new URLSearchParams({start,end}),{signal:pageReadSignal()}));
    return reads.length===1?reads[0]:Promise.all(reads).then(parts=>({
      availability:[...new Map(parts.flatMap(p=>p.availability.map(a=>[a.id,a] as const))).values()],
      availability_partial:parts.some(p=>p.availability_partial),
    }));
  },LEAVE_READS);
}
/** Windows read in pieces (sessionPieces) as one: a session across a cut, its checks and its sources kept once. The
 *  pieces' counts are left out: a session across a cut would count twice, and they feed the footer, not the drawing.
 *  Every other field of ScheduleWindow is carried: a field added to it later is added here too, or it is lost.
 *  Coverage and findings are the stored checks' rows of each session (schedule_view.py): a later piece adds rows only
 *  for sessions no earlier piece read, so a session across a cut keeps one piece's rows, and rows within one piece stay
 *  as read (two identical ones included). A source in several pieces keeps the absence warnings of all of them, once
 *  per duty (published_operational.py), counted again; its `as_of` and `fingerprint` are the last piece's (issue 2194). */
export function joinWindows(parts:ScheduleWindow[]):ScheduleWindow{
  const once=<T,>(rows:T[],key:(r:T)=>string)=>[...new Map(rows.map(r=>[key(r),r] as const)).values()],json=(r:unknown)=>JSON.stringify(r);
  const perSession=<T,>(pick:(p:ScheduleWindow)=>T[])=>{const earlier=new Set<string>(),key=(r:T)=>{const id=(r as {shift_id?:unknown}).shift_id;return id==null?'row:'+json(r):'session:'+String(id);};
    return parts.flatMap(p=>{const rows=pick(p).filter(r=>!earlier.has(key(r)));
      for(const s of p.shifts)earlier.add('session:'+String(s.id));for(const r of rows)earlier.add(key(r));return rows;});};
  const at=(t:string)=>Date.parse(t),grouped=<T,>(rows:T[],key:(r:T)=>string)=>{const m=new Map<string,T[]>();
    for(const r of rows){const k=key(r),g=m.get(k);if(g)g.push(r);else m.set(k,[r]);}return [...m.values()];};
  const sources=grouped(parts.flatMap(p=>p.sources),r=>String(r.id)).map(rows=>{
    const last=rows.at(-1)!,ops=rows.map(r=>r.operational).filter(Boolean);
    if(ops.length<2)return last;
    const warnings=grouped(ops.flatMap(o=>o.warnings),w=>w.key).map(same=>({...same[0],
      start:same.reduce((a,w)=>at(w.start)<at(a)?w.start:a,same[0].start),end:same.reduce((a,w)=>at(w.end)>at(a)?w.end:a,same[0].end)}));
    return {...last,operational:{...ops.at(-1)!,starts_on:ops.map(o=>o.starts_on).sort()[0],ends_on:ops.map(o=>o.ends_on).sort().at(-1)!,warnings,
      conflicting_assignments:warnings.length,affected_sessions:new Set(warnings.map(w=>w.shift_id)).size}};
  });
  return {starts_on:parts[0].starts_on,ends_on:parts.at(-1)!.ends_on,timezone:parts[0].timezone,
    current_input_revision:Math.max(...parts.map(p=>p.current_input_revision)),
    current_availability_revision:Math.max(...parts.map(p=>p.current_availability_revision)),
    sources,shifts:once(parts.flatMap(p=>p.shifts),r=>String(r.id)),
    coverage:perSession(p=>p.coverage),findings:perSession(p=>p.findings),events:once(parts.flatMap(p=>p.events),r=>r.id),
    people:Object.assign({},...parts.map(p=>p.people)),colleague_people:Object.assign({},...parts.map(p=>p.colleague_people)),locations:Object.assign({},...parts.map(p=>p.locations)),
    services:Object.assign({},...parts.map(p=>p.services)),date_set_markers:Object.assign({},...parts.map(p=>p.date_set_markers)),
    tight_turnaround_hours:parts.at(-1)!.tight_turnaround_hours};
}
/** The anchor one period earlier (-1) or later (+1). */
export function stepAnchor(view:SchedRange,anchor:string,dir:number,days=7){
  if(view==='year')return `${Number(anchor.slice(0,4))+dir}-${anchor.slice(5)}`.replace(/-02-29$/,'-02-28');
  if(view==='month')return monthStart(anchor,dir);
  return addDays(anchor,dir*(view==='custom'?days:STEP[view]||7));
}
export function periodLabel(view:SchedRange,p:Period){
  if(view==='year')return p.days[0].slice(0,4);
  const f=(d:string,o:Intl.DateTimeFormatOptions)=>new Intl.DateTimeFormat('en-GB',{...o,timeZone:'UTC'}).format(new Date(d+'T12:00:00Z'));
  if(view==='month')return f(p.days[0],{month:'long',year:'numeric'});
  if(view==='day')return formatDay(p.days[0],'UTC',true);
  return `${formatDay(p.days[0],'UTC')} – ${formatDay(p.days.at(-1)!,'UTC')}`;
}
/** The three ways to place a rota beside a published one, as a radio group. One component for New draft, the footer's
 *  overlap pill and Publish…. Unavailable options stay visible with the server's reason. `keep` (an earlier group's
 *  kept()): the choice already made, kept when the group is drawn again for new dates (if it is still available), with
 *  the takeover date the person chose while the same published rota still allows it. */
export function overlapChoice(o:Overlaps,zone:string,onChange:()=>void,legendText='How should the draft fit?',keep:OverlapValue|null=null){
  const fmt=(d:string)=>formatDate(d,zone),pub=o.publications.find(p=>p.relation==='conflict')||o.publications[0];
  const name=pub?.name||'The published rota';
  const all=[pub?.starts_on,o.starts_on].filter(Boolean).sort()[0],stop=[pub?(pub.effective_until||pub.ends_on):'',o.ends_on].sort().at(-1)!;
  const pos=(d:string)=>Math.max(0,Math.min(100,(Date.parse(d)-Date.parse(all))/(Date.parse(stop)-Date.parse(all))*100));
  const seg=(cls:string,a:string,b:string,text:string)=>{const n=el('span',{class:cls},text);n.style.setProperty('left',pos(a)+'%');n.style.setProperty('width',Math.max(0,pos(b)-pos(a))+'%');return n;};
  const mini=(label:string,...tracks:HTMLElement[][])=>el('span',{class:'sd-mini',role:'img','aria-label':label},...tracks.map(t=>el('span',{class:'sd-mini-track'},...t)),
    el('span',{class:'sd-mini-axis','aria-hidden':'true'},...[all,stop].map((d,i)=>{const n=el('span',{},fmt(i?lastIncludedDate(d):d));n.style.setProperty(i?'right':'left','0');return n;})));
  const group='ov-'+Math.random().toString(36).slice(2,8);
  const opts=o.options;const preferred=opts.find(x=>x.choice===keep?.choice&&x.available)||opts.find(x=>x.default&&x.available)||opts.find(x=>x.available);
  // `chosen`: the takeover date is the person's, not the server's suggestion (which follows the dates).
  let date:HTMLInputElement|null=null,chosen=false;
  const describe=(x:Row)=>{
    // Not available (the published rota covers every day): no range to state; the server's reason says why.
    if(x.choice==='start_after'&&!x.available)return {title:'Start after it',text:'',mini:null};
    if(x.choice==='start_after')return {title:'Start after it',text:`The draft runs ${fmt(x.starts_on)} – ${fmt(lastIncludedDate(x.ends_on))}. ${name} stays as published.`,
      mini:mini(`${name} until ${fmt(lastIncludedDate(x.starts_on))}, draft from ${fmt(x.starts_on)}`,[seg('sd-mini-pub',pub.starts_on,x.starts_on,name),seg('sd-mini-draft',x.starts_on,x.ends_on,'Draft')])};
    if(x.choice==='replace_from')return {title:'Replace from a date',text:'',mini:null};
    return {title:'Change the published rota',text:`Edit ${name} as an amendment instead of a new draft. Staff keep the published version until the change is approved and published.`,mini:null};
  };
  const items=opts.map(x=>{
    const d=describe(x),input=el('input',{type:'radio',name:group,value:x.choice,disabled:!x.available}) as HTMLInputElement;input.checked=x===preferred;
    const body=el('span',{class:'sd-option-body'},el('strong',{},d.title,x.default?badge('Default'):null),d.text?el('span',{},d.text):null);
    if(x.choice==='replace_from'&&x.available){
      const mine=keep?.choice==='replace_from'&&keep.publication_id===x.publication_id&&keep.starts_on&&keep.starts_on>=x.earliest&&keep.starts_on<=x.latest?keep.starts_on:'';
      chosen=!!mine;
      date=el('input',{type:'date',value:mine||x.starts_on,min:x.earliest,max:x.latest,'aria-label':'Takes over from'}) as HTMLInputElement;
      const words=el('span',{}),track=el('span',{});
      const draw=()=>{const v=(date?dateValue(date):'')||x.starts_on;words.textContent=`${name} stays in force until ${fmt(lastIncludedDate(v))}; this draft takes over from ${fmt(v)}.`;
        track.replaceChildren(mini(`${name} in force until ${fmt(lastIncludedDate(v))}, replaced from ${fmt(v)}; draft from ${fmt(v)}`,
          [seg('sd-mini-pub',pub.starts_on,v,name),seg('sd-mini-gone',v,pub.effective_until||pub.ends_on,'Replaced')],[seg('sd-mini-draft',v,x.ends_on,'Draft')]));};
      date.addEventListener('input',()=>{chosen=true;input.checked=true;sync();draw();onChange();});draw();
      body.append(el('label',{class:'field sd-date'},el('span',{},'Takes over from'),dateInput(date)),words,track);
    }else if(d.mini)body.append(d.mini);
    if(!x.available&&x.why)body.append(el('small',{class:'muted'},x.why));
    const label=el('label',{class:'sd-option'+(x.available?'':' disabled')},input,body);
    input.addEventListener('change',()=>{sync();onChange();});
    return {x,input,label};
  });
  const sync=()=>items.forEach(i=>i.label.classList.toggle('on',i.input.checked));sync();
  const pubs=o.publications.map(p=>el('div',{class:'rc-issue'},el('span',{class:'sd-dot','aria-hidden':'true'}),el('span',{class:'issue-text'},el('strong',{},`${p.name} · Published`),
    el('small',{},`${fmt(p.starts_on)} – ${fmt(lastIncludedDate(p.effective_until||p.ends_on))} · overlaps ${fmt(p.overlap.starts_on)} – ${fmt(lastIncludedDate(p.overlap.ends_on))} (${plural(Math.round((Date.parse(p.overlap.ends_on)-Date.parse(p.overlap.starts_on))/864e5),'day')})`))));
  const competing=o.drafts.length?note(`Also being planned for these days: ${o.drafts.map(d=>`${d.name} (${d.status==='draft'?'draft':d.status==='submitted'?statusLabel('submitted').toLowerCase():'approved'}, ${fmt(d.overlap.starts_on)} – ${fmt(lastIncludedDate(d.overlap.ends_on))})`).join(', ')}. You can compare them side by side.`,'info'):null;
  const root=el('fieldset',{class:'form-section span-2 sd-fit'},el('legend',{},legendText),...pubs,el('div',{class:'sd-options',role:'radiogroup','aria-label':legendText},...items.map(i=>i.label)),competing||'');
  const value=():OverlapValue|null=>{const i=items.find(i=>i.input.checked);if(!i)return null;
    return {choice:i.x.choice,starts_on:i.x.choice==='replace_from'&&date&&dateValue(date)?dateValue(date):i.x.starts_on,publication_id:i.x.publication_id};};
  /** The primary button repeats the choice ("Create draft from 2 Nov"). */
  const verb=(prefix:string)=>{const v=value();return !v?prefix:v.choice==='amend'?'Change the published rota':`${prefix} from ${new Intl.DateTimeFormat('en-GB',{day:'numeric',month:'short',timeZone:'UTC'}).format(new Date(v.starts_on+'T12:00:00Z'))}`;};
  /** What a redraw of the group for new dates keeps (its `keep`): the choice, and the takeover date only when chosen. */
  const kept=():OverlapValue|null=>{const v=value();return v&&{...v,starts_on:v.choice==='replace_from'&&chosen&&date&&dateValue(date)||''};};
  return {root,value,kept,verb,needed:o.publications.some(p=>p.relation==='conflict')};
}
/** The day summaries as this page may show them: `stale` marks the draft on screen whose last check no longer holds
 *  (checkHolds). What was wrong stays; nothing of it says that all is well. */
export const withStale=<T extends {sources:readonly {id:string;checked?:boolean}[]}>(data:T,id:string,holds:boolean):T=>holds?data:{...data,sources:data.sources.map(s=>s.id===id&&s.checked?{...s,stale:true}:s)};
