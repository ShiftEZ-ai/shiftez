import {CONDITION_FIELD_DEFINITIONS,PLANNER_TOTAL_MEASURES,type PlannerTotal,type TimeOfDay} from './generated.js';
import {dayRange,labelOf,toLocal,type Choice} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import {addDays,isWeekend} from './planner_logic.js';
import {timeOfDayAt} from './times_of_day.js';
import {participantSessionUnits} from './schedule_data.js';
import {alsoOver} from './findings.js';
import {targetNote} from './load_bar.js';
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
    return a+participantSessionUnits(x.shift,x.p);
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
 *  inside it) and the broken one counts a part of it, so no number stands against the whole count; `over`: broken. `also`:
 *  the rule's higher numbers for the same count, which a total can break as well. */
export interface QuotaMatch{row?:QuotaRow;period:string;over?:boolean;also?:readonly number[]}
/** Prefer the view's own quota, then the whole rota's if it contains the view. Within either window prefer a
 *  maximum or target to a minimum. Keep the server's count paired with its amount, even for scoped quotas. A broken
 *  number comes before any other, so that it is never hidden; of one rule's maximums, see `stricter`. */
export function indexQuotas(rows:readonly QuotaRow[],days:readonly string[],rota:Row){
  const byPerson=new Map<string,Map<string,QuotaMatch&{rank:number}>>();
  const lookup=(pid:string,key:string):QuotaMatch|undefined=>byPerson.get(pid)?.get(key);
  if(!days.length)return lookup;
  const first=days[0],until=addDays(days[days.length-1],1);
  const inside=rota.starts_on<=first&&until<=rota.ends_on;
  let rotaPeriod='',lines:Map<string,QuotaRow[]>|undefined;const known=new Set<unknown>();
  const inPart=(r:QuotaRow,row:QuotaRow)=>r.starts_on<row.ends_on&&row.starts_on<r.ends_on&&(r.starts_on!==row.starts_on||r.ends_on!==row.ends_on);
  /** The person's rows of one rule. */
  const ofRule=(row:QuotaRow):QuotaRow[]=>{
    if(!lines){lines=new Map();for(const r of rows){known.add(r.line_id);const k=r.person_id+'|'+r.policy_id,l=lines.get(k);if(l)l.push(r);else lines.set(k,[r]);}}
    return lines.get(row.person_id+'|'+row.policy_id)||[];};
  /** The rows of the lines that hold for this person on a part of this row's period. A line changed for this rota has an
   *  id of its own there, that no row says: the rota says which lines those are. */
  const others=(row:QuotaRow):QuotaRow[]=>{
    const by=row.scope?takenBy(row.scope.conditions):[ANY];if(!by.length)return [];
    const mine=ofRule(row),changed=by.every(id=>id===ANY||known.has(id))?[]:((rota.rule_adjustments||[]) as Row[]).filter(a=>a.policy_id===row.policy_id).map(a=>a.line_id);
    const named=(r:QuotaRow)=>by.includes(ANY)||by.includes(String(r.line_id))||changed.includes(r.line_id)&&row.starts_on<=r.starts_on&&r.ends_on<=row.ends_on;
    return mine.filter(r=>r.line!==row.line&&r.comparison===row.comparison&&r.metric===row.metric&&inPart(r,row)&&named(r));
  };
  for(const row of rows){
    const exact=row.starts_on===first&&row.ends_on===until;
    const part=!exact&&first<=row.starts_on&&row.starts_on<row.ends_on&&row.ends_on<=until&&quotaOver(row);
    if(!exact&&!part&&!(inside&&row.starts_on===rota.starts_on&&row.ends_on===rota.ends_on))continue;
    const key=quotaMeasure(row);if(!key)continue;
    const parts=part?[]:others(row),over=part||!!parts.length&&[row,...parts].some(r=>quotaOver(r));
    if(parts.length&&!over)continue;
    const rank=(exact||part?0:3)+(over||quotaOver(row)?0:row.comparison==='minimum'?2:1);
    const pid=row.person_id;
    if(!byPerson.has(pid))byPerson.set(pid,new Map());
    const measures=byPerson.get(pid)!,previous=measures.get(key);
    if(previous&&(previous.rank<rank||previous.rank===rank&&(over||!previous.row||!stricter(row,previous.row))))continue;
    const period=exact||part?'':(rotaPeriod||=dayRange(row.starts_on,lastIncludedDate(row.ends_on)));
    measures.set(key,over?{period,over,rank}:{row,period,rank});
  }
  /** A split without a breach leaves the total free for another rule. */
  const finish=(m:QuotaMatch,key:string)=>{
    const row=m.row;if(!row||row.comparison==='minimum')return true;
    const beside=ofRule(row).filter(r=>r.comparison===row.comparison&&quotaMeasure(r)===key&&r.starts_on===row.starts_on&&r.ends_on===row.ends_on);
    // Everybody's number counts only its own days where a person's own begins or ends inside the period.
    const ownLine=Array.isArray(row.scope?.person_ids)&&row.scope.person_ids.length>0;
    const ownLines=beside.filter(r=>Array.isArray(r.scope?.person_ids)&&r.scope.person_ids.length>0);
    const distinctOwnLines=new Set(ownLines.map(r=>r.line_id)).size>1;
    const split=ownLine&&distinctOwnLines&&ownLines.some(r=>
      r.amount<row.amount&&!same(r,row) || row.actual===0&&r.amount!==row.amount);
    const brokenPart=quotaOver(row)&&beside.some(r=>!same(r,row)&&(r.actual>row.actual||r.actual===0&&ownLine&&Array.isArray(r.scope?.person_ids)&&r.scope.person_ids.length>0));
    if(split||brokenPart){
      if(!quotaOver(row))return false;
      delete m.row;m.over=true;
    }else m.also=[...new Set(beside.filter(r=>r.amount>row.amount&&same(r,row)&&!settled(r)).map(r=>r.amount))].sort((a,b)=>a-b);
    return true;
  };
  const pending=new Map<QuotaMatch,Map<string,QuotaRow>>();
  for(const measures of byPerson.values())for(const [key,m] of measures){
    if(!finish(m,key))pending.set(m,new Map());
  }
  // A rule's maximum can split while its target or minimum covers the week. Try each comparison in report order.
  if(pending.size)for(const row of rows){
    if(row.starts_on!==first||row.ends_on!==until||quotaOver(row))continue;
    const m=lookup(row.person_id,quotaMeasure(row));
    if(!m?.row||sameComparison(row,m.row))continue;
    const choices=pending.get(m);
    if(!choices||others(row).length)continue;
    const key=row.policy_id+'|'+row.comparison,previous=choices.get(key);
    // Keep the first fallback on ties, but never take a part's count ahead of the whole one.
    if(!previous||!same(row,previous)&&stricter(row,previous))choices.set(key,row);
  }
  for(const [m,choices] of pending){
    const original=m.row!,key=quotaMeasure(original);
    let found=false;
    for(const row of choices.values()){
      m.row=row;
      if(finish(m,key)){found=true;break;}
    }
    if(!found)byPerson.get(original.person_id)!.delete(key);
  }
  return lookup;
}
/** What a scope asks of a person (and which of a rule's lines holds for them), never of a duty. */
const OF_PERSON=new Set<string>([...CONDITION_FIELD_DEFINITIONS.filter(f=>!f.session).map(f=>f.key),'tags','outranked_by','own_line_of']);
const ofPerson=(t:ScopeTree|null|undefined):boolean=>!t||(t.conditions?t.conditions.every(ofPerson):!!t.field&&OF_PERSON.has(t.field));
const unset=(v:unknown)=>v===null||v===undefined||v===false||Array.isArray(v)&&!v.length;
/** A scope written out as the whole week, all day long, is no limit. */
const wholeWeek=(k:string,v:unknown)=>k==='weekdays'?Array.isArray(v)&&new Set(v).size===7:k==='start_time'?v==='00:00':k==='end_time'&&v==='24:00';
/** Whether a quota counts every duty of whoever it is for. One of some duties (a clinic's, a weekday's, overtime alone or all but it) is never set against all of
 *  them; anything not known to be of the person alone counts as such a limit. */
export const countsEvery=(r:QuotaRow)=>r.overtime==='include'&&unset(r.assignment_type_ids)&&unset(r.participation)
  &&Object.entries(r.scope||{}).every(([k,v])=>k==='conditions'?ofPerson(v as ScopeTree|null):unset(v)||wholeWeek(k,v)||OF_PERSON.has(k)||OF_PERSON.has(k+'s'));
/** A target as the exported page has it: the check's own pair, what lowered it, and whether it is of some duties only. */
export const pageTarget=(person_id:string,row:QuotaRow,period:string)=>({person_id,have:row.actual,amount:row.amount,period,...targetNote(row),some:!countsEvery(row)});
const settled=(r:QuotaRow)=>r.status==='excepted'||r.status==='unresolved';
const same=(a:QuotaRow,b:QuotaRow)=>Math.abs(a.actual-b.actual)<1e-6;
const sameComparison=(a:QuotaRow,b:QuotaRow)=>a.policy_id===b.policy_id&&a.comparison===b.comparison;
/** Two maximums of one rule for the same days (a limit that changes inside a week): the one that counts more work comes
 *  first (a person's own number counts all of it), then the one no exception settles, then the lowest. */
const stricter=(a:QuotaRow,b:QuotaRow)=>sameComparison(a,b)&&a.comparison!=='minimum'
  &&(!same(a,b)?a.actual>b.actual:a.actual>0&&(settled(a)!==settled(b)?settled(b):a.amount<b.amount));
/** Over the quota's maximum or target, as the server's check says. `n`: a count the server has not checked (the live
 *  auto-schedule view's hours as duties move), judged as its check would (quotas.py: above the amount by more than
 *  1e-9, so equal is not over); an excepted or unresolved quota keeps its status. */
export const quotaOver=(r:QuotaRow|undefined,n?:number)=>!!r&&(n===undefined||settled(r)
  ?r.status==='above_maximum'||r.status==='above_target'
  :(r.comparison==='maximum'||r.comparison==='target')&&n-r.amount>1e-9);
/** How a count over the days shown stands to what it is matched with. `same`: the quota is proven to be of the same work, for it is of
 *  those days and of every duty, and the check counted what was drawn (`drawn`); only then is the count its number and judged by it.
 *  Any other keeps the check's own pair (`row.actual` of `row.amount`) and its warning. */
export function quotaPair(m:QuotaMatch|undefined,n:number,drawn=n):{same:boolean;over:boolean}{
  const row=m?.row,same=!!row&&!m!.period&&countsEvery(row)&&Math.abs(row.actual-drawn)<1e-6;
  return {same,over:!!m?.over||quotaOver(row,same?n:undefined)};}
/** A total's cell words: "12 h", "12 / 40 h", "3", "3 / 4". */
export const totalText=(key:string,n:number,target?:number)=>
  `${key==='hours'?Math.round(n):Math.round(n*100)/100}${target===undefined?'':' / '+target}${key==='hours'?' h':''}`;
/** ", also over 40": the rule's higher numbers that the count breaks too. */
export const alsoPast=(n:number,also:readonly number[]=[])=>alsoOver(also.filter(a=>n-a>1e-9));
/** A total's accessible name: "Hours: 13 h of 40 · over target" (`target`: the amount of the quota it shows against). */
export const totalLabel=(name:string,key:string,n:number,target?:number,over=false,period='',also:readonly number[]=[])=>
  `${name}: ${totalText(key,n)}${target===undefined?'':' of '+target+alsoPast(n,also)}${period?' · rota quota ('+period+')':''}${over?' · over target':''}`;
