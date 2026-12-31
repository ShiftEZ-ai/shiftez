/** A person's hours to judge today, for the person card. A limit counts its own window (a day, a week, a month, a block
 *  or rolling days), so its hours are the server's for that window, never a rota's or a month's total beside it. */
import {toLocal,formatDate,plural} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import {indexQuotas} from './planner_totals.js';
import type {QuotaRow} from './quotas.js';
import type {Row} from './types.js';
import type {PersonCard,PersonWorkloadPeriod} from './generated.js';

export type HoursNow={hours:number;maximum:number|null;period:string;rule:string};
export const PERIOD_WORDS:Record<string,string>={this_week:'this week',this_month:'this month',this_rota:'this rota'};
/** Session-unit totals use the same rounded value and singular/plural wording in every People view. */
export const sessionUnitWords=(n:number)=>{
  const rounded=Math.round(n*100)/100,value=Object.is(rounded,-0)?0:rounded;
  return plural(value,'unit','units');
};
/** Of the hours limits whose window holds now, the one nearest to its maximum (or furthest over), with that window in
 *  words. None in force now: the rota's hours, else the month's, without a maximum. */
export function hoursNow(card:PersonCard,zone:string,now=Date.now()):HoursNow|null{
  const periods=card.workload?.periods||[];
  const limit=periods.flatMap(p=>p.limits).filter(l=>l.kind==='max_hours'&&Date.parse(l.start)<=now&&now<Date.parse(l.end)).sort((a,b)=>b.actual-b.maximum-(a.actual-a.maximum))[0];
  if(limit){
    // A rolling window can start and end during a day: its last day is the one its last moment falls on.
    const first=toLocal(limit.start,zone).slice(0,10),last=toLocal(new Date(Date.parse(limit.end)-1).toISOString(),zone).slice(0,10);
    const same=periods.find(p=>p.key in PERIOD_WORDS&&p.starts_on===first&&lastIncludedDate(p.ends_on)===last);
    return {hours:limit.actual,maximum:limit.maximum,rule:limit.policy_name,period:same?PERIOD_WORDS[same.key]:first===last?formatDate(first):`${formatDate(first)} – ${formatDate(last)}`};
  }
  const period=periods.find(p=>p.key==='this_rota')||periods.find(p=>p.key==='this_month');
  return period?{hours:period.totals.hours,maximum:null,period:PERIOD_WORDS[period.key],rule:''}:null;
}
/** The number a period's session units stand against: one that counts all of that period, as in People totals. */
export const unitQuota=(period:Pick<PersonWorkloadPeriod,'starts_on'|'ends_on'|'quotas'>,person:string):QuotaRow|undefined=>
  indexQuotas(period.quotas as unknown as QuotaRow[],[period.starts_on,lastIncludedDate(period.ends_on)],period as unknown as Row)(person,'session_units')?.row;
