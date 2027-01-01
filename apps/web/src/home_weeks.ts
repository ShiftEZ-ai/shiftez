/* Staff Home › Coming up on a desktop: the reader's own duties and time away over this week and the four after it on a small calendar,
 * from their own calendar and the published rotas they are on. `weeksModel` has no DOM (tests/test_client_home_weeks.py). A day no
 * published rota covers for them is marked as unknown, never shown as free. */
import {el,icon,nameByShown,opens,emptyLine,legend,formatDay,formatTime,plural,toLocal,type Child} from './dom.js';
import {addDays} from './planner_logic.js';
import type {DutyTurnaround} from './generated.js';
import {formatRestHours} from './agenda.js';
import type {Row} from './types.js';

/** This week and the four after it: a week that is nearly over never takes the place of one that comes. */
export const WEEKS=5;
/** The server reads at most 31 days of a calendar at once; the reads after the first go on past the last week, to the next duty after it. */
export const READ_DAYS=31;
export interface WeekItem {kind:'duty'|'away';event:Row;/** "08:00–13:00", "20:00 →" on the first day of a night, "→ 08:00" on its last; '' for a whole day away. */time:string;label:string;/** A later day of the same duty. */cont:boolean}
export interface WeekDay {day:string;today:boolean;past:boolean;known:boolean;items:WeekItem[]}
export interface WeeksModel {days:WeekDay[];duties:number;/** The last day some published rota covers for this person ('' = none in view). */until:string;/** The first duty after the last week shown that the next duty's own card does not name already, as far as it was read. */later:Row|null;
  /** That card names a duty. */next:boolean;/** Some published rota includes this person. */published:boolean}

/** First day of the week `day` is in; `start`: the organisation's first weekday, Monday 0. */
export const weekOf=(day:string,start=6)=>addDays(day,-((new Date(day+'T12:00:00Z').getUTCDay()-(start+1)%7+7)%7));

export function weeksModel(events:Row[],publications:Row[],today:string,zone:string,weekStart:number,place:(e:Row)=>string,next?:Row|null):WeeksModel{
  const first=weekOf(today,weekStart),days=Array.from({length:WEEKS*7},(_,i)=>addDays(first,i)),current=publications.filter(p=>p.current);
  const local=(iso:string)=>toLocal(iso,zone),out=new Map(days.map(day=>[day,[] as WeekItem[]]));let duties=0,later:Row|null=null;
  for(const e of events.slice().sort((a,b)=>Date.parse(a.start)-Date.parse(b.start))){
    const duty=e.kind==='duty';if(e.cancelled||!duty&&(e.counts_as_unavailable===false||e.kind==='rotation'))continue;
    const from=local(e.start).slice(0,10),to=local(new Date(Date.parse(e.end)-1).toISOString()).slice(0,10),whole=local(e.start).slice(11)==='00:00'&&local(e.end).slice(11)==='00:00';
    if(duty&&from>=today&&out.has(from))duties++;
    if(duty&&from>days.at(-1)!&&!(next&&next.id===e.id&&next.source_id===e.source_id))later??=e;
    for(let d=from<first?first:from;d<=to&&out.has(d);d=addDays(d,1)){
      const time=!duty&&whole?'':from===to?`${formatTime(e.start,zone)}–${formatTime(e.end,zone)}`:d===from?`${formatTime(e.start,zone)} →`:d===to?`→ ${formatTime(e.end,zone)}`:'';
      out.get(d)!.push({kind:duty?'duty':'away',event:e,time,label:duty?place(e):String(e.leave_type_name||'Away'),cont:d!==from});}
  }
  const covers=(day:string)=>current.some(p=>p.starts_on<=day&&day<p.ends_on),known=days.filter(covers);
  return {days:days.map(day=>({day,today:day===today,past:day<today,known:covers(day),items:out.get(day)!})),duties,until:known.at(-1)||'',later,next:!!next,published:!!current.length};
}

/** When all of it is, for the list a narrow card shows, where no neighbouring day says it: both ends of a night, the last day
 *  away; '' when the day's own `time` says it all. */
export function spanWords(x:WeekItem,day:string,zone:string):string{
  const e=x.event,last=new Date(Date.parse(e.end)-1).toISOString();
  if(toLocal(last,zone).slice(0,10)===day||x.kind==='duty'&&x.cont)return '';
  return x.kind==='duty'?`${formatTime(e.start,zone)}–${formatTime(e.end,zone)}`:`${x.time||'until'} ${formatDay(last,zone)}`;
}

/** What stands instead of the weeks when they hold nothing and nothing follows them; '' when they are drawn. */
export const weeksEmpty=(m:WeeksModel)=>m.later||m.days.some(d=>d.items.length)?'':m.next?'No other duties found.':m.published?'You have no duties coming up.':'No published rota includes you yet.';

/** The rest on both sides of one duty, in a few words. Whether it is short is the server's answer alone (the department's own
 *  minimum decides it); it is given for the duty, not for a side, so both sides are said. `least`: the shorter side. */
export function restWords(t:DutyTurnaround|null|undefined):{text:string;tight:boolean;least:string}|null{
  if(!t)return null;
  const tight=!!t.tight_turnaround,run=Math.round(t.consecutive_duty_days||1),hours=[t.rest_before_hours,t.rest_after_hours].filter((h):h is number=>h!=null);
  const side=(h:number|null|undefined,which:string,first:boolean)=>h==null?'':`${formatRestHours(h)} ${first&&!tight?'rest ':''}${which}`;
  const parts=[side(t.rest_before_hours,'before',true),side(t.rest_after_hours,'after',t.rest_before_hours==null),run>1?`${run} days in a row`:''].filter(Boolean);
  return parts.length?{text:[tight?'Short rest':'',...parts].filter(Boolean).join(' · '),tight,least:hours.length?formatRestHours(Math.min(...hours)):''}:null;
}
/** Short rest in words, with its mark. Enough rest is left to the gap between the duties, and said to a screen reader. */
export function restNode(t:DutyTurnaround|null|undefined,cls:string):HTMLElement|null{
  const w=restWords(t);if(!w)return null;
  return w.tight?el('small',{class:'turnaround-meta tight '+cls,'data-turnaround':'tight'},icon('clock'),el('span',{},w.text)):el('span',{class:'sr-only','data-turnaround':'normal'},w.text);
}

const HW_FMTS={
  dayMonth:new Intl.DateTimeFormat('en-GB',{timeZone:'UTC',day:'numeric',month:'short'}),
  day:new Intl.DateTimeFormat('en-GB',{timeZone:'UTC',day:'numeric'}),
  wdShort:new Intl.DateTimeFormat('en-GB',{timeZone:'UTC',weekday:'short'}),
  wdLong:new Intl.DateTimeFormat('en-GB',{timeZone:'UTC',weekday:'long'}),
};
const hwShort=(day:string,f:Intl.DateTimeFormat)=>f.format(new Date(day+'T12:00:00Z')).replace('Sept','Sep');  // three-letter months (dom.ts formatDay)

/** The calendar itself; a card too narrow for seven days shows the same cells as a list (app.css, `@container weeks`).
 *  `press`: a duty's button, on any of its days; `acts`: whether that opens its menu (else the Schedule). */
export function weeksView(m:WeeksModel,zone:string,press:(e:Row,button:HTMLElement)=>void,acts:(e:Row)=>boolean):Child[]{
  const none=weeksEmpty(m);if(none)return [emptyLine(none,null,'home-none')];
  const key=legend('Key');
  const laterButton=(e:Row)=>{const when=formatDay(e.start,zone),b=el('button',{type:'button',class:'link-button','aria-label':`${when}. ${acts(e)?'Actions':'Open in Schedule'}`},when);
    b.addEventListener('click',()=>press(e,b));return acts(e)?opens(b,'menu'):b;};
  const item=(d:WeekDay,x:WeekItem)=>{const e=x.event,all=spanWords(x,d.day,zone),span=all?el('span',{class:'hw-span'},all):null;
    if(x.kind==='away')return el('span',{class:'hw-item away',...x.cont?{'data-cont':''}:{}},span,x.time?el('span',{class:'hw-time'},x.time):null,el('span',{class:'hw-label'},x.label));
    // What its own card would say, on the day it starts: the tags, a report already sent, and rest only when it is short.
    const rest=restWords(e.turnaround),tags=x.cont?[]:[e.team_lead?key.tag('lead'):null,e.overtime?key.tag('ot'):null].filter((t):t is NonNullable<typeof t>=>!!t);
    const notes=x.cont?[]:[e.own_report_status?'Reported':'',rest?.tight?['Short rest',rest.least].filter(Boolean).join(' · '):''].filter(Boolean);
    const b=el('button',{type:'button',class:'hw-item duty'+(x.cont?' cont':''),...x.cont?{'data-cont':''}:{},
        'data-tip':[x.time,x.label,e.label,rest?.text].filter(Boolean).join(' · ')},
      span,el('span',{class:'hw-time'},x.time),el('span',{class:'hw-label'},x.label),...tags,...notes.map(n=>el('span',{class:'hw-note'},icon('clock'),n)));
    // Its name begins with the words shown (WCAG 2.5.3), then the day they stand under.
    nameByShown(b,`${[formatDay(d.day,zone),e.label!==x.label?e.label:'',rest?.text].filter(Boolean).join(', ')}. ${acts(e)?'Actions':'Open in Schedule'}`);
    b.addEventListener('click',()=>press(e,b));return acts(e)?opens(b,'menu'):b;};
  const later=m.later?el('p',{class:'hw-later'},el('span',{class:'muted'},'Next after this: '),laterButton(m.later)):null;
  const rows=Array.from({length:WEEKS},(_,w)=>m.days.slice(w*7,w*7+7));
  const cell=(d:WeekDay,i:number,w:number)=>{const unknown=!d.known&&!d.items.length&&!d.past;
    const td=el('td',{class:['hw-day',d.today?'today':'',d.past?'past':'',unknown?'unknown':''].filter(Boolean).join(' ')},
      el('span',{class:'hw-date','data-day':formatDay(d.day,zone)},d.today?el('strong',{},'Today'):null,el('span',{},hwShort(d.day,w===0&&i===0||d.day.endsWith('-01')?HW_FMTS.dayMonth:HW_FMTS.day))),
      unknown?el('span',{class:'sr-only'},'Not published for you'):null,...d.items.map(x=>item(d,x)));
    return unknown?key.mark(td,'unknown','lg-swatch hw-key','Not published for you',5):td;};
  return [
    el('table',{class:'hw'},el('caption',{class:'sr-only'},`${plural(m.duties,'duty','duties')} in these weeks, and time away, week by week`),
      el('thead',{},el('tr',{},...rows[0].map(d=>el('th',{scope:'col'},el('span',{'aria-hidden':'true'},hwShort(d.day,HW_FMTS.wdShort)),el('span',{class:'sr-only'},hwShort(d.day,HW_FMTS.wdLong)))))),
      el('tbody',{},...rows.map((week,w)=>el('tr',{},...week.map((d,i)=>cell(d,i,w)))))),...(later?[later]:[]),key.root];
}
