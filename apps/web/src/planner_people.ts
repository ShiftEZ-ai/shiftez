import {type Legend,tagChip,rankColour,colourOf,legend,LEGEND_ORDER,el,icon,hoverWithin,formatDate,formatTime,toLocal,labelOf,empty,button,plural,CAPABILITY,hostLegend,readFailed,overflowMore,note,departmentToday} from './dom.js';
import {SEVERITY_WORDS,LEVEL_WORDS} from './issue_marker.js';
import type {LiveHost} from './autoschedule_live.js';
import {fullNameOf,distinctNames,paperLabels,withoutContact} from './person_label.js';
import {get,onSessionReset,sessionChanged} from './api.js';
import {addDays,isWeekend,shiftDaySpan,LAYER_DEFAULTS} from './planner_logic.js';
import {dutyColour,attachMenu,weekView,coverOf,openPlaces,openAssignment,scheduleWidths,colourRule,type WeekHooks,type ShiftPatchResult,markOpen,markWeekend,markToday,roving,showPairs,emptyRow} from './planner_week.js';
import {propertiesOf,sessionCode,itemParts,itemNodes,itemWords,itemHead,itemSaysWords,ITEM_DRAWS} from './schedule_item.js';
import {teamOf} from './planner_teams.js';
import {wishWords} from './wishes.js';
import type {Context} from './forms.js';
import type {Row,WorkspaceData} from './types.js';
import type {AvailabilityList,AvailabilityListItem,TimelineItem,TimelineResponse} from './generated.js';
import {scheduleLeave} from './schedule.js';
import {TERMS} from './terms.js';
import {tag,ruleSummary,dayTitle,addsToSelection,selectSession} from './planner_rules.js';
import {leaveTypeName,causeText} from './findings.js';
import {issueMarker,issueLabel,issueList,findingIssue,openMarkerFrom} from './issue_marker.js';
import {totalsOf,totalName,totalCount,indexQuotas,quotaOver,totalText,totalLabel} from './planner_totals.js';
import {timesOfDay} from './times_of_day.js';

type Group='rank'|'tag'|'team'|'none';type Sort='hours-desc'|'hours-asc'|'name'|'name-desc';
// Viewer choices for this page visit (not saved). The planner's collection toolbar sets find, group and sort.
const state={find:'',group:'rank' as Group,sort:'hours-desc' as Sort,collapsed:new Set<string>(),/** Schedule's Leave & wishes layer. */leave:LAYER_DEFAULTS.leave,/** Its Rotations layer. */rotations:LAYER_DEFAULTS.rotations};
export const peopleView=state;
export const PEOPLE_GROUPS=[{key:'rank',label:'Rank'},{key:'tag',label:'Tag'},{key:'team',label:'Supervision team'}];
export const PEOPLE_SORTS=[{key:'hours',label:'Hours'},{key:'name',label:'Name'}];
/** Whether the People search finds a person (`q` trimmed, lower case): their name, code or one of their tags. Print or
 *  export reads the same when it lists a People view's sessions as data. */
export const findsPerson=(p:Row,q:string,code:(p:Row)=>string)=>fullNameOf(p).toLowerCase().includes(q)||code(p).toLowerCase().includes(q)||((p.tags||[]) as string[]).some(t=>t.toLowerCase().includes(q));
let redrawPeople:(()=>void)|null=null;
/** Redraw the open People view after its find, group or sort changed (no reload). */
export function refreshPeople(){redrawPeople?.();}
// Rotations and protected time: one read per account, days in view and department input and availability revisions (a
// saved rotation or protected time bumps one), kept across redraws of the same days.
let rotationCache:{key:string;read:Promise<Map<string,TimelineItem[]>>}|null=null;
onSessionReset(()=>{rotationCache=null;});

const dayWeekdayNarrow=new Intl.DateTimeFormat('en-GB',{weekday:'narrow',timeZone:'UTC'});
const dayWeekdayShort=new Intl.DateTimeFormat('en-GB',{weekday:'short',timeZone:'UTC'});

// Wishes to work (on duty, a wanted duty) and wishes for time off (a day off, a duty to avoid) are marked apart.
const WISH_TONE=(kind:string)=>['prefer_on','prefer_shift_type'].includes(kind)?'on':'off';
/** Leave and wishes on a person × day grid (D80): People × Days (its Layers switch) and the codes/counts grid (the view's
 *  Leave and wishes property). Leave comes from recorded availability, never a private reason, read once per availability
 *  revision; a cell drawn before it arrives is marked when it does (even while the page is still built off-screen; a page
 *  that was left had this read aborted, so nothing stale is marked). Wishes are the rota's own. `wish` before a cell's
 *  chips, `leave` after them (it adds the leave to their names). Auditors and programme leads may not read availability.
 *  `ptDrawn`: the recorded protected time the Rotations layer draws as its PT chip (rotationLayer `ptDrawn`) is left to
 *  it, so a protected morning never reads as a whole day away; protected time it does not draw is still shaded. */
export function leaveLayer(ctx:Context,data:WorkspaceData,key:Legend,zone:string,days:string[],on:boolean,hooks:Pick<WeekHooks,'leaveReady'>,ptDrawn?:Promise<Set<string>>){
  const mayRead=on&&!!days.length&&ctx.permits(CAPABILITY.STAFF,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER);
  type DatedLeave={row:AvailabilityListItem;first:string;last:string};
  const leaveOf=new Map<string,DatedLeave[]>();
  const cells=new Set<{cell:HTMLElement;pid:string;day:string}>();
  const byCell=new WeakMap<HTMLElement,{cell:HTMLElement;pid:string;day:string}>();
  // The day's leave: a blocking entry first; leave whose type does not block duties is shown apart, never as blocking.
  const awayOn=(away:DatedLeave[],d:string)=>{const on=away.filter(a=>a.first<=d&&d<=a.last);
    return (on.find(a=>a.row.counts_as_unavailable)||on[0])?.row;};
  // Its type shows as far as the department's leave setting allows (findings.ts leaveTypeName).
  const markLeave=(cell:HTMLElement,a:Row)=>{
    const block=a.counts_as_unavailable!==false,name=leaveTypeName(a);
    const words=block?'On leave or away'+(name?' · '+name:''):`${name||'Leave'} · does not block duties`;
    cell.classList.add(block?'leave':'leave-soft');cell.setAttribute('data-tip',words);
    cell.querySelector(':scope>.pg-rot')?.remove();  // a rotation is named only on a day with no leave (rotationLayer)
    const pt=cell.querySelector<HTMLElement>(':scope>.pg-pt[data-own]');if(pt){pt.setAttribute('aria-label',pt.dataset.own!);pt.dataset.tip=pt.dataset.own!;}  // so PT no longer names it
    // The cell is the drawn mark (its pattern), stamped as its key entry (dom.ts legend `mark`).
    if(block)key.mark(cell,'leave',el('span',{class:'pg-leave-key','aria-hidden':'true'}),'Leave or away');else key.mark(cell,'leave-soft',el('span',{class:'pg-leave-key soft','aria-hidden':'true'}),'Leave that does not block duties');
    const chips=cell.querySelectorAll('.pg-chip,.pg-more');chips.forEach(c=>c.setAttribute('aria-label',c.getAttribute('aria-label')+' · '+(block?'on leave'+(name?' ('+name+')':''):words)));
    const label=cell.getAttribute('aria-label');
    if(label)cell.setAttribute('aria-label',label+' · '+words);
    else if(!chips.length)cell.prepend(el('span',{class:'sr-only'},words));};
  // A failed read says so beside the grid with Retry (unmarked cells would read as available); it is never cached. A
  // session change or a page left stays silent.
  const status=el('div',{class:'pg-leave-status','data-export-skip':''});
  const apply=(r:AvailabilityList,drawn?:Set<string>)=>{
    leaveOf.clear();
    for(const row of r.availability){if(row.retracted||drawn?.has(row.id))continue;
      let away=leaveOf.get(row.person_id);if(!away)leaveOf.set(row.person_id,away=[]);
      away.push({row,first:toLocal(row.start,zone).slice(0,10),last:toLocal(new Date(Date.parse(row.end)-1).toISOString(),zone).slice(0,10)});}
    if(r.availability_partial)status.replaceChildren(note(TERMS.leaveIncomplete,'warning'));
    for(const {cell,pid,day} of cells){const away=leaveOf.get(pid),a=away&&awayOn(away,day);if(a)markLeave(cell,a);}};
  const read=async():Promise<boolean>=>{
    status.replaceChildren();
    try{
      const loaded=scheduleLeave(ctx.me,days[0],addDays(days.at(-1)!,1),data);
      const [r,drawn]=await Promise.all([loaded.data??loaded.p,ptDrawn]);
      apply(r,drawn);
      return r.availability_partial;
    }catch(e){
      if(!sessionChanged(e))status.replaceChildren(readFailed('leave',e,read,'leave','People may show as available.'));
      return true;
    }
  };
  if(mayRead)hooks.leaveReady=read();
  const wishesOf=new Map<string,Row[]>();for(const x of on?data.wishes||[]:[]){let arr=wishesOf.get(x.person_id);if(!arr)wishesOf.set(x.person_id,arr=[]);arr.push(x);}
  return {
    /** Where incomplete or failed leave reads are said, beside the grid. */
    status,
    clear:()=>{cells.clear();},
    /** Unregisters a replaced row's cells before in-place patching swaps it out. */
    drop(row:HTMLElement){for(const c of row.querySelectorAll<HTMLElement>('.pg-cell')){const entry=byCell.get(c);if(entry){cells.delete(entry);byCell.delete(c);}}},
    /** A staff wish on this day: a small corner mark (kept by auto-schedule when it can; hover for what was asked). */
    wish(cell:HTMLElement,pid:string,d:string){
      const wished=(wishesOf.get(pid)||[]).filter(x=>x.first_day<=d&&d<=x.last_day);if(!wished.length)return;
      const text='Wish: '+wished.map(x=>wishWords(x,ctx.catalogues.assignment_types||[])).join('; ');
      const mark=el('span',{class:'pg-wish '+wished[0].kind,role:'img','aria-label':text,'data-tip':text});
      // One corner mark stands for every wish of the day: stamped as each tone's entry.
      for(const x of wished)key.mark(mark,'wish:'+WISH_TONE(x.kind),el('span',{class:'pg-wish-key '+x.kind,'aria-hidden':'true'}),WISH_TONE(x.kind)==='on'?'Wish to work':'Wish for time off',1);
      cell.append(mark);},
    /** The same person and day can appear in several expanded groups. */
    leave(cell:HTMLElement,pid:string,day:string){if(!on)return;const entry={cell,pid,day};cells.add(entry);byCell.set(cell,entry);
      const away=leaveOf.get(pid),a=away&&awayOn(away,day);if(a)markLeave(cell,a);},
  };
}

/** Rotations and protected time on People × Days (its Rotations layer, on by default): the person timeline's rotation and
 *  protected-time items (GET /api/timeline, scoped by the server to whom the reader may see). A day with no duty and no
 *  leave names the rotation (its type's short name, the full name read out); protected time is an outlined PT chip on any
 *  day, under the day's duties. A cell drawn before the read lands is marked when it does. `draw` after the cell's chips
 *  and leave. `ptDrawn`: the ids of the recorded protected time (availability) it draws, empty when off or failed; the
 *  leave layer leaves those to it (leaveLayer `ptDrawn`). `oneLine` (Row height › Same for every row): the cell stays one
 *  line, so its duty button (the chip, or the "+n" that folds the day) also says the protected time and carries the PT
 *  corner, and the cell's `data-pt` gives its words to the chip's card and the "+n" list; with no duty, PT beside a
 *  rotation names both (app.css shows which on wide and narrow cells). */
export function rotationLayer(ctx:Context,key:Legend,days:string[],on:boolean){
  // The person timeline answers staff (themselves) and team readers; another role draws no rotations.
  const mayRead=on&&!!days.length&&ctx.permits(CAPABILITY.STAFF,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER,CAPABILITY.ADMIN,CAPABILITY.AUDITOR,CAPABILITY.PROGRAMME_LEAD);
  const o=ctx.me.organisation,start=days[0],end=mayRead?addDays(days.at(-1)!,1):'';
  const cacheKey=`${ctx.me.identity_id}|${start}|${end}|${o.input_revision}|${o.availability_revision}`;
  const cells=new Set<[HTMLElement,string,string,boolean]>();
  const byCell=new WeakMap<HTMLElement,[HTMLElement,string,string,boolean]>();
  let items:Map<string,TimelineItem[]>|null=null;
  const shortOf=new Map((ctx.catalogues.rotation_types||[]).map(r=>[r.id,r.short_name as string|undefined]));
  const covers=(x:TimelineItem,d:string)=>x.starts_on<=d&&(!x.ends_on||d<x.ends_on);
  const ptKey=()=>el('span',{class:'pg-pt','aria-hidden':'true'},'PT');
  const mark=(cell:HTMLElement,pid:string,d:string,oneLine:boolean)=>{
    const mine=(items?.get(pid)||[]).filter(x=>covers(x,d));
    const r=mine.find(x=>x.kind==='rotation');
    let rot:HTMLElement|null=null;
    if(r&&!cell.querySelector(':scope>.pg-chip')&&!cell.classList.contains('leave')&&!cell.classList.contains('leave-soft')){
      const short=shortOf.get(String(r.details?.rotation_type_id))||r.label,words='Rotation · '+r.label;
      cell.prepend(rot=key.mark(el('span',{class:'pg-rot',role:'img','aria-label':words,'data-tip':words},short),'rot:'+short,el('span',{class:'pg-rot','aria-hidden':'true'},short),short===r.label?'Rotation':words,2));}
    if(!mine.some(x=>x.kind==='protected_time'))return;
    const kept=mine.filter(x=>x.kind==='protected_time').map(x=>x.label).filter(x=>x&&x!=='Protected time');
    const words=['Protected time',...new Set(kept)].join(' · ');
    const pt=key.mark(el('span',{class:'pg-pt',role:'img','aria-label':words,'data-tip':words},'PT'),'pt',ptKey(),'Protected time',2);
    cell.classList.add('has-pt');
    cell.append(pt);
    if(!oneLine)return;
    const duty=cell.querySelector<HTMLElement>(':scope>.pg-more')||cell.querySelector<HTMLElement>(':scope>.pg-chip');
    if(duty){
      // The duty button says it (a narrow cell hides the PT beside it); the PT beside it is not read twice.
      pt.setAttribute('aria-hidden','true');cell.dataset.pt=words;
      duty.setAttribute('aria-label',duty.getAttribute('aria-label')+' · '+words);
      duty.append(key.mark(el('span',{class:'pg-pt-in','aria-hidden':'true'}),'pt',ptKey(),'Protected time',2));
    }else if(rot){
      // PT and the rotation: a narrow cell shows PT alone, so PT names both and the rotation is not read twice.
      const both=words+' · '+rot.getAttribute('aria-label');
      pt.dataset.own=words;pt.setAttribute('aria-label',both);pt.dataset.tip=both;rot.setAttribute('aria-hidden','true');
    }};
  // Every page of people the reader may see (the server's pages hold up to 200).
  const page=(offset:number,into:Map<string,TimelineItem[]>):Promise<Map<string,TimelineItem[]>>=>get<TimelineResponse>(`/api/timeline?start=${start}&end=${end}&layers=rotation,protected_time&limit=200&offset=${offset}`)
    .then(r=>{for(const p of r.people)into.set(p.id,p.items);return r.has_more&&r.people.length?page(offset+r.people.length,into):into;});
  // A failed read says so beside the grid with Retry; it is never cached. A session change or a page left stays silent.
  const status=el('div',{class:'pg-rot-status'});
  let landed:(ids:Set<string>)=>void=()=>{};
  const ptDrawn=new Promise<Set<string>>(r=>{landed=r;});
  const read=()=>{status.replaceChildren();
    if(rotationCache?.key!==cacheKey)rotationCache={key:cacheKey,read:page(0,new Map())};
    const held=rotationCache;
    void held.read.then(m=>{items=m;
      landed(new Set([...m.values()].flat().filter(x=>x.kind==='protected_time'&&x.source==='availability').map(x=>x.id)));for(const [cell,pid,d,one] of cells)mark(cell,pid,d,one);},
      e=>{landed(new Set());if(rotationCache===held)rotationCache=null;if(!sessionChanged(e))status.replaceChildren(readFailed('rotations',e,read,'rotations','Rotations and protected time may be missing.'));});};
  if(mayRead)read();else landed(new Set());
  return {status,ptDrawn,clear:()=>{cells.clear();},
    drop(row:HTMLElement){for(const c of row.querySelectorAll<HTMLElement>('.pg-cell')){const entry=byCell.get(c);if(entry){cells.delete(entry);byCell.delete(c);}}},
    /** This person's rotation and protected time on this day, now and when the read lands. */
    draw(cell:HTMLElement,pid:string,d:string,oneLine=false){if(!mayRead)return;const entry:[HTMLElement,string,string,boolean]=[cell,pid,d,oneLine];cells.add(entry);byCell.set(cell,entry);if(items)mark(cell,pid,d,oneLine);}};
}

type PeoplePatcher=(nextData:WorkspaceData,shiftIds:readonly string[],opts?:{visible?:Row[]})=>ShiftPatchResult;
const peoplePatchers=new WeakMap<HTMLElement,PeoplePatcher>();
/** Patches only the affected person rows (and Open places row) in an already-mounted People grid in place.
 *  Falls back cleanly on structural changes (team grouping, visibility/filter set change, hours-sort reorder, print). */
export function patchPeopleShifts(host:HTMLElement,nextData:WorkspaceData,shiftIds:readonly string[],opts?:{visible?:Row[]}):ShiftPatchResult{
  const root=peoplePatchers.has(host)?host:host.querySelector<HTMLElement>('.ppl');
  const patcher=root?peoplePatchers.get(root):undefined;
  return patcher?patcher(nextData,shiftIds,opts):{patched:0,fallback:true};
}

/** People view: one row per person across the rota, grouped by rank, with leave, rule issues and the view's totals
 *  (Hours by default) against the person's quotas. */
export function peopleTimeline(ctx:Context,data:WorkspaceData,visible:Row[],hooks:Pick<WeekHooks,'name'|'code'|'details'|'view'|'menu'|'onShowAll'|'leaveReady'>,filtered:boolean,range?:string[]){
  const zone=ctx.me.organisation.timezone;
  let curData=data,curVisible=visible,w=curData.workspace;
  const root=el('div',{class:'ppl'});
  // The view's range (one page of days); without one, the whole rota up to 62 days.
  const days:string[]=range?[...range]:[];if(!range)for(let d=String(w.starts_on).slice(0,10);d<String(w.ends_on).slice(0,10)&&days.length<62;d=addDays(d,1))days.push(d);
  // Each duty says what the view's properties say (the one item renderer); a grid cell starts from the code alone.
  const props=propertiesOf(weekView.props,'chip'),pairs=showPairs('chip');
  const today=departmentToday();
  const buildByPerson=(list:Row[])=>{
    const m=new Map<string,{shift:Row;p:Row}[]>();
    for(const s of list)for(const p of s.participants){let arr=m.get(p.person_id);if(!arr)m.set(p.person_id,arr=[]);arr.push({shift:s,p});}
    return m;
  };
  const buildIssues=(ws:Row)=>{
    const m=new Map<string,Row[]>();
    for(const f of (ws.validation?.findings||[]) as unknown as Row[])if(f.person_id&&f.shift_id&&f.severity==='error'){const k=f.person_id+':'+f.shift_id;let arr=m.get(k);if(!arr)m.set(k,arr=[]);arr.push(f);}
    return m;
  };
  const buildBreaches=(ws:Row)=>{
    const m=new Map<string,string[]>(),seen=new Map<string,Set<string>>();
    for(const f of (ws.validation?.findings||[]) as unknown as Row[])if(f.person_id&&!f.shift_id&&f.cause){const t=causeText(f);let s=seen.get(f.person_id);if(!s)seen.set(f.person_id,s=new Set());if(!s.has(t)){s.add(t);let arr=m.get(f.person_id);if(!arr)m.set(f.person_id,arr=[]);arr.push(t);}}
    return m;
  };
  let byPerson=buildByPerson(curVisible);
  // A person's must-fix findings on a session, as the one issue item (issue_marker.ts; UIUX-AUDIT L5: no "!" chip of its own).
  let issues=buildIssues(w);
  // A breach of the person's own rule (a quota) with its cause: said on their row in words, the cause on hover and in
  // the rules panel the row opens (findings.ts causeText).
  let breaches=buildBreaches(w);
  const breachMark=(list:string[])=>key.mark(el('span',{class:'pg-breach',role:'img','aria-label':'Rule breach: '+list.join('; '),'data-tip':list.join(' · ')},icon('alert'),'Breach'),
    'breach',el('span',{class:'pg-breach lg-mark','aria-hidden':'true'},icon('alert'),'Breach'),'Breach of their own rule (hover for the cause)');
  // The view's totals after the days, in its order; one whose time of day or duty type is gone is not drawn.
  const src={times:timesOfDay(ctx.me.department),types:ctx.catalogues.assignment_types||[]};
  const totals=totalsOf(weekView.totals).filter(t=>t.on&&totalName(t.key,src)),withHours=totals.some(t=>t.key==='hours');
  let quotaOf=indexQuotas(w.validation?.quota_report?.rows||[],days,w);
  const current=(r:Row)=>(!r.starts_on||r.starts_on<=days.at(-1)!)&&(!r.ends_on||r.ends_on>days[0]);
  const categoryById=new Map((ctx.catalogues.categories||[]).map(c=>[c.id,c]));
  const primaryRoleByPerson=new Map<string,Row>();
  for(const r of ctx.catalogues.memberships||[])if(!primaryRoleByPerson.has(r.person_id)&&current(r)){const cat=categoryById.get(r.category_id);if(cat)primaryRoleByPerson.set(r.person_id,cat);}
  const roleRow=(pid:string)=>primaryRoleByPerson.get(pid);
  const rankOf=(pid:string)=>{const c=roleRow(pid);return c?labelOf(c):'No rank';};
  // A rank group's band is its rank's one tint (C21), the same key entry as Colour by Rank (c:r:, colourRule); other groups are neutral.
  const groupRank=new Map<string,string>();
  // `only`: the sessions of one supervision team (Group by Supervision team counts each team's own duties).
  const hoursOf=(pid:string,only?:Set<string>,map=byPerson)=>totalCount('hours',(map.get(pid)||[]).filter(x=>!only||only.has(x.shift.id)),zone,src.times);
  // The key lists the duty codes and marks the drawn rows show (collapsed groups and search change it).
  const key=legend('Duty key'),colours=colourRule(ctx,days,key);
  const gridWrap=el('div',{class:'week-scroller',tabindex:0,'aria-label':'People timeline · scrollable'});
  root.append(gridWrap,key.root);

  // Leave and wishes (the Layers switch here): one helper with the codes/counts grid (leaveLayer). Protected time the
  // Rotations layer draws is its PT chip only, never leave shading.
  const placed=rotationLayer(ctx,key,days,state.rotations);
  const layer=leaveLayer(ctx,curData,key,zone,days,state.leave,hooks,placed.ptDrawn);gridWrap.before(layer.status,placed.status);

  // Schedule: the days around the draft are the published layer (grey); an accent edge marks where the draft starts.
  const ctxCls=(d:string)=>curData.context?((d<w.starts_on||d>=w.ends_on)?' sd-ctx':'')+(d===w.starts_on?' sd-edge':''):'';
  // Each session's local day and day bucket, computed once per draw (kills O(D × S) header scan).
  const days0=new WeakMap<Row,string>(),dayOf=(s:Row)=>{let d=days0.get(s);if(!d){d=toLocal(s.start,zone).slice(0,10);days0.set(s,d);}return d;};
  const shiftsByDay=new Map<string,string[]>();
  for(const s of curVisible){const d=dayOf(s);let arr=shiftsByDay.get(d);if(!arr)shiftsByDay.set(d,arr=[]);arr.push(s.id);}
  // The planner opens the person on that session in its one panel (REQ-PANEL); a published session around the draft
  // opens read-only, as the Week and Timeline grids do (one session panel, never a second card).
  const openDuty=(e:MouseEvent,shift:Row,p:Row)=>{if(!shift.context&&addsToSelection(e)){selectSession(shift);return;}if(!shift.context&&openAssignment(shift,p.id))return;(shift.context?hooks.view||hooks.details:hooks.details)(shift);};
  function draw(){
    const q=state.find.trim().toLowerCase();
    // Everyone by id, once per draw: team heads and trainees' supervisors are named from it (not a scan per duty).
    const personById=new Map(ctx.catalogues.people.map(p=>[p.id,p]));
    let people=ctx.catalogues.people.filter(p=>byPerson.has(p.id)||(!filtered&&p.active!==false));
    if(q)people=people.filter(p=>findsPerson(p,q,hooks.code));
    // A trainee's recorded supervisor on the same session (never rank or team lead).
    const leadOf=(shift:Row,p:Row)=>p.participation==='trainee'&&p.supervisor_person_id&&(shift.participants as Row[]).some(x=>x.person_id===p.supervisor_person_id)?personById.get(p.supervisor_person_id):undefined;
    // The view's names: only people whose labels clash among the rows shown expand (person_label.ts distinctNames); on
    // paper, among the supervisors its duties name too, so a supervisor reads the same on every duty and on their row.
    // A duty's supervisor line is their name only (the label without contact parts); clashes are read in that label for
    // the rows too, so the row and the line expand alike, and the row keeps the whole label.
    const leads=weekView.forPrint&&pairs?people.flatMap(x=>(byPerson.get(x.id)||[]).map(d=>leadOf(d.shift,d.p))):[];
    const nameFn=weekView.forPrint?paperLabels:distinctNames;
    const all=[...people,...leads],bare=withoutContact(),leadName=nameFn(all,bare);
    let hours=new Map(people.map(p=>[p.id,hoursOf(p.id)]));
    const named=nameFn(all,undefined,leads.length?bare:undefined);
    const catalogOrder=new Map(people.map((p,i)=>[p.id,i]));
    const comparePeople=(a:Row,b:Row,hrs:Map<string,number>)=>{
      const d=state.sort==='name'?fullNameOf(a).localeCompare(fullNameOf(b)):state.sort==='name-desc'?fullNameOf(b).localeCompare(fullNameOf(a)):state.sort==='hours-asc'?hrs.get(a.id)!-hrs.get(b.id)!:hrs.get(b.id)!-hrs.get(a.id)!;
      return d||(catalogOrder.get(a.id)!-catalogOrder.get(b.id)!);
    };
    people.sort((a,b)=>comparePeople(a,b,hours));
    const groups=new Map<string,Row[]>(),groupName=new Map<string,string>();
    // Supervision teams (CA-03) come from each assignment's recorded supervisor on that same session (planner_teams.ts
    // teamOf): a trainee supervised by B one day and C the next is in both teams, each with only its own duties. Team
    // lead and rank never imply supervision. `scoped`: a person's sessions within one team.
    const NONE='No named supervision',scoped=new Map<string,Set<string>>();
    const teamsOf=(pid:string)=>{const keys:string[]=[];
      for(const {shift,p} of byPerson.get(pid)||[]){const lead=teamOf(shift.participants as Row[],p),k=lead?'team:'+lead:NONE;
        if(!groupName.has(k))groupName.set(k,lead?fullNameOf(personById.get(lead))||'Named supervisor':NONE);
        if(!keys.includes(k))keys.push(k);const at=k+'|'+pid;if(!scoped.has(at))scoped.set(at,new Set());scoped.get(at)!.add(shift.id);}
      return keys.length?keys:[NONE];};
    for(const p of people){const keys=state.group==='rank'?[rankOf(p.id)]:state.group==='team'?teamsOf(p.id):state.group==='tag'?(((p.tags||[]) as string[]).length?[(p.tags as string[])[0]]:['No tag']):['Everyone'];for(const k of keys){if(!groups.has(k)){groups.set(k,[]);groupRank.set(k,state.group==='rank'?roleRow(p.id)?.id||'':'');}groups.get(k)!.push(p);}}
    const nameOfGroup=(k:string)=>groupName.get(k)||k;
    // One team's sessions of a person (null: all of them, every grouping but Supervision team).
    const onlyIn=(k:string,pid:string)=>state.group==='team'?scoped.get(k+'|'+pid)||new Set<string>():null;
    layer.clear();placed.clear();key.clear();
    // Row height › Same for every row: one line per cell, a day's further duties behind "+n"; print always fits content.
    const uniform=weekView.sameRows&&!weekView.forPrint;
    const grid=el('div',{class:'people-grid'+(uniform?' uniform':''),role:'grid','aria-label':'Duties by person and day'});grid.style.setProperty('--days',String(days.length));
    grid.style.setProperty('--totals',String(totals.length));grid.classList.toggle('no-totals',!totals.length);
    const totalClass=(key:string)=>key==='hours'?'pg-hours':'pg-tot';
    // A chip is its duty type's code and hue, and Colour by's entry (dom.ts legend): one stamp for this grid's own chips and
    // the live auto-schedule view's (LiveHost.stamp; null: an open place), so a live chip is keyed like a drawn one.
    const stampChip=(n:Element,shift:Row,pid:string)=>{const code=weekView.colourBy==='type'?dutyColour(shift):'slate';
      key.mark(n,'t:'+shift.assignment_type_id,el('span',{class:`pg-chip duty-${code}`,'aria-hidden':'true'},sessionCode(ctx,shift)),shift.type_snapshot.name,weekView.colourBy==='type'?LEGEND_ORDER.colour:LEGEND_ORDER.colour+0.5);
      colours.codeMark(shift,n);return weekView.colourBy==='type'?code:colours.seenChip(shift,pid,n);};
    const openKey=(n:Element)=>markOpen(key,n,el('span',{class:'pg-chip pg-open lg-mark','aria-hidden':'true'},el('b',{},'+1')));
    let shiftOf=new Map(curData.shifts.map(x=>[x.id,x]));
    const placeOf=new Map((ctx.catalogues.locations||[]).map(l=>[l.id,l]));  // each chip names its place (QA-127a)
    type ChipMeta={shift:Row;p:Row;person:Row;lead?:Row;problem:ReturnType<typeof findingIssue>[];d:string;cell:HTMLElement};
    const chipMeta=new WeakMap<HTMLElement,ChipMeta>();
    // Single delegated click & hover handlers on the grid instead of per-chip listeners across every cell.
    grid.addEventListener('click',e=>{
      const chip=(e.target as Element|null)?.closest<HTMLElement>('button.pg-chip');
      const m=chip&&chipMeta.get(chip);
      if(m)openDuty(e as MouseEvent,m.shift,m.p);
    });
    hoverWithin(grid,node=>{
      const m=chipMeta.get(node);
      if(!m)return null;
      return {delay:400,build:()=>[el('div',{class:'hc-head'},el('span',{class:`hc-badge duty-${dutyColour(m.shift)}`},sessionCode(ctx,m.shift)),el('div',{},el('strong',{},m.shift.type_snapshot.name),el('small',{},`${formatDate(m.shift.start,zone)} · ${formatTime(m.p.start,zone)}–${formatTime(m.p.end,zone)} · ${labelOf(placeOf.get(m.shift.location_id))}${m.lead?' · with '+fullNameOf(m.lead):''}`))),
        m.problem.length?issueList(m.problem,{interactive:false}):el('ul',{class:'hc-lines'},el('li',{class:'hc-line ok'},el('span',{class:'hc-icon'},'✓'),el('span',{},el('strong',{},'No broken rules for this person here')))),
        ...(m.cell.dataset.pt?[el('p',{class:'hc-pt'},m.cell.dataset.pt)]:[]),
        ...ruleSummary({kind:'assignment',person:m.person.id,shift:m.shift.id,day:m.d,label:fullNameOf(m.person)})]};
    });
    hostLegend(grid,key);  // the rule map's exception marks in this grid are this key's entries
    (grid as LiveHost).stamp=(n,s,p)=>{if(s===null){openKey(n);return;}const x=shiftOf.get(s);if(x)stampChip(n,x,p);};
    (grid as LiveHost).quotaOf=quotaOf;
    const dayFmt=days.length>10?dayWeekdayNarrow:dayWeekdayShort;
    const headRowEl=el('div',{class:'pg-row pg-head',role:'row'},el('div',{class:'pg-name',role:'columnheader'},plural(people.length,'person','people')),
      ...days.map(d=>{const we=isWeekend(d);return tag((n=>(we&&markWeekend(key,n),d===today&&markToday(key,n),n))(el('div',{class:'pg-day'+(we?' weekend':'')+(d===today?' today':'')+ctxCls(d),role:'columnheader','aria-label':formatDate(d,zone)},el('small',{},dayFmt.format(new Date(d+'T12:00:00Z'))),el('span',{},String(Number(d.slice(8)))))),{kind:'day',label:dayTitle(d),day:d,days:[d],shifts:shiftsByDay.get(d)||[]},{pin:true});}),
      ...totals.map(t=>el('div',{class:totalClass(t.key),role:'columnheader'},totalName(t.key,src))));
    grid.append(headRowEl);
    scheduleWidths(grid,{row:headRowEl.querySelector<HTMLElement>(':scope>.pg-name'),col:headRowEl.querySelector<HTMLElement>(':scope>.pg-day'),colKey:'date'});
    // Open places, a row under the dates: where a place filled by auto-schedule visibly comes from (dashed, as the
    // Week view's "+ 1 open place"). Only while some day has one.
    const countOpen=(d:WorkspaceData,list:Row[])=>{
      const cover=coverOf(d),m=new Map<string,number>();
      for(const s of list)if(!s.context&&!s.cancelled){const n=openPlaces(cover.get(s.id));if(n)m.set(dayOf(s),(m.get(dayOf(s))||0)+n);}
      return m;
    };
    const buildOpenRow=(open:Map<string,number>)=>el('div',{class:'pg-row pg-open-row',role:'row'},el('div',{class:'pg-name',role:'rowheader'},el('strong',{class:'truncate'},'Open places')),
      ...days.map(d=>{const n=open.get(d)||0;return el('div',{class:'pg-cell'+ctxCls(d),role:'gridcell','data-day':d,...(n?{'aria-label':`${n} open place${n>1?'s':''}`}:{})},
        n?openKey(el('span',{class:'pg-chip pg-open','data-open':n,'aria-hidden':'true'},el('b',{},'+'+n))):'');}),...totals.map(t=>el('div',{class:totalClass(t.key),role:'gridcell'})));
    let openCounts=countOpen(curData,curVisible);
    let openRowEl:HTMLElement|null=null;
    if(openCounts.size){
      openRowEl=buildOpenRow(openCounts);
      grid.append(openRowEl);
    }
    if(!people.length)grid.append(emptyRow(empty(q?'No one matches':filtered?'Hidden by filters':'No people in this view',q?'Try another name, code or tag.':filtered?'People here do not match the filters or search.':'Nobody works these days.',filtered&&hooks.onShowAll?button('Show all',hooks.onShowAll,'secondary'):null,filtered?'filter':'people')));

    const sortedGroups=[...groups.entries()].sort((a,b)=>nameOfGroup(a[0]).localeCompare(nameOfGroup(b[0])));
    const shownPeopleIds=new Set(people.map(p=>p.id));
    const groupsByPerson=new Map<string,string[]>();
    for(const [name,list] of sortedGroups)for(const p of list){let gs=groupsByPerson.get(p.id);if(!gs)groupsByPerson.set(p.id,gs=[]);gs.push(name);}
    const groupRows=new Map<string,HTMLElement[]>();
    const groupBuilt=new Map<string,boolean>();
    const groupCountEls=new Map<string,{el:HTMLElement;list:Row[]}>();
    const rowByPerson=new Map<string,{group:string;row:HTMLElement}[]>();
    const chevrons=['chevronDown','chevronRight'] as const;
    const buildPersonRow=(name:string,person:Row)=>{
      const only=onlyIn(name,person.id),mine=(byPerson.get(person.id)||[]).filter(x=>!only||only.has(x.shift.id));
      const hoursIn=only?hoursOf(person.id,only):hours.get(person.id)!;
      // A team's row counts that team's duties only, so the person's whole-rota quotas are not set against it.
      const part=!!only&&only.size<(byPerson.get(person.id)||[]).length;
      // A tag chip's words are its whole meaning (its hue only repeats the tag): no key entry of its own.
      const tags=((person.tags||[]) as string[]).slice(0,2).map(t=>{const c=tagChip(t);c.dataset.lgSelf='';return c;});
      // Colour by person: the dot is that hue's mark (Colour by person reads no session).
      const dot=weekView.colourBy==='person'?el('span',{class:'person-dot','aria-hidden':'true'}):null;dot?.classList.add('duty-'+colours.seenChip({} as Row,person.id,dot));
      const row=el('div',{class:'pg-row person-group',role:'row','data-row-person':person.id},attachMenu(tag(el('div',{class:'pg-name',role:'rowheader'},el('strong',{class:'truncate',title:fullNameOf(person)},dot,named(person)),
        el('small',{class:'truncate'},breaches.has(person.id)?breachMark(breaches.get(person.id)!):'',hooks.code(person),...tags)),{kind:'person',person:person.id,label:fullNameOf(person),sub:[rankOf(person.id),hooks.code(person)].join(' · '),days,shifts:mine.map(x=>x.shift.id)},{pin:true}),hooks.menu,{person_id:person.id,day:days[0]},'Actions for '+fullNameOf(person)));
      const onDay=new Map<string,typeof mine>();for(const x of mine){const d=dayOf(x.shift);let arr=onDay.get(d);if(!arr)onDay.set(d,arr=[]);arr.push(x);}
      for(const d of days){
        const items=onDay.get(d)||[],more=uniform&&items.length>1;
        const cell=el('div',{class:'pg-cell'+ctxCls(d)+(more?' two':'')+(items.length?' has-chip':''),role:'gridcell','data-day':d});
        layer.wish(cell,person.id,d);
        for(const {shift,p} of more?items.slice(0,1):items){
          const problem=(issues.get(person.id+':'+shift.id)||[]).map(f=>findingIssue(f));
          // A trainee on the same session as their named supervisor is paired: with Supervision teams on, ↳ and the
          // supervisor's code (paper: their name, on a line of its own); its accessible name and card always say who.
          const trainee=p.participation==='trainee',lead=leadOf(shift,p);
          const parts=itemParts(ctx,shift,person.id,zone,props,{only:ITEM_DRAWS.chip}),words=itemWords(parts);
          if(itemSaysWords(parts))grid.classList.add('it-words');  // what is drawn decides, never the property alone
          const chip=el('button',{type:'button','data-session':shift.id,'data-person':person.id,class:`pg-chip${shift.cancelled?' cancelled':''}${shift.context?' sd-greychip':''}${trainee&&!lead?' alone':''}`,
            'aria-label':`${fullNameOf(person)} · ${shift.type_snapshot.name}${shift.cancelled?' · cancelled':''}${parts.some(x=>x.key==='location')?'':' · '+labelOf(placeOf.get(shift.location_id))} · ${formatDate(shift.start,zone)} ${formatTime(p.start,zone)}–${formatTime(p.end,zone)}${lead?' · with '+fullNameOf(lead):trainee?' · without their supervisor':''}${words.length?' · '+words.join(' · '):''}${problem.length?' · '+issueLabel(problem):''}`},
            // The view's properties in its order and form (TL and OT as the key's tags by default); the head in bold.
            ...itemNodes(parts,key,x=>x===itemHead(parts)?'pg-chip-head':x.key==='time'?'pg-chip-time':'pg-chip-meta',{head:true}),...(lead&&pairs?[key.mark(el('span',{class:'pr'},'↳ '+(weekView.forPrint?leadName(lead):hooks.code(lead))),'pair',el('span',{class:'vs-pair','aria-hidden':'true'},'↳'),'On the same session as their supervisor',1)]:[]));
          // The chip is the drawn mark of its code, its hue and each state it shows (dom.ts legend `mark`).
          chip.classList.add('duty-'+stampChip(chip,shift,person.id));
          // The shared issue marker (D78) at the chip's end, drawn inside it (the chip says the words); its key entry is
          // Must fix, and a click on the mark opens its popover.
          const mark=problem.length?issueMarker(problem,{title:fullNameOf(person),inside:true,key}):null;if(mark){chip.append(mark);openMarkerFrom(chip);}
          if(shift.cancelled)key.mark(chip,'closed',el('span',{class:'pg-chip cancelled','aria-hidden':'true'},sessionCode(ctx,shift)),'Session closed',LEGEND_ORDER.state);
          if(shift.context)key.mark(chip,'ctx',el('span',{class:'pg-chip sd-greychip lg-mark','aria-hidden':'true'},sessionCode(ctx,shift)),'Published, read-only',LEGEND_ORDER.layer);
          if(trainee&&!lead)key.mark(chip,'alone',el('span',{class:'pg-chip alone','aria-hidden':'true'},'TR'),'Trainee without their supervisor',1);
          tag(chip,{kind:'assignment',person:person.id,shift:shift.id,day:d,label:fullNameOf(person),sub:shift.type_snapshot.name},{own:true});
          chipMeta.set(chip,{shift,p,person,lead,problem,d,cell});
          cell.append(chip);
        }
        // "+n" beside the first chip opens the day's duties, each one opening as its chip does (and the day's protected
        // time). A must-fix on a duty it holds is marked on it, so no conflict hides behind it. A narrow cell or a phone
        // folds the first chip into it (app.css): its code before "+n", and its must-fix too, so the day is one button;
        // its name says the first duty as the chip does.
        if(more){
          const m=overflowMore(items.length-1,['duty','duties'],{of:`for ${fullNameOf(person)} on ${formatDate(d,zone)}`,all:items.length,cls:'link-button pg-more',title:'Duties',
            list:()=>[...items.map(({shift,p})=>{const b=el('button',{type:'button',class:'link-button'},`${shift.type_snapshot.name} · ${formatTime(p.start,zone)}–${formatTime(p.end,zone)}${shift.cancelled?' · cancelled':''}`);
              b.addEventListener('click',e=>openDuty(e,shift,p));return b;}),...(cell.dataset.pt?[el('span',{class:'pg-pop-pt'},cell.dataset.pt)]:[])]});
          const first=items[0].shift,chip=cell.querySelector(':scope>.pg-chip')!;
          const fold=el('span',{class:'pg-fold','aria-hidden':'true'},sessionCode(ctx,first));fold.classList.add('duty-'+stampChip(fold,first,person.id));
          m.prepend(fold);m.setAttribute('aria-label',m.getAttribute('aria-label')+' · '+chip.getAttribute('aria-label'));
          const issuesOf=(s:Row)=>(issues.get(person.id+':'+s.id)||[]).map(f=>findingIssue(f));
          const own=issuesOf(first),held=items.slice(1).flatMap(({shift})=>issuesOf(shift));
          const rest=issueMarker(held,{title:fullNameOf(person),inside:true,key});
          if(rest){m.append(rest);m.setAttribute('aria-label',m.getAttribute('aria-label')+' · '+issueLabel(held));}
          // The first duty's must-fix is on its chip; folded, one mark stands for the whole day's (app.css).
          if(own.length){const all=issueMarker([...own,...held],{title:fullNameOf(person),inside:true,key})!;all.classList.add('pg-fold-iss');rest?.classList.add('pg-held');m.append(all);}
          cell.append(key.mark(m,'more',el('b',{class:'pg-more lg-mark','aria-hidden':'true'},'+1'),'More duties',3));
        }
        layer.leave(cell,person.id,d);
        placed.draw(cell,person.id,d,uniform);
        row.append(cell);
      }
      for(const t of totals){
        // A total the person has a quota for over these days shows the quota's own count against its amount, with a bar;
        // over its maximum or target, the warning colour and an alert. Otherwise the view's count alone.
        const match=part?undefined:quotaOf(person.id,t.key),q=match?.row,over=quotaOver(q),name=totalName(t.key,src);
        const n=q?q.actual:t.key==='hours'?hoursIn:totalCount(t.key,mine,zone,src.times);
        const label=totalLabel(name,t.key,n,q?.amount,over,match?.period);
        const bar=q?el('span',{class:'pg-bar'+(over?' over':''),'aria-hidden':'true'},el('span',{})):null;
        (bar?.firstChild as HTMLElement|undefined)?.style.setProperty('--fill',String(Math.min(1,n/Math.max(1e-9,q!.amount))));
        // data-*: the auto-schedule live view moves the hours as duties move (autoschedule_live.ts).
        const cell=el('div',{class:totalClass(t.key)+(over?' over':''),role:'gridcell','data-total':t.key,
          ...(t.key==='hours'?{'data-hours':n,'data-of':q?Math.max(1e-9,q.amount):'','data-target':q?q.amount:''}:{}),
          'aria-label':label,title:q?label:undefined},
          over?icon('alert'):null,match?.period?el('small',{},'Rota quota '):null,
          el('span',{},mine.length||q?totalText(t.key,n,q?.amount):'—'),bar);
        if(over)key.mark(cell,'over',el('span',{class:'pg-tot-key','aria-hidden':'true'},icon('alert'),el('span',{class:'pg-bar over lg-bar'},el('span',{}))),'Over target');
        row.append(cell);
      }
      return row;
    };

    for(const [name,list] of sortedGroups){
      const shut=state.group!=='none'&&state.collapsed.has(name),rank=groupRank.get(name)||'',hue=rank?rankColour(rank):'';
      const total=list.reduce((a,p)=>{const only=onlyIn(name,p.id);return a+(only?hoursOf(p.id,only):hours.get(p.id)!);},0);
      const rows:HTMLElement[]=[];
      groupRows.set(name,rows);
      const buildGroupRows=()=>{
        const built:HTMLElement[]=[];
        for(const person of list){
          const row=buildPersonRow(name,person);
          rows.push(row);built.push(row);
          let listOf=rowByPerson.get(person.id);if(!listOf)rowByPerson.set(person.id,listOf=[]);
          listOf.push({group:name,row});
        }
        return built;
      };
      let headRow:HTMLElement|null=null;
      if(state.group!=='none'){
        const countEl=el('span',{class:'wk-count'},`${plural(list.length,'person','people')}${withHours?` · ${Math.round(total)} h`:''}`);
        groupCountEls.set(name,{el:countEl,list});
        const t=el('button',{type:'button',class:'wk-toggle','aria-expanded':String(!shut)},icon(shut?'chevronRight':'chevronDown'),hue?el('span',{class:`wk-swatch duty-${hue}`,'aria-hidden':'true'}):null,el('strong',{class:'truncate'},nameOfGroup(name)),countEl);
        t.addEventListener('click',()=>{
          const nowShut=!state.collapsed.has(name);
          if(nowShut)state.collapsed.add(name);else state.collapsed.delete(name);
          t.setAttribute('aria-expanded',String(!nowShut));
          const curIcon=t.firstElementChild;
          if(curIcon)curIcon.replaceWith(icon(chevrons[Number(nowShut)]));
          if(!nowShut&&!groupBuilt.get(name)){
            groupBuilt.set(name,true);
            const built=buildGroupRows();
            let anchor:Element=headRow!;for(const r of built){anchor.after(r);anchor=r;}
          }else for(const r of rows)r.hidden=nowShut;
          key.syncFrom(grid);
        });
        headRow=el('div',{class:'pg-row pg-group',role:'row'},hue?key.mark(el('div',{class:`pg-group-head wk-group-head duty-${hue}`,role:'rowheader'},t),'c:r:'+rank,'duty-'+hue,nameOfGroup(name),weekView.colourBy==='role'?LEGEND_ORDER.colour:LEGEND_ORDER.colour+0.75):el('div',{class:'pg-group-head wk-group-head',role:'rowheader'},t));
        grid.append(headRow);
      }
      if(!shut){
        groupBuilt.set(name,true);
        for(const row of buildGroupRows())grid.append(row);
      }else{
        groupBuilt.set(name,false);
      }
    }

    gridWrap.replaceChildren(grid);
    roving(grid,gridWrap);

    const firstPeriodDay=days[0]||'',lastPeriodDay=days[days.length-1]||'',periodDaysSet=new Set(days);
    const inPeriod=(s:Row)=>{if(!days.length)return false;const [first,last]=shiftDaySpan(s,zone);if(first>lastPeriodDay||last<firstPeriodDay)return false;if(first===last)return periodDaysSet.has(first);return days.some(d=>first<=d&&d<=last);};
    const findingSig=(list:Row[]|undefined)=>list?.length?list.map(f=>`${f.code||''}|${f.rule_id||''}|${f.message||''}|${f.severity||''}`).join('\0'):'';
    peoplePatchers.set(root,(nextData,shiftIds,opts)=>{
      if(!grid.isConnected||weekView.forPrint||state.group==='team'||weekView.onlyOpen||weekView.onlyIssues)return {patched:0,fallback:true};
      const sameWishes=nextData.wishes===curData.wishes||(!nextData.wishes?.length&&!curData.wishes?.length)||JSON.stringify(nextData.wishes)===JSON.stringify(curData.wishes);
      if(nextData.workspace.id!==curData.workspace.id||!sameWishes)return {patched:0,fallback:true};
      const nextVisible=(opts?.visible??nextData.shifts).filter(inPeriod);
      const nextShiftOf=new Map(nextData.shifts.map(x=>[x.id,x]));
      const nextVisById=new Map(nextVisible.map(x=>[x.id,x]));
      const curVisById=new Map(curVisible.map(x=>[x.id,x]));
      const affectedPeople=new Set<string>();
      for(const id of shiftIds){
        const prevS=curVisById.get(id),nextS=nextVisById.get(id);
        if(!prevS&&!nextS)continue;
        if(!prevS||!nextS||dayOf(prevS)!==dayOf(nextS))return {patched:0,fallback:true};
        for(const p of prevS.participants as Row[])affectedPeople.add(String(p.person_id));
        for(const p of nextS.participants as Row[])affectedPeople.add(String(p.person_id));
      }
      const nextByPerson=buildByPerson(nextVisible);
      const nextIssues=buildIssues(nextData.workspace);
      const nextBreaches=buildBreaches(nextData.workspace);
      const nextQuotaOf=indexQuotas(nextData.workspace.validation?.quota_report?.rows||[],days,nextData.workspace);
      const issueKeys=new Set([...issues.keys(),...nextIssues.keys()]);
      for(const k of issueKeys)if(findingSig(issues.get(k))!==findingSig(nextIssues.get(k)))affectedPeople.add(k.slice(0,k.indexOf(':')));
      const breachKeys=new Set([...breaches.keys(),...nextBreaches.keys()]);
      for(const pid of breachKeys)if((breaches.get(pid)||[]).join('\0')!==(nextBreaches.get(pid)||[]).join('\0'))affectedPeople.add(pid);
      for(const p of people)for(const t of totals){
        const a=quotaOf(p.id,t.key),b=nextQuotaOf(p.id,t.key);
        if(a?.period!==b?.period||a?.row.actual!==b?.row.actual||a?.row.amount!==b?.row.amount||quotaOver(a?.row)!==quotaOver(b?.row))affectedPeople.add(p.id);
      }
      for(const pid of affectedPeople){
        const person=personById.get(pid);
        const wasIn=shownPeopleIds.has(pid);
        const shouldBeIn=!!person&&(nextByPerson.has(pid)||(!filtered&&person.active!==false))&&(!q||findsPerson(person,q,hooks.code));
        if(wasIn!==shouldBeIn)return {patched:0,fallback:true};
      }
      const nextHours=new Map(hours);
      for(const pid of affectedPeople)if(shownPeopleIds.has(pid))nextHours.set(pid,hoursOf(pid,undefined,nextByPerson));
      if(state.sort==='hours-desc'||state.sort==='hours-asc'){
        const touchedGroups=new Set<string>();
        for(const pid of affectedPeople)for(const g of groupsByPerson.get(pid)||[])touchedGroups.add(g);
        for(const gName of touchedGroups){
          const list=groups.get(gName);if(!list||list.length<2)continue;
          const ordered=[...list].sort((a,b)=>comparePeople(a,b,nextHours));
          for(let i=0;i<list.length;i++)if(ordered[i].id!==list[i].id)return {patched:0,fallback:true};
        }
      }
      // Capture focus if it sits inside a row we are about to replace.
      const active=document.activeElement instanceof HTMLElement&&grid.contains(document.activeElement)?document.activeElement:null;
      const activeRow=active?.closest<HTMLElement>('.pg-row[data-row-person]')||null;
      const activePid=activeRow?.dataset.rowPerson||'';
      const savedFocus=active&&activePid&&affectedPeople.has(activePid)?{
        pid:activePid,
        inName:!!active.closest('.pg-name'),
        day:active.closest<HTMLElement>('.pg-cell')?.dataset.day||'',
        session:active.dataset.session||'',
        isMore:active.classList.contains('pg-more'),
      }:null;

      curData=nextData;curVisible=nextVisible;w=nextData.workspace;
      byPerson=nextByPerson;issues=nextIssues;breaches=nextBreaches;quotaOf=nextQuotaOf;hours=nextHours;shiftOf=nextShiftOf;
      (grid as LiveHost).quotaOf=quotaOf;

      const patchedNodes:HTMLElement[]=[];
      const nextOpen=countOpen(curData,curVisible);
      let openChanged=openCounts.size!==nextOpen.size;
      if(!openChanged)for(const [d,n] of nextOpen)if(openCounts.get(d)!==n){openChanged=true;break;}
      if(openChanged){
        openCounts=nextOpen;
        if(!nextOpen.size){openRowEl?.remove();openRowEl=null;}
        else{
          const nextRow=buildOpenRow(nextOpen);
          if(openRowEl)openRowEl.replaceWith(nextRow);else headRowEl.after(nextRow);
          openRowEl=nextRow;
          patchedNodes.push(nextRow);
        }
      }

      const affectedGroups=new Set<string>();
      for(const pid of affectedPeople){
        for(const g of groupsByPerson.get(pid)||[])affectedGroups.add(g);
        const entries=rowByPerson.get(pid);const person=personById.get(pid);
        if(!entries||!person)continue;
        for(const entry of entries){
          const oldRow=entry.row;
          layer.drop(oldRow);placed.drop(oldRow);
          const nextRow=buildPersonRow(entry.group,person);
          if(state.group!=='none'&&state.collapsed.has(entry.group))nextRow.hidden=true;
          oldRow.replaceWith(nextRow);
          entry.row=nextRow;
          const gRows=groupRows.get(entry.group);
          if(gRows){const idx=gRows.indexOf(oldRow);if(idx>=0)gRows[idx]=nextRow;}
          patchedNodes.push(nextRow);
        }
      }
      for(const gName of affectedGroups){
        const meta=groupCountEls.get(gName);
        if(meta){
          const total=meta.list.reduce((a,p)=>a+(hours.get(p.id)||0),0);
          meta.el.textContent=`${plural(meta.list.length,'person','people')}${withHours?` · ${Math.round(total)} h`:''}`;
        }
      }
      key.syncFrom(grid);
      if(savedFocus){
        const nextRow=rowByPerson.get(savedFocus.pid)?.[0]?.row;
        if(nextRow){
          let target:HTMLElement|null=null;
          if(savedFocus.inName)target=nextRow.querySelector<HTMLElement>('.pg-name [tabindex],.pg-name button,.pg-name');
          else if(savedFocus.day){
            const cell=nextRow.querySelector<HTMLElement>(`.pg-cell[data-day="${CSS.escape(savedFocus.day)}"]`);
            if(cell){
              if(savedFocus.session)target=cell.querySelector<HTMLElement>(`button.pg-chip[data-session="${CSS.escape(savedFocus.session)}"]`);
              if(!target&&savedFocus.isMore)target=cell.querySelector<HTMLElement>('.pg-more');
              if(!target)target=cell.querySelector<HTMLElement>('button.pg-chip,.pg-more');
            }
          }
          (target||nextRow.querySelector<HTMLElement>('.pg-name [tabindex],.pg-name'))?.focus({preventScroll:true});
        }
      }
      return {patched:patchedNodes.length,fallback:false,nodes:patchedNodes};
    });
  }
  redrawPeople=()=>{if(root.isConnected)draw();};
  draw();
  return root;
}
