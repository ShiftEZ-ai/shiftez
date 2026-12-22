/* Staff Home › Your next four weeks: the reader's own duties and time away on a small calendar, from one read of their own
 * calendar and the published rotas they are on. `weeksModel` has no DOM (tests/test_client_home_weeks.py). A day no
 * published rota covers for them is marked as unknown, never shown as free. */
import {el,icon,formatDay,formatTime,plural,toLocal,type Child} from './dom.js';
import {addDays} from './planner_logic.js';
import type {DutyTurnaround} from './generated.js';
import {TIGHT_TURNAROUND_HOURS} from './agenda.js';
import type {Row} from './types.js';

/** The server reads at most 31 days of a calendar at once: four whole weeks fit whatever day today is. */
export const WEEKS=4;
export interface WeekItem {kind:'duty'|'away';event:Row;/** "08:00–13:00", "20:00 →" on the first day of a night, "→ 08:00" on its last; '' for a whole day away. */time:string;label:string;/** A later day of the same duty. */cont:boolean}
export interface WeekDay {day:string;today:boolean;past:boolean;known:boolean;items:WeekItem[]}
export interface WeeksModel {days:WeekDay[];duties:number;/** The last day some published rota covers for this person ('' = none in view). */until:string}

/** First day of the week `day` is in; `start`: the organisation's first weekday, Monday 0. */
export const weekOf=(day:string,start=6)=>addDays(day,-((new Date(day+'T12:00:00Z').getUTCDay()-(start+1)%7+7)%7));

export function weeksModel(events:Row[],publications:Row[],today:string,zone:string,weekStart:number,place:(e:Row)=>string):WeeksModel{
  const first=weekOf(today,weekStart),days=Array.from({length:WEEKS*7},(_,i)=>addDays(first,i)),current=publications.filter(p=>p.current);
  const local=(iso:string)=>toLocal(iso,zone),out=new Map(days.map(day=>[day,[] as WeekItem[]]));let duties=0;
  for(const e of events.slice().sort((a,b)=>Date.parse(a.start)-Date.parse(b.start))){
    const duty=e.kind==='duty';if(e.cancelled||!duty&&(e.counts_as_unavailable===false||e.kind==='rotation'))continue;
    const from=local(e.start).slice(0,10),to=local(new Date(Date.parse(e.end)-1).toISOString()).slice(0,10),whole=local(e.start).slice(11)==='00:00'&&local(e.end).slice(11)==='00:00';
    if(duty&&from>=today&&out.has(from))duties++;
    for(let d=from<first?first:from;d<=to&&out.has(d);d=addDays(d,1)){
      const time=!duty&&whole?'':from===to?`${formatTime(e.start,zone)}–${formatTime(e.end,zone)}`:d===from?`${formatTime(e.start,zone)} →`:d===to?`→ ${formatTime(e.end,zone)}`:'';
      out.get(d)!.push({kind:duty?'duty':'away',event:e,time,label:duty?place(e):String(e.leave_type_name||'Away'),cont:d!==from});}
  }
  const covers=(day:string)=>current.some(p=>p.starts_on<=day&&day<p.ends_on),known=days.filter(covers);
  return {days:days.map(day=>({day,today:day===today,past:day<today,known:covers(day),items:out.get(day)!})),duties,until:known.at(-1)||''};
}

/** The rest around one duty, in plain words: what a person asks is how long they are off, and whether it is short. */
export function restWords(t:DutyTurnaround|null|undefined,which:'before'|'after'):{text:string;tight:boolean}|null{
  if(!t)return null;
  const hours=which==='before'?t.rest_before_hours:t.rest_after_hours,run=Math.round(t.consecutive_duty_days||1);
  const tight=hours!=null&&hours<=TIGHT_TURNAROUND_HOURS,n=hours==null?null:Math.round(hours*10)/10;
  const parts=[n==null?'':`${tight?'Only ':''}${plural(n,'hour')} of rest ${which==='before'?'before this':'after it'}`,run>2?`${run} days in a row with a duty`:''].filter(Boolean);
  return parts.length?{text:parts.join(' · '),tight}:null;
}
export function restNode(t:DutyTurnaround|null|undefined,which:'before'|'after',cls:string):HTMLElement|null{
  const w=restWords(t,which);if(!w)return null;
  return el('small',{class:`turnaround-meta ${w.tight?'tight ':''}${cls}`,'data-turnaround':w.tight?'tight':'normal'},w.tight?icon('clock'):null,el('span',{},w.text));
}

/** The calendar itself. `open`: a duty, on the published Schedule. */
export function weeksView(m:WeeksModel,zone:string,open:(e:Row)=>void):Child[]{
  const short=(day:string,o:Intl.DateTimeFormatOptions)=>new Intl.DateTimeFormat('en-GB',{timeZone:'UTC',...o}).format(new Date(day+'T12:00:00Z'));
  const item=(d:WeekDay,x:WeekItem)=>{const what=[x.time,x.label].filter(Boolean).join(' ');
    if(x.kind==='away')return el('span',{class:'hw-item away'},x.time?el('span',{class:'hw-time'},x.time):null,el('span',{class:'hw-label'},x.label));
    const b=el('button',{type:'button',class:'hw-item duty'+(x.cont?' cont':''),'aria-label':`${formatDay(d.day,zone)}, ${what}${x.event.label&&x.event.label!==x.label?`, ${x.event.label}`:''}. Open in Schedule`,'data-tip':[x.time,x.label,x.event.label].filter(Boolean).join(' · ')},
      el('span',{class:'hw-time'},x.time),el('span',{class:'hw-label'},x.label));
    b.addEventListener('click',()=>open(x.event));return b;};
  const rows=Array.from({length:WEEKS},(_,w)=>m.days.slice(w*7,w*7+7));
  const unknown=m.days.some(d=>!d.known&&!d.past&&!d.items.length);
  return [el('p',{class:'hw-sum'},el('strong',{},m.duties?plural(m.duties,'duty','duties'):'No duties'),
      unknown?el('span',{class:'muted'},el('span',{class:'hw-key','aria-hidden':'true'}),m.until?`No published rota includes you after ${formatDay(m.until,zone)}.`:'No published rota includes you in these weeks yet.'):null),
    el('table',{class:'hw'},el('caption',{class:'sr-only'},'Your duties and time away, week by week'),
      el('thead',{},el('tr',{},...rows[0].map(d=>el('th',{scope:'col'},el('span',{'aria-hidden':'true'},short(d.day,{weekday:'short'})),el('span',{class:'sr-only'},short(d.day,{weekday:'long'})))))),
      el('tbody',{},...rows.map((week,w)=>el('tr',{},...week.map((d,i)=>el('td',{class:['hw-day',d.today?'today':'',d.past?'past':'',!d.known&&!d.items.length?'unknown':''].filter(Boolean).join(' ')},
        el('span',{class:'hw-date'},d.today?el('strong',{},'Today'):null,el('span',{},short(d.day,w===0&&i===0||d.day.endsWith('-01')?{day:'numeric',month:'short'}:{day:'numeric'}))),
        !d.known&&!d.items.length&&!d.past?el('span',{class:'sr-only'},'Not published for you'):null,
        ...d.items.map(x=>item(d,x))))))))];
}
