import {sessionChanged} from './api.js';
import {departmentTimeZone,departmentToday,el,icon,plural,toLocal} from './dom.js';
import type {DutyTurnaround} from './generated.js';
import {addDays} from './planner_logic.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

export type DutyCalendar={events:Row[];pair_names?:Record<string,string>;input_revision:number;availability_revision:number};
export type Upcoming={duties:Row[];pairs:Record<string,string>};
export type DutySpan={id?:string;assignment_id?:string;source_id?:string;start?:string;end?:string;[key:string]:unknown};
export const TIGHT_TURNAROUND_HOURS=12;

const byStart=(a:Row,b:Row)=>Date.parse(a.start)-Date.parse(b.start);
const roundHours=(hours:number)=>Math.round(Math.max(0,hours)*100)/100;
const defaultKey=(duty:DutySpan,index:number)=>String(duty.id??duty.assignment_id??index);

/** Compute exact adjacent rest-hour gaps and consecutive-duty streak lengths for one person's own duties.
 *  Matches apps/api/services/person_workload.py without mutating caller objects. */
export function computeDutyTurnarounds<T extends DutySpan>(
  duties:readonly T[],
  zone:string,
  tightThresholdHours=TIGHT_TURNAROUND_HOURS,
  keyOf:(duty:T,index:number)=>string=defaultKey,
):Map<string,DutyTurnaround>{
  const rows=duties.map((duty,index)=>({
    key:keyOf(duty,index),
    startMs:Date.parse(String(duty.start)),
    endMs:Date.parse(String(duty.end)),
  })).filter(r=>Number.isFinite(r.startMs)&&Number.isFinite(r.endMs))
    .sort((a,b)=>a.startMs-b.startMs||a.endMs-b.endMs||a.key.localeCompare(b.key));
  const out=new Map<string,DutyTurnaround>();
  if(!rows.length)return out;
  const before=new Map<string,number>();
  let previous:typeof rows[number]|null=null;
  for(const current of rows){
    if(previous!==null)before.set(current.key,roundHours((current.startMs-previous.endMs)/36e5));
    if(previous===null||current.endMs>=previous.endMs)previous=current;
  }
  const after=new Map<string,number>();
  for(let i=0;i<rows.length-1;i++)after.set(rows[i].key,roundHours((rows[i+1].startMs-rows[i].endMs)/36e5));
  const touchedDays=new Set<string>();
  const startDayByKey=new Map<string,string>();
  for(const row of rows){
    const first=toLocal(new Date(row.startMs).toISOString(),zone).slice(0,10);
    const last=toLocal(new Date(Math.max(row.startMs,row.endMs-1)).toISOString(),zone).slice(0,10);
    startDayByKey.set(row.key,first);
    for(let d=first;d<=last;d=addDays(d,1))touchedDays.add(d);
  }
  const sortedDays=[...touchedDays].sort();
  const dayStreak=new Map<string,number>();
  let run:string[]=[];
  const flush=()=>{for(const d of run)dayStreak.set(d,run.length);};
  for(const day of sortedDays){
    if(run.length&&addDays(run[run.length-1],1)!==day){flush();run=[];}
    run.push(day);
  }
  flush();
  for(const row of rows){
    const restBefore=before.has(row.key)?before.get(row.key)!:null;
    const restAfter=after.has(row.key)?after.get(row.key)!:null;
    const streak=dayStreak.get(startDayByKey.get(row.key)!)??1;
    const tight=(restBefore!==null&&restBefore<=tightThresholdHours)||(restAfter!==null&&restAfter<=tightThresholdHours);
    out.set(row.key,{
      rest_before_hours:restBefore,
      rest_after_hours:restAfter,
      consecutive_duty_days:streak,
      tight_turnaround:tight,
    });
  }
  return out;
}

/** The rest around one duty, in plain words, everywhere it is said (Home, the Schedule on a phone, swaps):
 *  "43 hours of rest before this · 3 days in a row with a duty". A list says the gap `before` each duty, so no gap is said
 *  twice; a swap says `both`, or that no duty is near. A short gap ("Only 11.5 hours of rest after it") is always said. */
export function restWords(t:DutyTurnaround|null|undefined,which:'before'|'after'|'both'='both'):{text:string;tight:boolean}|null{
  if(!t)return null;
  const gaps=[t.rest_before_hours,t.rest_after_hours].filter((h):h is number=>h!=null),run=Math.round(t.consecutive_duty_days||1);
  // The server's own limit can be above 12 hours (the department's rest rule): then its shortest gap is the short one.
  const limit=Math.max(TIGHT_TURNAROUND_HOURS,t.tight_turnaround?Math.min(...gaps):0);let tight=false;
  const gap=(hours:number|null|undefined,side:'before'|'after')=>{
    if(hours==null)return '';
    const short=hours<=limit;if(!short&&which!=='both'&&which!==side)return '';
    tight||=short;return `${short?'Only ':''}${plural(roundHours(hours),'hour')} of rest ${side==='before'?'before this':'after it'}`;};
  const parts=[gap(t.rest_before_hours,'before'),gap(t.rest_after_hours,'after'),run>2?`${run} days in a row with a duty`:''].filter(Boolean);
  if(!parts.length&&which==='both')parts.push('No duty just before or after it');
  return parts.length?{text:parts.join(' · '),tight}:null;
}
export function restNode(t:DutyTurnaround|null|undefined,which:'before'|'after'|'both',cls:string):HTMLElement|null{
  const w=restWords(t,which);if(!w)return null;
  return el('small',{class:`turnaround-meta ${w.tight?'tight ':''}${cls}`,'data-turnaround':w.tight?'tight':'normal'},w.tight?icon('clock'):null,el('span',{},w.text));
}
/** Home's line until it names its own side with `restNode`. */
export const turnaroundNode=(t:DutyTurnaround|null|undefined,cls:string)=>t&&(t.rest_before_hours??t.rest_after_hours)!=null?restNode(t,'both',cls):null;

/** Read the next 14 days first, then up to three more 31-day windows together when the caller needs more duties.
 *  Calendar reads belong to the page. */
export async function upcoming(ctx:Context,limit:number,readCalendar:(path:string)=>Promise<DutyCalendar>):Promise<Upcoming>{
  const me=ctx.me.person_id!,now=Date.now(),today=departmentToday(),zone=ctx.me.organisation?.timezone||departmentTimeZone();
  const read=async(start:string,end:string):Promise<{all:Row[];future:Row[];pairs:Record<string,string>}>=>{
    const data=await readCalendar('/api/calendar?'+new URLSearchParams({start,end,person_id:me}));
    const own=data.events.filter(e=>e.kind==='duty'&&e.person_id===me&&!e.cancelled);
    return {all:own,future:own.filter(e=>Date.parse(e.end)>now),pairs:data.pair_names||{}};
  };
  const soon=await read(today,addDays(today,14)),pairs={...soon.pairs};
  const key=(duty:Row)=>JSON.stringify([duty.source_id,duty.id]);
  const allOwn=new Map(soon.all.map(duty=>[key(duty),duty]));
  const duties=new Map(soon.future.map(duty=>[key(duty),duty]));
  if(duties.size<limit){
    const later=await Promise.allSettled([0,1,2].map(step=>read(addDays(today,14+31*step),addDays(today,14+31*(step+1)))));
    for(const window of later){
      // A failed window ends the known prefix. A later duty could come after one hidden by that failure.
      if(window.status==='rejected'){if(sessionChanged(window.reason)||!duties.size)throw window.reason;break;}
      for(const duty of window.value.all)if(!allOwn.has(key(duty)))allOwn.set(key(duty),duty);
      for(const duty of window.value.future)if(!duties.has(key(duty)))duties.set(key(duty),duty);
      Object.assign(pairs,window.value.pairs);
      if(duties.size>=limit)break;
    }
  }
  const selected=[...duties.values()].sort(byStart).slice(0,limit);
  const needsClient=selected.some(d=>!d.turnaround);
  const fallback=needsClient?computeDutyTurnarounds([...allOwn.values()],zone,TIGHT_TURNAROUND_HOURS,key):null;
  return {
    duties:selected.map(duty=>duty.turnaround?{...duty}:{...duty,turnaround:fallback?.get(key(duty))??null}),
    pairs,
  };
}
