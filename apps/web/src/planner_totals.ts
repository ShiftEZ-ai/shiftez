import {PLANNER_TOTAL_MEASURES,type PlannerTotal,type TimeOfDay} from './generated.js';
import {dayRange,labelOf,toLocal,type Choice} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import {addDays,isWeekend} from './planner_logic.js';
import {timeOfDayAt} from './times_of_day.js';
import type {QuotaRow,ScopeTree} from './quotas.js';
import type {Row} from './types.js';

/** People › Totals (PlannerViewSettings.totals): the view's own list in its order, or Hours alone. */
export const totalsOf=(saved:readonly PlannerTotal[]|null|undefined):PlannerTotal[]=>
  saved?.length?saved.map(t=>({key:t.key,on:t.on!==false})):[{key:'hours',on:true}];
/** What a total can count: the department's times of day and the duty types. */
export interface TotalSource{times:readonly TimeOfDay[];types:readonly Row[]}
const MEASURES=PLANNER_TOTAL_MEASURES as Record<string,string>;
/** A total's column name; '' when its time of day or duty type no longer exists (kept in the view, not drawn). */
export function totalName(key:string,src:TotalSource):string{
  if(MEASURES[key])return MEASURES[key];
  if(key.startsWith('time:'))return src.times.find(t=>t.code===key.slice(5))?.name||'';
  const type=key.startsWith('type:')?src.types.find(t=>t.id===key.slice(5)):undefined;
  return type?labelOf(type):'';}
/** The group a total is added from (Add total). */
export const totalKind=(key:string)=>MEASURES[key]?'Measures':key.startsWith('time:')?'Times of day':'Duty types';
export const totalChoices=(src:TotalSource):Choice[]=>[...Object.keys(MEASURES),...src.times.map(t=>'time:'+t.code),...src.types.map(t=>'type:'+t.id)]
  .map(value=>({value,label:totalName(value,src),group:totalKind(value)}));

/** A person's count of one total over their duties in the view (cancelled sessions never count). */
export function totalCount(key:string,duties:readonly {shift:Row;p:Row}[],zone:string,times:readonly TimeOfDay[]):number{
  const live=duties.filter(x=>!x.shift.cancelled);
  if(key==='hours')return live.reduce((a,x)=>a+(Date.parse(x.p.end)-Date.parse(x.p.start))/3600000,0);
  if(key==='session_units')return live.reduce((a,x)=>{
    const def=x.shift.type_snapshot?.definition as Row|undefined;
    const base=typeof def?.session_units==='number'?def.session_units:1;
    if(def?.session_unit_basis==='proportional'){
      const shiftMs=Date.parse(x.shift.end)-Date.parse(x.shift.start);
      if(shiftMs<=0)return a;
      const segs=Array.isArray(x.p.segments)&&x.p.segments.length?x.p.segments as {start:string;end:string}[]:[{start:String(x.p.start),end:String(x.p.end)}];
      const presentMs=segs.reduce((m,g)=>m+Math.max(0,Date.parse(g.end)-Date.parse(g.start)),0);
      return a+base*(presentMs/shiftMs);
    }
    return a+base;
  },0);
  if(key==='weekend_days')return new Set(live.map(x=>toLocal(x.shift.start,zone).slice(0,10)).filter(isWeekend)).size;
  if(key.startsWith('time:'))return live.filter(x=>timeOfDayAt(times,toLocal(x.shift.start,zone).slice(11,16)).code===key.slice(5)).length;
  if(key.startsWith('type:'))return live.filter(x=>x.shift.assignment_type_id===key.slice(5)).length;
  return live.length;}

const HOURS=new Set(['reserved_hours','scheduled_hours']);
/** The total a quota row measures: Hours, Session units, Duties, or one duty type's duties ('' for any other quota). */
export const quotaMeasure=(r:QuotaRow)=>{const ids=r.assignment_type_ids||[];
  return HOURS.has(r.metric)&&!ids.length?'hours'
    :r.metric==='session_units'&&!ids.length?'session_units'
    :r.metric!=='duties'?'':!ids.length?'duties':ids.length===1?'type:'+ids[0]:'';};
/** The ids of the lines that take a person's days from this one, as the server names them on the row (conditions.py
 *  OUTRANKED: "rule:line#strength", OWN_LINE). ANY: whatever other line of the rule has a row for the person. A row
 *  without its conditions says no names (a person's own reading leaves some out). */
const ANY='*';
const takenBy=(t:ScopeTree|null|undefined):string[]=>!t?[]:t.conditions?t.conditions.flatMap(takenBy)
  :t.field==='outranked_by'?(t.values||[]).map(v=>String(v).split('#')[0].split(':').at(-1)!):t.field==='own_line_of'?[ANY]:[];
/** What a total is set against. No `row`: two lines of one rule share the period (a person's own line begins or ends
 *  inside it), so no one number stands against the whole count; `over`: the check says one of them is broken. */
export interface QuotaMatch{row?:QuotaRow;period:string;over?:boolean}
/** Prefer the view's own quota, then the whole rota's if it contains the view. Within either window prefer a
 *  maximum or target to a minimum. Keep the server's count paired with its amount, even for scoped quotas. A broken
 *  number of a shared period comes before any other, so that it is never hidden. */
export function indexQuotas(rows:readonly QuotaRow[],days:readonly string[],rota:Row){
  const byPerson=new Map<string,Map<string,QuotaMatch&{rank:number}>>();
  const lookup=(pid:string,key:string):QuotaMatch|undefined=>byPerson.get(pid)?.get(key);
  if(!days.length)return lookup;
  const first=days[0],until=addDays(days[days.length-1],1);
  const inside=rota.starts_on<=first&&until<=rota.ends_on;
  let rotaPeriod='',lines:Map<string,QuotaRow[]>|undefined;const known=new Set<unknown>();
  const inPart=(r:QuotaRow,row:QuotaRow)=>r.starts_on<row.ends_on&&row.starts_on<r.ends_on&&(r.starts_on!==row.starts_on||r.ends_on!==row.ends_on);
  /** The rows of the lines that hold for this person on a part of this row's period. A line changed for this rota has an
   *  id of its own there, that no row says: the rota says which lines those are. */
  const others=(row:QuotaRow):QuotaRow[]=>{
    const by=row.scope?takenBy(row.scope.conditions):[ANY];if(!by.length)return [];
    if(!lines){lines=new Map();for(const r of rows){known.add(r.line_id);const k=r.person_id+'|'+r.policy_id,l=lines.get(k);if(l)l.push(r);else lines.set(k,[r]);}}
    const changed=by.every(id=>id===ANY||known.has(id))?[]:((rota.rule_adjustments||[]) as Row[]).filter(a=>a.policy_id===row.policy_id).map(a=>a.line_id);
    const named=(r:QuotaRow)=>by.includes(ANY)||by.includes(String(r.line_id))||changed.includes(r.line_id)&&row.starts_on<=r.starts_on&&r.ends_on<=row.ends_on;
    return lines.get(row.person_id+'|'+row.policy_id)!.filter(r=>r.line!==row.line&&r.comparison===row.comparison&&r.metric===row.metric&&inPart(r,row)&&named(r));
  };
  for(const row of rows){
    const exact=row.starts_on===first&&row.ends_on===until;
    if(!exact&&!(inside&&row.starts_on===rota.starts_on&&row.ends_on===rota.ends_on))continue;
    const key=quotaMeasure(row);if(!key)continue;
    const parts=others(row),over=!!parts.length&&[row,...parts].some(r=>quotaOver(r));
    if(parts.length&&!over)continue;
    const rank=(exact?0:3)+(over?0:row.comparison==='minimum'?2:1);
    const pid=row.person_id;
    if(!byPerson.has(pid))byPerson.set(pid,new Map());
    const measures=byPerson.get(pid)!,previous=measures.get(key);
    if(previous&&previous.rank<=rank)continue;
    const period=exact?'':(rotaPeriod||=dayRange(row.starts_on,lastIncludedDate(row.ends_on)));
    measures.set(key,over?{period,over,rank}:{row,period,rank});
  }
  return lookup;
}
/** What a limit counts on top of the duties shown: work outside this department, or the edges of any N days (quotas.py). */
export const beyond=(r:QuotaRow|undefined)=>r?.in_department===undefined?0:Math.round((r.actual-r.in_department)*100)/100;
/** Over the quota's maximum or target, as the server's check says. `n`: a count the server has not checked (the live
 *  auto-schedule view's hours as duties move), judged as its check would (quotas.py: above the amount by more than
 *  1e-9, so equal is not over); an excepted or unresolved quota keeps its status. */
export const quotaOver=(r:QuotaRow|undefined,n?:number)=>!!r&&(n===undefined||r.status==='excepted'||r.status==='unresolved'
  ?r.status==='above_maximum'||r.status==='above_target'
  :(r.comparison==='maximum'||r.comparison==='target')&&n+beyond(r)-r.amount>1e-9);
/** A total's cell words: "12 h", "12 / 40 h", "3", "3 / 4", and "40 +10 / 48 h" where the limit counts 10 more (`beyond`). */
export const totalText=(key:string,n:number,target?:number,more=0)=>
  `${key==='hours'?Math.round(n):Math.round(n*100)/100}${more?' +'+more:''}${target===undefined?'':' / '+target}${key==='hours'?' h':''}`;
/** A total's accessible name: "Hours: 13 h of 40 · over target" (`target`: the amount of the quota it shows against). */
export const totalLabel=(name:string,key:string,n:number,target?:number,over=false,period='',more=0)=>
  `${name}: ${totalText(key,n)}${more?` and ${totalText(key,more)} more that the limit counts`:''}${target===undefined?'':' of '+target}${period?' · rota quota ('+period+')':''}${over?' · over target':''}`;
