import {PLANNER_TOTAL_MEASURES,type PlannerTotal,type TimeOfDay} from './generated.js';
import {dayRange,labelOf,toLocal,type Choice} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import {outsideWords} from './findings.js';
import {addDays,isWeekend} from './planner_logic.js';
import {timeOfDayAt} from './times_of_day.js';
import type {QuotaRow} from './quotas.js';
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

/** What a report's row counts outside this rota, in the finding's own words ('' when all its work is in it). */
export const rowOutside=(r:QuotaRow|undefined)=>outsideWords(r?.elsewhere,r?.metric!=='duties');
/** The report's rows with a row for each maximum that stands beside a minimum or a target (QuotaRow.limit), with the check's
 *  own count for it: that one holds work outside this rota too, the minimum's does not. */
export const withLimits=(rows:readonly QuotaRow[]):QuotaRow[]=>rows.flatMap(({limit,...r})=>{
  if(!limit)return[r];
  const most:QuotaRow={...r,...limit,comparison:'maximum',difference:Math.round((limit.actual-limit.amount)*1e4)/1e4,proration:null,target_calculation:undefined};
  return r.comparison==='minimum'?[r,most]:[most,r];});
const HOURS=new Set(['reserved_hours','scheduled_hours']);
/** The total a quota row measures: Hours, Session units, Duties, or one duty type's duties ('' for any other quota). */
export const quotaMeasure=(r:QuotaRow)=>{const ids=r.assignment_type_ids||[];
  return HOURS.has(r.metric)&&!ids.length?'hours'
    :r.metric==='session_units'&&!ids.length?'session_units'
    :r.metric!=='duties'?'':!ids.length?'duties':ids.length===1?'type:'+ids[0]:'';};
/** Prefer the view's own quota, then the whole rota's if it contains the view. Within either window prefer a
 *  maximum or target to a minimum. Keep the server's count paired with its amount, even for scoped quotas. */
export function indexQuotas(rows:readonly QuotaRow[],days:readonly string[],rota:Row){
  const byPerson=new Map<string,Map<string,{row:QuotaRow;period:string}>>();
  const lookup=(pid:string,key:string)=>byPerson.get(pid)?.get(key);
  if(!days.length)return lookup;
  const first=days[0],until=addDays(days[days.length-1],1);
  const inside=rota.starts_on<=first&&until<=rota.ends_on;
  let rotaPeriod='';
  for(const row of withLimits(rows)){
    const exact=row.starts_on===first&&row.ends_on===until;
    if(!exact&&!(inside&&row.starts_on===rota.starts_on&&row.ends_on===rota.ends_on))continue;
    const key=quotaMeasure(row);if(!key)continue;
    const pid=row.person_id;
    if(!byPerson.has(pid))byPerson.set(pid,new Map());
    const measures=byPerson.get(pid)!,previous=measures.get(key);
    const period=exact?'':(rotaPeriod||=dayRange(row.starts_on,lastIncludedDate(row.ends_on)));
    if(previous){
      if(previous.period===period){
        if(previous.row.comparison!=='minimum'||row.comparison==='minimum')continue;
      }else if(!exact)continue;
    }
    measures.set(key,{row,period});
  }
  return lookup;
}
/** Over the quota's maximum or target, as the server's check says. `n`: a count the server has not checked (the live
 *  auto-schedule view's hours as duties move), judged as its check would (quotas.py: above the amount by more than
 *  1e-9, so equal is not over); an excepted or unresolved quota keeps its status. */
export const quotaOver=(r:QuotaRow|undefined,n?:number)=>!!r&&(n===undefined||r.status==='excepted'||r.status==='unresolved'
  ?r.status==='above_maximum'||r.status==='above_target'
  :(r.comparison==='maximum'||r.comparison==='target')&&n-r.amount>1e-9);
/** A total's cell words: "12 h", "12 / 40 h", "3", "3 / 4". */
export const totalText=(key:string,n:number,target?:number)=>
  `${key==='hours'?Math.round(n):Math.round(n*100)/100}${target===undefined?'':' / '+target}${key==='hours'?' h':''}`;
/** A total's accessible name: "Hours: 13 h of 40 · over target" (`target`: the amount of the quota it shows against;
 *  `outside`: rowOutside of that quota). */
export const totalLabel=(name:string,key:string,n:number,target?:number,over=false,period='',outside='')=>
  `${name}: ${totalText(key,n)}${target===undefined?'':' of '+target}${period?' · rota quota ('+period+')':''}${outside?' · '+outside:''}${over?' · over target':''}`;
