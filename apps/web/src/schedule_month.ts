/** Month: a calendar of day cards. Each day says who leads each group (or what is wrong there), only what stands out, or
 *  one mark per group, as the view chooses. A day opens its details; a line opens the session it is about. */
import {el,formatDate,formatTime,plural,announce} from './dom.js';
import {overflowMore} from './dom.js';
import {addDays,isWeekend} from './planner_logic.js';
import {drawnPeople,markToday,markWeekend} from './planner_week.js';
import {dateMarks,dateMarkWords} from './date_sets.js';
import {dutyCode} from './schedule_item.js';
import {factsOf,markYou,troubleOn,dayNumber,weekdayOf,weekdayName,fixCount,dayCount,dayKeys,type LayoutBoard,type Shown} from './schedule_layout.js';
import type {Row} from './types.js';

export type MonthShow='names'|'diff'|'marks'|'rows';
export interface MonthOptions{/** On paper: every line, none behind "+N more". */whole?:boolean;show:MonthShow;cells:'names'|'codes'|'counts';
  /** The days before and after that fill the first and last week, and their sessions as far as the page holds them. */around?:(day:string)=>Row[];
  /** A session's usual times (its duty type's): a line in "What differs" when it runs at others. */usual?:(session:Row)=>{start:string;end:string}|null}
/** Lines a day card shows before "+N more". */
export const MONTH_LINES={compact:4,cosy:9,roomy:14} as const;
/** Which lines stay when a day has more than `limit`: everything with trouble first, then from the top, in the order
 *  they were. One line is kept free for "+N more". */
export function keepLines<T>(lines:readonly T[],limit:number,urgent:(line:T)=>boolean):{shown:T[];hidden:T[]}{
  if(lines.length<=limit)return {shown:[...lines],hidden:[]};
  const room=Math.max(1,limit-1),keep=new Set([...lines.filter(urgent),...lines.filter(l=>!urgent(l))].slice(0,room));
  return {shown:lines.filter(l=>keep.has(l)),hidden:lines.filter(l=>!keep.has(l))};
}
/** The days of whole weeks around `days`, without the weekdays the view leaves out; null is a blank before or after. */
export function monthCells(days:readonly string[],weekStart:number):{heads:string[];cells:(string|null)[]}{
  const order=(d:string)=>(weekdayOf(d)-weekStart+7)%7,seen=new Map<number,string>();
  for(const d of days)if(!seen.has(order(d)))seen.set(order(d),d);
  const columns=[...seen.keys()].sort((a,b)=>a-b),lead=days.length?columns.indexOf(order(days[0])):0;
  const cells:(string|null)[]=[...Array.from({length:Math.max(0,lead)},()=>null),...days];
  while(columns.length&&cells.length%columns.length)cells.push(null);
  return {heads:columns.map(c=>seen.get(c)!),cells};
}
type Line={node:HTMLElement;urgent:boolean};

export function monthLayout(host:HTMLElement,b:LayoutBoard,o:MonthOptions):void{
  const facts=factsOf(b),key=b.legend,byDay=facts.byDay(b.sessions),{heads,cells}=monthCells(b.days,b.weekStart),buttons=new Map<string,HTMLElement>();
  const root=el('div',{class:`wl-month ${b.density}`,role:'group','aria-label':'Month'});
  root.style.setProperty('--cols',String(Math.max(1,heads.length)));
  for(const d of heads)root.append(el('span',{class:'wl-month-head','aria-hidden':'true'},weekdayName(d)));
  const me=String(b.ctx.me.person_id||'');
  /** The reader first, then team leads. */
  const people=(list:readonly Row[])=>{const seen=new Set<string>();
    return list.flatMap(s=>[...drawnPeople(s).shown].sort((x,y)=>Number(String(y.person_id)===me)-Number(String(x.person_id)===me)||Number(!!y.team_lead)-Number(!!x.team_lead))).map(p=>String(p.person_id)).filter(p=>!seen.has(p)&&!!seen.add(p));};
  const times=(s:Row)=>`${formatTime(s.start,b.zone)}–${formatTime(s.end,b.zone)}`;
  // A pointer's short cut: the day's own button opens everything the lines say, so a keyboard has one stop per day.
  const line=(shown:Shown|null,words:string,more:string,tip:string,go:()=>void,bad=false,cls='',wanting=false):Line=>{
    const n=el('button',{type:'button',class:`wl-line ${bad?'bad':''} ${cls}`.trim(),tabindex:-1,'data-tip':tip,'aria-label':tip},
      shown?.icon()?el('span',{class:`wl-ico duty-${shown.hue}`,'aria-hidden':'true'},shown.icon()):null,el('b',{class:'truncate'},words),more?el('span',{class:/^\+/.test(more)?'wl-more':'wl-more truncate'},more):null);
    n.addEventListener('click',e=>{e.stopPropagation();go();});return {node:n,urgent:bad||wanting};};
  const youLine=(l:Line,who:readonly string[])=>{if(me&&who.includes(me))markYou(key,l.node);return l;};
  /** The session to say first: one that must be fixed, else one with an open place. */
  const worst=(list:readonly Row[])=>list.find(s=>facts.of(s).state==='fix')||list.find(s=>facts.of(s).trouble);
  const groupLines=(day:string,list:Row[]):Line[]=>b.groups(list).map(({shown,sessions})=>{
    const live=sessions.filter(s=>facts.of(s).state!=='closed'),bad=worst(live),must=!!bad&&facts.of(bad).state==='fix',who=people(live),t=facts.tally(live);
    const said=bad?`${b.duty(bad).name} ${times(bad)}: ${troubleOn(b,facts.of(bad))}`:live.length?who.map(b.fullName).join(', ')||'No one yet':'Closed';
    const tip=[shown.name,said,t.need?`${t.have} of ${t.need} places filled`:''].filter(Boolean).join(' · ');
    const go=()=>bad?b.open('session',String(bad.id),list.map(s=>String(s.id))):live.length===1?b.open('session',String(live[0].id)):b.open('day',day);
    if(!live.length)return line(shown,'Closed','',tip,go,false,'closed');
    if(o.cells==='counts')return line(shown,shown.name,t.need?`${t.have}/${t.need}`:String(live.length),tip,go,must,bad&&!must?'short':'',!!bad);
    if(o.cells==='codes')return line(shown,[...new Set(live.map(s=>dutyCode(s.type_snapshot)))].join(' '),'',tip,go,must,bad&&!must?'short':'',!!bad);
    return bad?line(shown,troubleOn(b,facts.of(bad)),'',tip,go,must,must?'':'short',true):youLine(line(shown,who.length?b.name(who[0]):'No one yet',who.length>1?`+${who.length-1}`:'',tip,go),who);
  });
  const different=(list:Row[]):Line[]=>{
    const group=new Map(b.groups(list).flatMap(g=>g.sessions.map(s=>[s,g.shown] as const))),of=(s:Row)=>group.get(s)||b.duty(s),out:Line[]=[];
    const say=(s:Row,words:string,bad=false,cls='')=>out.push(line(of(s),words,of(s).name,`${of(s).name} · ${b.duty(s).name} ${times(s)} · ${words}`,()=>b.open('session',String(s.id)),bad,cls));
    for(const s of list){const f=facts.of(s);if(f.trouble)say(s,troubleOn(b,f),f.state==='fix',f.state==='fix'?'':'short');}
    for(const s of list){const f=facts.of(s),usual=o.usual?.(s);
      if(f.state==='closed')say(s,'Closed',false,'closed');
      else if(usual&&`${usual.start}–${usual.end}`!==times(s))say(s,times(s));}
    return out;};
  const groupMarks=(day:string,list:Row[])=>el('div',{class:'wl-marks'},...b.groups(list).map(({shown,sessions})=>{
    const bad=worst(sessions),t=facts.tally(sessions),tip=`${shown.name} · ${bad?troubleOn(b,facts.of(bad)):t.need?`${t.have} of ${t.need} places filled`:plural(sessions.length,'session')}`;
    const n=el('button',{type:'button',class:`wl-mark duty-${shown.hue}${!bad?'':facts.of(bad).state==='fix'?' bad':' short'}`,tabindex:-1,'data-tip':tip,'aria-label':tip},shown.icon()||shown.name.slice(0,2));
    n.addEventListener('click',e=>{e.stopPropagation();if(bad)b.open('session',String(bad.id));else b.open('day',day);});return n;}));
  cells.forEach((day,at)=>{
    if(!day){
      // Of the month before or after: said quietly, opens like any other day.
      const out=o.around&&heads.length===7?addDays(b.days[0],at-cells.indexOf(b.days[0])):'';
      if(!out){root.append(el('span',{class:'wl-blank','aria-hidden':'true'}));return;}
      const list=o.around!(out),n=el('button',{type:'button',class:'wl-day wl-out',tabindex:-1,'data-day':out,'aria-label':`${formatDate(out,b.zone)}, ${list.length?plural(list.length,'session'):'another month'}`},el('b',{class:'wl-day-no'},dayNumber(out)),...keepLines(list.length?groupLines(out,list):[],MONTH_LINES[b.density],()=>false).shown.map(l=>{const line=el('span',{class:'wl-line'},...l.node.childNodes);return line;}));
      n.addEventListener('click',()=>b.go(out,'month'));root.append(n);return;}
    const list=byDay.get(day)||[],t=facts.tally(list),fix=facts.toFix(list),marks=b.data.date_set_markers?.[day],away=b.heads.away?b.away?.(day)||0:0,wish=b.heads.wish?b.wishes?.(day)||0:0;
    const words=[formatDate(day,b.zone),day===b.today?'today':'',marks?.length?dateMarkWords(marks):'',list.length?plural(list.length,'session'):'nothing planned',t.need?`${t.have} of ${t.need} places filled`:'',fix?`${fix} to fix`:'',away?`${away} away`:'',wish?plural(wish,'staff wish','staff wishes'):''].filter(Boolean).join(', ');
    const head=el('button',{type:'button',class:'wl-day-head','data-day':day,'data-details':'day:'+day,'aria-label':words,...(day===b.today?{'aria-current':'date'}:{})},
      el('b',{class:'wl-day-no'},dayNumber(day)),b.heads.trouble?fixCount(key,fix,true):null,el('span',{class:'grow'}),dayCount(key,'away',away),dayCount(key,'wish',wish));
    buttons.set(day,head);
    const card=el('div',{class:`wl-day${isWeekend(day)&&b.shadeWeekends?' weekend':''}${fix?' bad':''}${day===b.today?' today':''}`},head,dateMarks(marks));
    if(isWeekend(day)&&b.shadeWeekends)markWeekend(key,card);
    if(day===b.today)markToday(key,card);
    if(o.show==='marks')card.append(groupMarks(day,list));
    else{
      const {shown,hidden}=keepLines(o.show==='diff'?different(list):groupLines(day,list),o.whole?Infinity:MONTH_LINES[b.density],l=>l.urgent);
      card.append(...shown.map(l=>l.node));
      if(hidden.length){const more=overflowMore(hidden.length,['line','lines'],{of:`on ${formatDate(day,b.zone)}`,action:'open the day',cls:'wl-line wl-rest',as:'button'});
        more.tabIndex=-1;more.addEventListener('click',e=>{e.stopPropagation();b.open('day',day,b.days);});card.append(more);}
    }
    if(b.heads.count&&t.need)card.append(el('small',{class:'wl-fill'+(t.short?' short':''),'aria-hidden':'true'},`${t.have}/${t.need}`));
    // The whole card is the pointer's target; its button is the one a keyboard and a screen reader meet.
    card.addEventListener('click',()=>b.open('day',day,b.days));
    head.addEventListener('click',e=>{e.stopPropagation();b.open('day',day,b.days);});
    head.addEventListener('dblclick',()=>b.go(day,'week'));
    root.append(card);
  });
  dayKeys(root,buttons,b.weekStart,b.days.includes(b.today)?b.today:b.days[0],day=>{announce(formatDate(day,b.zone));b.go(day,'month');});
  host.replaceChildren(root);
}
