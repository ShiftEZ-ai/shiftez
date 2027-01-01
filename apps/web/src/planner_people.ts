import {type Legend,colourOf,bidi,tagChip,rankColour,legend,LEGEND_ORDER,el,icon,hoverCard,formatDate,formatTime,toLocal,labelOf,empty,button,plural,CAPABILITY,hostLegend,readFailed,overflowMore,note,departmentToday} from './dom.js';
import type {LiveHost} from './autoschedule_live.js';
import {describePerson,fullNameOf,distinctNames,paperLabels,withoutContact} from './person_label.js';
import {get,onSessionReset,sessionChanged} from './api.js';
import {ABSENCE_CODES,addDays,isClosed,isWeekend,findingsNow,outOfDate,checkWords} from './planner_logic.js';
import {attachMenu,coverOf,openPlaces,openAssignment,scheduleWidths,colourRule,type Band,type WeekHooks,markOpen,markWeekend,markToday,roving,showPairs,emptyRow,waitMark} from './planner_week.js';
import {dutyColour,weekView} from './week_state.js';
import {propertiesOf,sessionCode,itemParts,itemNodes,itemWords,itemHead,itemSaysWords,ITEM_DRAWS} from './schedule_item.js';
import {teamOf} from './planner_teams.js';
import {wishWords} from './wishes.js';
import type {Context} from './forms.js';
import type {Row,WorkspaceData} from './types.js';
import type {AvailabilityList,AvailabilityListItem,TimelineItem,TimelineResponse} from './generated.js';
import {scheduleLeave} from './schedule_data.js';
import {TERMS,dutyRole} from './terms.js';
import {tag,ruleSummary,addsToSelection,selectSession} from './planner_rules.js';
import {dayTitle} from './rota_rule_words.js';
import {leaveTypeName,causeText} from './findings.js';
import {issueMarker,issueLabel,issueList,findingIssue,openMarkerFrom,carryIssues,type Issue} from './issue_marker.js';
import {clashesOf,clashText} from './double_booking.js';
import {totalsOf,totalName,totalCount,indexQuotas,quotaOver,totalText,totalLabel} from './planner_totals.js';
import {loadButton,loadHead,personLoad,serviceLabels} from './person_load.js';
import {openDetails} from './details.js';
import {timesOfDay} from './times_of_day.js';
import {state} from './people_state.js';
export {PEOPLE_SORTS,PEOPLE_GROUPS,peopleView} from './people_state.js';

/** Whether the People search finds a person (`q` trimmed, lower case): their name, code or one of their tags. Print or
 *  export reads the same when it lists a People view's sessions as data. */
export const findsPerson=(p:Row,q:string,code:(p:Row)=>string)=>fullNameOf(p).toLowerCase().includes(q)||code(p).toLowerCase().includes(q)||((p.tags||[]) as string[]).some(t=>t.toLowerCase().includes(q));
/** Whom a view shows of the people on a session, for a file made from it: those its search finds (`find`; '' where it searches
 *  sessions), less those `hides` tells of; null: everybody. */
export function whomShown(find:string,people:readonly Row[],code:(p:Row)=>string,hides:((s:Row,p:Row)=>boolean)|null):((s:Row,p:Row)=>boolean)|null{
  const q=find.trim().toLowerCase(),found=q?new Set(people.filter(p=>findsPerson(p,q,code)).map(p=>String(p.id))):null;
  return found||hides?(s,p)=>(!found||found.has(String(p.person_id)))&&!hides?.(s,p):null;}
/** A person's first two tags. A tag chip's words are its whole meaning (its hue only repeats the tag): no key entry of its own. */
export const tagChips=(p:Row)=>((p.tags||[]) as string[]).slice(0,2).map(t=>{const c=tagChip(t);c.dataset.lgSelf='';return c;});
/** Each person's must-fix findings on a session, by "person:session". */
export function dutyIssues(w:WorkspaceData['workspace']):Map<string,Row[]>{
  const out=new Map<string,Row[]>();for(const f of findingsNow(w))if(f.person_id&&f.shift_id&&f.severity==='error'){const k=f.person_id+':'+f.shift_id;out.set(k,[...(out.get(k)||[]),f]);}
  return out;}
/** Somebody away on their own duty (leave, another rotation, a reported absence), which the server sends with the session:
 *  said without waiting for a check, unless the check has said it already. */
export function awayProblems(found:ReadonlyMap<string,Row[]>|null,s:Row,person:string):Issue[]{
  if(isClosed(s)||found?.get(person+':'+s.id)?.some(f=>ABSENCE_CODES.includes(String(f.code))))return [];
  const at={severity:'error' as const,shift:String(s.id)},sent=clashesOf(s,person,true).filter(c=>ABSENCE_CODES.includes(String(c.code))),said=new Set(sent.map(c=>c.person_id));
  return [...sent.map(c=>({...at,code:c.code,words:clashText(c)})),
    ...((s.absence_reports||[]) as Row[]).filter(r=>(person?r.person_id===person:(s.participants as Row[]).some(p=>p.person_id===r.person_id))&&!said.has(r.person_id)).map(()=>({...at,code:'UNAVAILABLE',words:'Reported absent'}))];}
/** What is wrong with one person's duty: the check's must fixes, and an absence or a double booking the rota holds that the check has not said. */
export function dutyProblems(found:ReadonlyMap<string,Row[]>|null,s:Row,person:string):Issue[]{
  const mine=found?.get(person+':'+s.id)||[],clash=mine.some(f=>f.code==='TIME_OVERLAP')?undefined:clashesOf(s,person)[0];
  return [...mine.map(f=>findingIssue(f)),...awayProblems(found,s,person),...(clash?[{severity:'error' as const,code:'TIME_OVERLAP',words:clashText(clash),shift:String(s.id)}]:[])];}
/** A trainee's recorded supervisor on the same session (never rank or team lead): their id, or ''. */
export const supervisorOn=(s:Row,p:Row):string=>dutyRole(p)==='trainee'&&p.supervisor_person_id&&(s.participants as Row[]).some(x=>x.person_id===p.supervisor_person_id)?String(p.supervisor_person_id):'';
let redrawPeople:(()=>void)|null=null;
/** Redraw the open People view after its find, group or sort changed (no reload). */
export function refreshPeople(){redrawPeople?.();}
// Rotations and protected time: one read per account, days in view and department input and availability revisions (a
// saved rotation or protected time bumps one), kept across redraws of the same days.
let rotationCache:{key:string;read:Promise<Map<string,TimelineItem[]>>}|null=null;
onSessionReset(()=>{rotationCache=null;});

// Wishes to work (on duty, a wanted duty) and wishes for time off (a day off, a duty to avoid) are marked apart.
const WISH_TONE=(kind:string)=>['prefer_on','prefer_shift_type'].includes(kind)?'on':'off';
/** Bands over several days of one row, drawn by the open look (planner_week.ts TableLook): a run of days that say the same is one band, put on
 *  its first day once the row is whole. `onDuty`: whether it also covers the days with a duty, above it, as a rotation does where a row may grow. */
function bandsOver(days:string[]){
  type Day={cell:HTMLElement;day:string;same:string;band:Omit<Band,'days'>;onDuty:boolean};
  let due:Day[]=[];
  const run=()=>{const draw=weekView.look?.table?.band,rows=new Map<Element,Map<string,Day[]>>();const list=due;due=[];if(!draw)return;
    for(const x of list){const row=x.cell.parentElement;if(!row||!x.onDuty&&x.cell.querySelector(':scope>:is(.pg-chip,.pg-more,.wg-duty)'))continue;
      if(x.onDuty)row.classList.add('lanes');
      const of=rows.get(row)||new Map<string,Day[]>();rows.set(row,of);of.set(x.same,[...(of.get(x.same)||[]),x]);}
    for(const of of rows.values())for(const all of of.values()){all.sort((a,b)=>a.day.localeCompare(b.day));
      for(let i=0;i<all.length;){let n=1;while(i+n<all.length&&days.indexOf(all[i+n].day)===days.indexOf(all[i].day)+n)n++;all[i].cell.append(draw({...all[i].band,days:n}));i+=n;}}};
  return (x:Day)=>{if(!weekView.look?.table||weekView.forPrint)return;if(!due.length)queueMicrotask(run);due.push(x);};
}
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
  const cells:{cell:HTMLElement;pid:string;day:string}[]=[];
  // The day's leave: a blocking entry first; leave whose type does not block duties is shown apart, never as blocking.
  const awayOn=(away:DatedLeave[],d:string)=>{const on=away.filter(a=>a.first<=d&&d<=a.last);
    return (on.find(a=>a.row.counts_as_unavailable)||on[0])?.row;};
  // Its type shows as far as the department's leave setting allows (findings.ts leaveTypeName).
  const over=bandsOver(days);
  const markLeave=(cell:HTMLElement,a:Row,day:string)=>{
    const block=a.counts_as_unavailable!==false,name=leaveTypeName(a);
    const words=block?'On leave or away'+(name?' · '+name:''):`${name||'Leave'} · does not block duties`;
    cell.classList.add(block?'leave':'leave-soft');cell.setAttribute('data-tip',words);
    over({cell,day,same:String(a.id),band:{kind:block?'leave':'leave-soft',words:'Away'+(name?' · '+name:''),hue:''},onDuty:false});
    // A rotation is named only on a day with no leave (rotationLayer).
    const rot=cell.querySelector(':scope>.pg-rot');if(rot){const said=cell.getAttribute('aria-label');if(said)cell.setAttribute('aria-label',said.replace(' · '+rot.getAttribute('aria-label'),''));rot.remove();}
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
    for(const row of r.availability){if(row.retracted||drawn?.has(row.id))continue;
      let away=leaveOf.get(row.person_id);if(!away)leaveOf.set(row.person_id,away=[]);
      away.push({row,first:toLocal(row.start,zone).slice(0,10),last:toLocal(new Date(Date.parse(row.end)-1).toISOString(),zone).slice(0,10)});}
    if(r.availability_partial)status.replaceChildren(note(TERMS.leaveIncomplete,'warning'));
    for(const {cell,pid,day} of cells){const away=leaveOf.get(pid),a=away&&awayOn(away,day);if(a)markLeave(cell,a,day);}};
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
  const wishesOf=new Map<string,Row[]>();for(const x of on?data.wishes||[]:[])wishesOf.set(x.person_id,[...(wishesOf.get(x.person_id)||[]),x]);
  return {
    /** Where incomplete or failed leave reads are said, beside the grid. */
    status,
    clear:()=>{cells.length=0;},
    /** A staff wish on this day: a small corner mark (kept by auto-schedule when it can; hover for what was asked). */
    wish(cell:HTMLElement,pid:string,d:string){
      const wished=(wishesOf.get(pid)||[]).filter(x=>x.first_day<=d&&d<=x.last_day);if(!wished.length)return;
      const text='Wish: '+wished.map(x=>wishWords(x,ctx.catalogues.assignment_types||[])).join('; ');
      const mark=el('span',{class:'pg-wish '+wished[0].kind,role:'img','aria-label':text,'data-tip':text});
      // One corner mark stands for every wish of the day: stamped as each tone's entry.
      for(const x of wished)key.mark(mark,'wish:'+WISH_TONE(x.kind),el('span',{class:'pg-wish-key '+x.kind,'aria-hidden':'true'}),WISH_TONE(x.kind)==='on'?'Wish to work':'Wish for time off',1);
      cell.append(mark);},
    /** The same person and day can appear in several expanded groups. */
    leave(cell:HTMLElement,pid:string,day:string){if(!on)return;cells.push({cell,pid,day});
      const away=leaveOf.get(pid),a=away&&awayOn(away,day);if(a)markLeave(cell,a,day);},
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
/** Rotations and protected time of every person the reader may see (the server's pages hold up to 200), by person. */
export const timelineItems=(start:string,end:string,offset=0,into=new Map<string,TimelineItem[]>()):Promise<Map<string,TimelineItem[]>>=>get<TimelineResponse>(`/api/timeline?start=${start}&end=${end}&layers=rotation,protected_time&limit=200&offset=${offset}`)
  .then(r=>{for(const p of r.people)into.set(p.id,p.items);return r.has_more&&r.people.length?timelineItems(start,end,offset+r.people.length,into):into;});
export function rotationLayer(ctx:Context,key:Legend,days:string[],on:boolean){
  // The person timeline answers staff (themselves) and team readers; another role draws no rotations.
  const mayRead=on&&!!days.length&&ctx.permits(CAPABILITY.STAFF,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER,CAPABILITY.ADMIN,CAPABILITY.AUDITOR,CAPABILITY.PROGRAMME_LEAD);
  const o=ctx.me.organisation,start=days[0],end=mayRead?addDays(days.at(-1)!,1):'';
  const cacheKey=`${ctx.me.identity_id}|${start}|${end}|${o.input_revision}|${o.availability_revision}`;
  const cells:[HTMLElement,string,string,boolean][]=[];
  let items:Map<string,TimelineItem[]>|null=null;
  // The new look draws a rotation as one band over its days; every free day still says it to a screen reader.
  const over=bandsOver(days);
  const types=new Map((ctx.catalogues.rotation_types||[]).map(r=>[String(r.id),r]));
  const covers=(x:TimelineItem,d:string)=>x.starts_on<=d&&(!x.ends_on||d<x.ends_on);
  const ptKey=()=>el('span',{class:'pg-pt','aria-hidden':'true'},'PT');
  // A cell with a name of its own (the grid of codes) says it there: that name replaces what the cell holds.
  const say=(cell:HTMLElement,words:string)=>{const l=cell.getAttribute('aria-label');if(l)cell.setAttribute('aria-label',l+' · '+words);};
  const mark=(cell:HTMLElement,pid:string,d:string,oneLine:boolean)=>{
    const mine=(items?.get(pid)||[]).filter(x=>covers(x,d));
    const r=mine.find(x=>x.kind==='rotation');
    let rot:HTMLElement|null=null;
    const type=r&&types.get(String(r.details?.rotation_type_id)),hue=r&&weekView.look?.table&&!weekView.forPrint?colourOf(type,String(type?.id||r.label)):'';
    if(r&&hue)over({cell,day:d,same:r.id,band:{kind:'rot',words:r.label,hue},onDuty:!oneLine});
    if(r&&!cell.querySelector(':scope>.pg-chip')&&!cell.classList.contains('leave')&&!cell.classList.contains('leave-soft')){
      const short=String(type?.short_name||'')||r.label,words='Rotation · '+r.label;
      cell.prepend(rot=key.mark(el('span',{class:'pg-rot',role:'img','aria-label':words,'data-tip':words},short),'rot:'+short,el('span',{class:'pg-rot'+(hue?' duty-'+hue:''),'aria-hidden':'true'},short),short===r.label?'Rotation':words,2));
      say(cell,words);if(hue)rot.classList.add('said');}
    if(!mine.some(x=>x.kind==='protected_time'))return;
    const kept=mine.filter(x=>x.kind==='protected_time').map(x=>x.label).filter(x=>x&&x!=='Protected time');
    const words=['Protected time',...new Set(kept)].join(' · ');
    const pt=key.mark(el('span',{class:'pg-pt',role:'img','aria-label':words,'data-tip':words},'PT'),'pt',ptKey(),'Protected time',2);
    cell.append(pt);say(cell,words);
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
  // A failed read says so beside the grid with Retry; it is never cached. A session change or a page left stays silent.
  const status=el('div',{class:'pg-rot-status'});
  let landed:(ids:Set<string>)=>void=()=>{};
  const ptDrawn=new Promise<Set<string>>(r=>{landed=r;});
  const read=()=>{status.replaceChildren();
    if(rotationCache?.key!==cacheKey)rotationCache={key:cacheKey,read:timelineItems(start,end)};
    const held=rotationCache;
    void held.read.then(m=>{items=m;
      landed(new Set([...m.values()].flat().filter(x=>x.kind==='protected_time'&&x.source==='availability').map(x=>x.id)));for(const [cell,pid,d,one] of cells)mark(cell,pid,d,one);},
      e=>{landed(new Set());if(rotationCache===held)rotationCache=null;if(!sessionChanged(e))status.replaceChildren(readFailed('rotations',e,read,'rotations','Rotations and protected time may be missing.'));});};
  if(mayRead)read();else landed(new Set());
  return {status,ptDrawn,clear:()=>{cells.length=0;},
    /** This person's rotation and protected time on this day, now and when the read lands. */
    draw(cell:HTMLElement,pid:string,d:string,oneLine=false){if(!mayRead)return;cells.push([cell,pid,d,oneLine]);if(items)mark(cell,pid,d,oneLine);}};
}

/** Each person's breaches of their own rules (a quota, no one session), by their causes. */
export function personBreaches(w:WorkspaceData['workspace']):Map<string,string[]>{
  const out=new Map<string,string[]>();
  for(const f of findingsNow(w))if(f.person_id&&!f.shift_id&&f.cause){const t=causeText(f);out.set(f.person_id,[...new Set([...(out.get(f.person_id)||[]),t])]);}
  return out;}
export const breachTag=(key:Legend,list:string[])=>key.mark(el('span',{class:'pg-breach',role:'img','aria-label':'Rule breach: '+list.join('; '),'data-tip':list.join(' · ')},icon('alert'),'Breach'),
  'breach',el('span',{class:'pg-breach lg-mark','aria-hidden':'true'},icon('alert'),'Breach'),'Breach of their own rule (hover for the cause)');
/** People view: one row per person across the rota, grouped by rank, with leave, rule issues and the view's totals
 *  (Hours by default) against the person's quotas. */
export function peopleTimeline(ctx:Context,data:WorkspaceData,visible:Row[],hooks:Pick<WeekHooks,'name'|'code'|'details'|'view'|'menu'|'onShowAll'|'leaveReady'>,filtered:boolean,range?:string[]){
  const zone=ctx.me.organisation.timezone,w=data.workspace;
  const root=el('div',{class:'ppl'});
  // The view's range (one page of days); without one, the whole rota up to 62 days.
  const days:string[]=range?[...range]:[];if(!range)for(let d=String(w.starts_on).slice(0,10);d<String(w.ends_on).slice(0,10)&&days.length<62;d=addDays(d,1))days.push(d);
  // Each duty says what the view's properties say (the one item renderer); a grid cell starts from the code alone.
  const props=propertiesOf(weekView.props,'chip'),pairs=showPairs('chip');
  const today=departmentToday();
  const byPerson=new Map<string,{shift:Row;p:Row}[]>();
  for(const s of visible)for(const p of s.participants){if(weekView.look?.leaves?.(s as unknown as Row,p as unknown as Row))continue;if(!byPerson.has(p.person_id))byPerson.set(p.person_id,[]);byPerson.get(p.person_id)!.push({shift:s,p});}
  // A person's must-fix findings on a session, as the one issue item (issue_marker.ts; UIUX-AUDIT L5: no "!" chip of its own).
  const issues=dutyIssues(w);
  // A breach of the person's own rule (a quota) with its cause: said on their row in words, the cause on hover and in
  // the rules panel the row opens (findings.ts causeText).
  const breaches=personBreaches(w),breachMark=(list:string[])=>breachTag(key,list);
  // The view's totals after the days, in its order; one whose time of day or duty type is gone is not drawn.
  const src={times:timesOfDay(ctx.me.department),types:ctx.catalogues.assignment_types||[]};
  const totals=totalsOf(weekView.totals).filter(t=>t.on&&totalName(t.key,src)),withHours=totals.some(t=>t.key==='hours');
  const quotaOf=indexQuotas(w.validation?.quota_report?.rows||[],days,w);
  const current=(r:Row)=>(!r.starts_on||r.starts_on<=days.at(-1)!)&&(!r.ends_on||r.ends_on>days[0]);
  const roleRow=(pid:string)=>{const m=(ctx.catalogues.memberships||[]).find(r=>r.person_id===pid&&current(r));return m?(ctx.catalogues.categories||[]).find(c=>c.id===m.category_id):undefined;};
  const rankOf=(pid:string)=>roleRow(pid)?labelOf(roleRow(pid)):'No rank';
  // A rank group's band is its rank's one tint (C21), the same key entry as Colour by Rank (c:r:, colourRule); other groups are neutral.
  const groupRank=new Map<string,string>();
  // `only`: the sessions of one supervision team (Group by Supervision team counts each team's own duties).
  const hoursOf=(pid:string,only?:Set<string>)=>totalCount('hours',(byPerson.get(pid)||[]).filter(x=>!only||only.has(x.shift.id)),zone,src.times);
  // The key lists the duty codes and marks the drawn rows show (collapsed groups and search change it).
  const key=legend('Duty key'),colours=colourRule(ctx,days,key);
  const gridWrap=el('div',{class:'week-scroller',tabindex:0,'aria-label':'People timeline · scrollable'});
  root.append(gridWrap,key.root);

  // Leave and wishes (the Layers switch here): one helper with the codes/counts grid (leaveLayer). Protected time the
  // Rotations layer draws is its PT chip only, never leave shading.
  const placed=rotationLayer(ctx,key,days,state.rotations);
  const layer=leaveLayer(ctx,data,key,zone,days,state.leave,hooks,placed.ptDrawn);gridWrap.before(layer.status,placed.status);

  // Schedule: the days around the draft are the published layer (grey); an accent edge marks where the draft starts.
  const ctxCls=(d:string)=>data.context?((d<w.starts_on||d>=w.ends_on)?' sd-ctx':'')+(d===w.starts_on?' sd-edge':''):'';
  let drawSerial=0;
  // The group whose toggle was just pressed: its redrawn toggle takes the focus back (unless the person moved it).
  let refocus='';
  // Each session's local day, once per draw (it was worked out per person and day).
  const days0=new Map<Row,string>(),dayOf=(s:Row)=>{let d=days0.get(s);if(!d){d=toLocal(s.start,zone).slice(0,10);days0.set(s,d);}return d;};
  // The planner opens the person on that session in its one panel (REQ-PANEL); a published session around the draft
  // opens read-only, as the Week and Timeline grids do (one session panel, never a second card).
  const openDuty=(e:MouseEvent,shift:Row,p:Row)=>{if(!shift.context&&addsToSelection(e)){selectSession(shift);return;}if(!shift.context&&openAssignment(shift,p.id))return;(shift.context?hooks.view||hooks.details:hooks.details)(shift);};
  function draw(){
    const jobs:(()=>void)[]=[],rows:HTMLElement[]=[];
    let want:HTMLElement|null=null;
    const settle=()=>{if(!want?.isConnected)return;const a=document.activeElement;if(!a||a===document.body)want.focus({preventScroll:true});want=null;};
    const q=state.find.trim().toLowerCase();
    const serviceLabel=serviceLabels(()=>ctx.catalogues.services);
    // Everyone by id, once per draw: team heads and trainees' supervisors are named from it (not a scan per duty).
    const personById=new Map(ctx.catalogues.people.map(p=>[p.id,p]));
    let people=ctx.catalogues.people.filter(p=>byPerson.has(p.id)||(!filtered&&p.active!==false));
    if(q)people=people.filter(p=>findsPerson(p,q,hooks.code));
    weekView.rowPeople=people.map(p=>p.id);
    const leadOf=(shift:Row,p:Row)=>personById.get(supervisorOn(shift,p));
    // The view's names: only people whose labels clash among the rows shown expand (person_label.ts distinctNames); on
    // paper, among the supervisors its duties name too, so a supervisor reads the same on every duty and on their row.
    // A duty's supervisor line is their name only (the label without contact parts); clashes are read in that label for
    // the rows too, so the row and the line expand alike, and the row keeps the whole label.
    const leads=weekView.forPrint&&pairs?people.flatMap(x=>(byPerson.get(x.id)||[]).map(d=>leadOf(d.shift,d.p))):[];
    const nameFn=weekView.forPrint?paperLabels:distinctNames;
    const all=[...people,...leads],bare=withoutContact(),leadName=nameFn(all,bare);
    const hours=new Map(people.map(p=>[p.id,hoursOf(p.id)])),named=nameFn(all,undefined,leads.length?bare:undefined);
    // The new look sorts by any of its fields; today's by name or hours.
    const byView=weekView.look?.table?.people(id=>({hours:hours.get(id)||0,duties:(byPerson.get(id)||[]).length}),days[0]);
    people.sort((a,b)=>byView?byView(a.id,b.id):state.sort==='name'?fullNameOf(a).localeCompare(fullNameOf(b)):state.sort==='name-desc'?fullNameOf(b).localeCompare(fullNameOf(a)):state.sort==='hours-asc'?hours.get(a.id)!-hours.get(b.id)!:hours.get(b.id)!-hours.get(a.id)!);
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
    // The new look's team starts with its supervisor, then their trainees in the order chosen.
    if(weekView.look&&state.group==='team')for(const [k,list] of groups){const at=list.findIndex(p=>k==='team:'+p.id);if(at>0)list.unshift(...list.splice(at,1));}
    const nameOfGroup=(k:string)=>groupName.get(k)||k;
    // One team's sessions of a person (null: all of them, every grouping but Supervision team).
    const onlyIn=(k:string,pid:string)=>state.group==='team'?scoped.get(k+'|'+pid)||new Set<string>():null;
    layer.clear();placed.clear();key.clear();
    // Row height › Same for every row: one line per cell, a day's further duties behind "+n"; print always fits content.
    const uniform=weekView.sameRows&&!weekView.forPrint;
    // On screen the browser styles and lays out a person's row only near the view (app.css .far-rows).
    const grid=el('div',{class:'people-grid'+(uniform?' uniform':'')+(weekView.forPrint?'':' far-rows'),role:'grid','aria-label':'Duties by person and day'});grid.style.setProperty('--days',String(days.length));
    grid.style.setProperty('--totals',String(totals.length));grid.classList.toggle('no-totals',!totals.length);
    // The new look draws each total as its own bar and number (person_load.ts); paper and today's look keep the words.
    const dressed=!!weekView.look?.load&&!weekView.forPrint,largest=new Map<string,number>(),mostOf=(key:string)=>{let m=largest.get(key);if(m===undefined)largest.set(key,m=Math.max(0,...people.map(p=>key==='hours'?hours.get(p.id)||0:totalCount(key,byPerson.get(p.id)||[],zone,src.times))));return m;};
    const totalClass=(key:string)=>key==='hours'?'pg-hours':'pg-tot';
    // A chip is its duty type's code and hue, and Colour by's entry (dom.ts legend): one stamp for this grid's own chips and
    // the live auto-schedule view's (LiveHost.stamp; null: an open place), so a live chip is keyed like a drawn one.
    const stampChip=(n:Element,shift:Row,pid:string)=>{const code=weekView.colourBy==='type'?dutyColour(shift):'slate';
      key.mark(n,'t:'+shift.assignment_type_id,el('span',{class:`pg-chip duty-${code}`,'aria-hidden':'true'},sessionCode(ctx,shift)),shift.type_snapshot.name,weekView.colourBy==='type'?LEGEND_ORDER.colour:LEGEND_ORDER.colour+0.5);
      colours.codeMark(shift,n);return weekView.colourBy==='type'?code:colours.seenChip(shift,pid,n);};
    const openKey=(n:Element)=>markOpen(key,n,el('span',{class:'pg-chip pg-open lg-mark','aria-hidden':'true'},el('b',{},'+1')));
    const shiftOf=new Map(data.shifts.map(x=>[x.id,x]));
    const placeOf=new Map((ctx.catalogues.locations||[]).map(l=>[l.id,l]));  // each chip names its place (QA-127a)
    hostLegend(grid,key);  // the rule map's exception marks in this grid are this key's entries
    (grid as LiveHost).stamp=(n,s,p)=>{if(s===null){openKey(n);return;}const x=shiftOf.get(s);if(x)stampChip(n,x,p);};
    (grid as LiveHost).quotaOf=quotaOf;
    const redrawHours=new WeakMap<HTMLElement,(n:number)=>void>();if(dressed){(grid as LiveHost).hours=(cell,n)=>redrawHours.get(cell)?.(n);(grid as LiveHost).moved=pid=>{for(const f of unlisted.get(pid)||[])f();unlisted.delete(pid);};}
    const unlisted=new Map<string,(()=>void)[]>();
    grid.append(el('div',{class:'pg-row pg-head',role:'row'},el('div',{class:'pg-name',role:'columnheader'},plural(people.length,'person','people')),
      ...days.map(d=>{const we=isWeekend(d);return tag((n=>(we&&markWeekend(key,n),d===today&&markToday(key,n),n))(el('div',{class:'pg-day'+(we?' weekend':'')+(d===today?' today':'')+ctxCls(d),role:'columnheader','aria-label':formatDate(d,zone)},el('small',{},new Intl.DateTimeFormat('en-GB',{weekday:days.length>10?'narrow':'short',timeZone:'UTC'}).format(new Date(d+'T12:00:00Z'))),el('span',{},String(Number(d.slice(8)))))),{kind:'day',label:dayTitle(d),day:d,days:[d],shifts:visible.filter(s=>toLocal(s.start,zone).slice(0,10)===d).map(s=>s.id)},{pin:true});}),
      ...totals.map(t=>el('div',{class:totalClass(t.key),role:'columnheader'},dressed?loadHead([totalName(t.key,src)]):totalName(t.key,src)))));
    scheduleWidths(grid,{row:grid.querySelector<HTMLElement>(':scope>.pg-head>.pg-name'),col:grid.querySelector<HTMLElement>(':scope>.pg-head>.pg-day'),colKey:'date'});
    // Open places, a row under the dates: where a place filled by auto-schedule visibly comes from (dashed, as the
    // Week view's "+ 1 open place"). Only while some day has one.
    const cover=coverOf(data),old=outOfDate(data.workspace),open=new Map<string,number>();
    for(const s of visible)if(!s.context&&!s.cancelled){const n=openPlaces(cover.get(s.id));if(n)open.set(dayOf(s),(open.get(dayOf(s))||0)+n);}
    // A session with nobody on it has no row: it is shown where its open places are counted, else not at all.
    weekView.kept=visible.filter(s=>days.includes(dayOf(s))&&(s.participants.length||!s.cancelled&&openPlaces(cover.get(s.id)))).map(s=>String(s.id));
    if(open.size)grid.append(el('div',{class:'pg-row pg-open-row',role:'row'},el('div',{class:'pg-name',role:'rowheader'},el('strong',{class:'truncate'},'Open places')),
      ...days.map(d=>{const n=open.get(d)||0;return el('div',{class:'pg-cell'+ctxCls(d),role:'gridcell','data-day':d,...(n?{'aria-label':`${n} open place${n>1?'s':''}`}:{})},
        n?openKey(el('span',{class:'pg-chip pg-open','data-open':n,'aria-hidden':'true'},el('b',{},'+'+n))):'');}),...totals.map(t=>el('div',{class:totalClass(t.key),role:'gridcell'}))));
    if(!people.length)grid.append(emptyRow(empty(q?'No one matches':filtered?'Hidden by filters':'No people in this view',q?'Try another name, code or tag.':filtered?'People here do not match the filters or search.':'Nobody works these days.',filtered&&hooks.onShowAll?button('Show all',hooks.onShowAll,'secondary'):null,filtered?'filter':'people')));
    for(const [name,list] of [...groups.entries()].sort((a,b)=>nameOfGroup(a[0]).localeCompare(nameOfGroup(b[0])))){
      const scopeOf=(pid:string)=>onlyIn(name,pid),hoursIn=(pid:string)=>{const only=scopeOf(pid);return only?hoursOf(pid,only):hours.get(pid)!;};
      const shut=state.collapsed.has(name),total=list.reduce((a,p)=>a+hoursIn(p.id),0);
      if(state.group!=='none'){
        const rank=groupRank.get(name)||'',hue=rank?rankColour(rank):'';
        const t=el('button',{type:'button',class:'wk-toggle','aria-expanded':String(!shut)},icon(shut?'chevronRight':'chevronDown'),hue?el('span',{class:`wk-swatch duty-${hue}`,'aria-hidden':'true'}):null,el('strong',{class:'truncate'},bidi(nameOfGroup(name))),el('span',{class:'wk-count'},`${plural(list.length,'person','people')}${withHours?` · ${Math.round(total)} h`:''}`));
        t.addEventListener('click',()=>{shut?state.collapsed.delete(name):state.collapsed.add(name);refocus=name;draw();});
        const head=el('div',{class:'pg-row pg-group',role:'row'},hue?key.mark(el('div',{class:`pg-group-head wk-group-head duty-${hue}`,role:'rowheader'},t),'c:r:'+rank,'duty-'+hue,nameOfGroup(name),weekView.colourBy==='role'?LEGEND_ORDER.colour:LEGEND_ORDER.colour+0.75):el('div',{class:'pg-group-head wk-group-head',role:'rowheader'},t));
        jobs.push(()=>{rows.push(head);if(refocus===name){refocus='';want=t;}});
        if(shut)continue;
      }
      for(const person of list)jobs.push(()=>{
        const only=scopeOf(person.id),mine=(byPerson.get(person.id)||[]).filter(x=>!only||only.has(x.shift.id));
        // A team's row counts that team's duties only, so the person's whole-rota quotas are not set against it.
        const part=!!only&&only.size<(byPerson.get(person.id)||[]).length;
        // Colour by person: the dot is that hue's mark (Colour by person reads no session).
        const dot=weekView.colourBy==='person'?el('span',{class:'person-dot','aria-hidden':'true'}):null;dot?.classList.add('duty-'+colours.seenChip({} as Row,person.id,dot));
        const row=el('div',{class:'pg-row person-group'+(name.startsWith('team:')&&name!=='team:'+person.id?' pg-under':''),role:'row','data-row-person':person.id},attachMenu(tag(el('div',{class:'pg-name',role:'rowheader'},describePerson(el('strong',{class:'truncate'},dot,bidi(named(person))),person.id,fullNameOf(person)),
          el('small',{class:'truncate'},breaches.has(person.id)?breachMark(breaches.get(person.id)!):'',hooks.code(person)?bidi(hooks.code(person)):'',...tagChips(person))),{kind:'person',person:person.id,label:fullNameOf(person),sub:[rankOf(person.id),hooks.code(person)].join(' · '),days,shifts:mine.map(x=>x.shift.id)},{pin:true}),hooks.menu,{person_id:person.id,day:days[0]},'Actions for '+fullNameOf(person)));
        const onDay=new Map<string,typeof mine>();for(const x of mine){const d=dayOf(x.shift);onDay.set(d,[...(onDay.get(d)||[]),x]);}
        for(const d of days){
          const items=onDay.get(d)||[],more=uniform&&items.length>1;
          const cell=el('div',{class:'pg-cell'+ctxCls(d)+(more?' two':''),role:'gridcell','data-day':d});
          layer.wish(cell,person.id,d);
          for(const {shift,p} of more?items.slice(0,1):items){
            const problem=dutyProblems(issues,shift,person.id);
            // A trainee on the same session as their named supervisor is paired: with Supervision teams on, ↳ and the
            // supervisor's code (paper: their name, on a line of its own); its accessible name and card always say who.
            const trainee=dutyRole(p)==='trainee',lead=leadOf(shift,p);
            const parts=itemParts(ctx,shift,person.id,zone,props,{only:ITEM_DRAWS.chip}),words=itemWords(parts);
            if(itemSaysWords(parts))grid.classList.add('it-words');  // what is drawn decides, never the property alone
            const chip=el('button',{type:'button','data-session':shift.id,'data-person':person.id,class:`pg-chip${shift.cancelled?' cancelled':''}${shift.context?' sd-greychip':''}${trainee&&!lead?' alone':''}`,
              'aria-label':`${fullNameOf(person)} · ${shift.type_snapshot.name}${shift.cancelled?' · cancelled':''}${shift.locked&&!shift.context?' · locked':''}${parts.some(x=>x.key==='location')?'':' · '+labelOf(placeOf.get(shift.location_id))} · ${formatDate(shift.start,zone)} ${formatTime(p.start,zone)}–${formatTime(p.end,zone)}${lead?' · with '+fullNameOf(lead):trainee?' · without their supervisor':''}${words.length?' · '+words.join(' · '):''}${problem.length?' · '+issueLabel(problem):''}`},
              // The view's properties in its order and form (TL and OT as the key's tags by default); the head in bold.
              ...itemNodes(parts,key,x=>x===itemHead(parts)?'pg-chip-head':x.key==='time'?'pg-chip-time':'pg-chip-meta',{head:true}),...(lead&&pairs?[key.mark(el('span',{class:'pr'},'↳ ',bidi(weekView.forPrint?leadName(lead):hooks.code(lead))),'pair',el('span',{class:'vs-pair','aria-hidden':'true'},'↳'),'On the same session as their supervisor',1)]:[]));
            // The chip is the drawn mark of its code, its hue and each state it shows (dom.ts legend `mark`).
            chip.classList.add('duty-'+stampChip(chip,shift,person.id));
            // The shared issue marker (D78) at the chip's end, drawn inside it (the chip says the words); its key entry is
            // Must fix, and a click on the mark opens its popover.
            const mark=problem.length?issueMarker(problem,{title:fullNameOf(person),inside:true,key}):null;if(mark){chip.append(mark);openMarkerFrom(chip);}
            const waits=!shift.cancelled&&!shift.context&&old.has(String(shift.id));if(waits){chip.append(waitMark(data.workspace,key));chip.setAttribute('aria-label',chip.getAttribute('aria-label')+' · '+checkWords(data.workspace).toLowerCase());}
            if(shift.cancelled)key.mark(chip,'closed',el('span',{class:'pg-chip cancelled','aria-hidden':'true'},sessionCode(ctx,shift)),'Session closed',LEGEND_ORDER.state);
            if(shift.context)key.mark(chip,'ctx',el('span',{class:'pg-chip sd-greychip lg-mark','aria-hidden':'true'},sessionCode(ctx,shift)),'Published, read-only',LEGEND_ORDER.layer);
            if(trainee&&!lead)key.mark(chip,'alone',el('span',{class:'pg-chip alone','aria-hidden':'true'},'TR'),'Trainee without their supervisor',1);
            tag(chip,{kind:'assignment',person:person.id,shift:shift.id,day:d,label:fullNameOf(person),sub:shift.type_snapshot.name},{own:true});
            hoverCard(chip,()=>[el('div',{class:'hc-head'},el('span',{class:`hc-badge duty-${dutyColour(shift)}`},sessionCode(ctx,shift)),el('div',{},el('strong',{},shift.type_snapshot.name),el('small',{},`${formatDate(shift.start,zone)} · ${formatTime(p.start,zone)}–${formatTime(p.end,zone)} · ${labelOf(ctx.catalogues.locations.find(l=>l.id===shift.location_id))}${lead?' · with '+fullNameOf(lead):''}`))),
              problem.length?issueList(problem,{interactive:false}):waits?el('p',{},checkWords(data.workspace)):el('ul',{class:'hc-lines'},el('li',{class:'hc-line ok'},el('span',{class:'hc-icon'},'✓'),el('span',{},el('strong',{},'No broken rules for this person here')))),
              // One line per cell: the day's protected time, which a narrow cell shows only as the chip's PT corner.
              ...(cell.dataset.pt?[el('p',{class:'hc-pt'},cell.dataset.pt)]:[]),
              ...ruleSummary({kind:'assignment',person:person.id,shift:shift.id,day:d,label:fullNameOf(person)})],400);
            chip.addEventListener('click',e=>openDuty(e,shift,p));
            cell.append(chip);
          }
          // "+n" beside the first chip opens the day's duties, each one opening as its chip does (and the day's protected
          // time). A must-fix on a duty it holds is marked on it, so no conflict hides behind it. A narrow cell or a phone
          // folds the first chip into it (app.css): its code before "+n", and its must-fix too, so the day is one button;
          // its name says the first duty as the chip does.
          if(more){
            const m=overflowMore(items.length-1,['duty','duties'],{of:`for ${fullNameOf(person)} on ${formatDate(d,zone)}`,all:items.length,cls:'link-button pg-more',title:'Duties',
              list:()=>[...items.map(({shift,p})=>{const b=el('button',{type:'button',class:'link-button'},`${shift.type_snapshot.name} · ${formatTime(p.start,zone)}–${formatTime(p.end,zone)}${shift.cancelled?' · cancelled':''}${shift.locked&&!shift.context?' · locked':''}`);
                b.addEventListener('click',e=>openDuty(e,shift,p));return b;}),...(cell.dataset.pt?[el('span',{class:'pg-pop-pt'},cell.dataset.pt)]:[])]});
            const first=items[0].shift,chip=cell.querySelector(':scope>.pg-chip')!;
            const fold=el('span',{class:'pg-fold','aria-hidden':'true'},sessionCode(ctx,first));fold.classList.add('duty-'+stampChip(fold,first,person.id));
            const locked=items.slice(1).filter(({shift})=>shift.locked&&!shift.context).length;
            m.prepend(fold);m.setAttribute('aria-label',m.getAttribute('aria-label')+' · '+chip.getAttribute('aria-label')+(locked?locked>1?` · ${locked} locked`:' · locked':''));
            const own=dutyProblems(issues,first,person.id),held=items.slice(1).flatMap(({shift})=>dutyProblems(issues,shift,person.id));
            carryIssues(m,held,{title:fullNameOf(person),key,wait:items.slice(1).some(({shift})=>old.has(String(shift.id)))?{mark:waitMark(data.workspace,key),words:checkWords(data.workspace).toLowerCase()}:null});
            const rest=m.querySelector(':scope>.iss-mark');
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
          // over its maximum or target, the warning colour and an alert. Otherwise the view's count alone (with the alert
          // where a line of theirs that holds for a part of these days is broken).
          const match=part?undefined:quotaOf(person.id,t.key),q=match?.row,over=!!match?.over||quotaOver(q),name=totalName(t.key,src);
          const n=q?q.actual:t.key==='hours'?hoursIn(person.id):totalCount(t.key,mine,zone,src.times);
          const label=totalLabel(name,t.key,n,q?.amount,over,match?.period,match?.also);
          const bar=q?el('span',{class:'pg-bar'+(over?' over':''),'aria-hidden':'true'},el('span',{})):null;
          (bar?.firstChild as HTMLElement|undefined)?.style.setProperty('--fill',String(Math.min(1,n/Math.max(1e-9,q!.amount))));
          // data-*: the auto-schedule live view moves the hours as duties move (autoschedule_live.ts).
          const cell=el('div',{class:totalClass(t.key)+(over?' over':''),role:'gridcell','data-total':t.key,
            ...(t.key==='hours'?{'data-hours':n,'data-of':q?Math.max(1e-9,q.amount):'','data-target':q?q.amount:''}:{}),
            'aria-label':label,title:match?label:undefined},
            ...(dressed?[]:[over?icon('alert'):null,q&&match?.period?el('small',{},'Rota quota '):null,
            el('span',{},mine.length||q?totalText(t.key,n,q?.amount):'—'),bar]));
          const counted=(now:number,drawn:number,moved=false)=>{const x=personLoad(t.key,now,mine,{zone,src,serviceLabel,match,drawn,moved});cell.classList.toggle('over',x.over);return loadButton(x,mostOf(t.key),fullNameOf(person),()=>openDetails({kind:'person',id:person.id}));};
          if(dressed){const own=q?(t.key==='hours'?hoursIn(person.id):totalCount(t.key,mine,zone,src.times)):n;cell.removeAttribute('title');cell.removeAttribute('aria-label');cell.append(counted(own,own));
            unlisted.set(person.id,[...(unlisted.get(person.id)||[]),()=>cell.replaceChildren(counted(t.key==='hours'?Number(cell.dataset.hours)-n+own:own,own,true))]);
            if(t.key==='hours')redrawHours.set(cell,now=>cell.replaceChildren(counted(now-n+own,own,true)));}
          if(over)key.mark(cell,'over',el('span',{class:'pg-tot-key','aria-hidden':'true'},icon('alert'),el('span',{class:'pg-bar over lg-bar'},el('span',{}))),'Over target');
          row.append(cell);
        }
        // The room the row takes until it is drawn: its name's lines (tags and a breach wrap to a second), else its fullest day.
        const most=uniform?1:Math.max(1,...[...onDay.values()].map(x=>x.length));
        row.style.setProperty('--row-h',Math.max((person.tags||[]).length||breaches.has(person.id)?45:34,most*24+5)+'px');
        rows.push(row);
      });
    }
    // The first rows draw at once; the rest are built in small batches, so a department-size grid never blocks input
    // for long (one 150-person draw was a ~220 ms task), and go in together: the grid is laid out twice, not once a batch.
    // Paper and CSV copy the grid right after it is drawn: every row at once.
    const step=weekView.forPrint?jobs.length:40,serial=++drawSerial;
    const batch=(from:number)=>{if(serial!==drawSerial)return;for(const job of jobs.slice(from,from+step))job();
      const last=from+step>=jobs.length;if(!from||last){grid.append(...rows.splice(0));settle();}if(!last)setTimeout(()=>batch(from+step));};
    batch(0);
    gridWrap.replaceChildren(grid);roving(grid,gridWrap);settle();
  }
  redrawPeople=()=>{if(root.isConnected)draw();};
  draw();
  return root;
}
