/** Month: a calendar of day cards. Each day says who leads each group (or what is wrong there), only what stands out, or
 *  one mark per group, as the view chooses. A day opens its details; a line opens the session it is about. */
import {bidi,el,formatDate,formatTime,hoverCard,icon,keepFocus,nameByShown,plural,announce,type Child} from './dom.js';
import {savingMark} from './loading.js';
import {overflowMore} from './dom.js';
import {addDays,isClosed,isWeekend,outsideWords} from './planner_logic.js';
import {drawnPeople,markToday,markWeekend,ownDutyNotice,uncountedNote,weekRowLabel} from './planner_week.js';
import {tag} from './planner_rules.js';
import {clashMark} from './double_booking.js';
import {openMarkerFrom} from './issue_marker.js';
import {dayCard,dayEntries,dressSessions,issuesMark,markAdded,markMore,markGone,openMark,outsideDraft,proposedOn,wishStar,withMenu,markAround} from './schedule_dress.js';
import {dateMarks,dateMarkWords} from './date_sets.js';
import {dutyCode,ITEM_DRAWS,itemParts,itemWords,propertiesOf,shiftPlace,type PropKey} from './schedule_item.js';
import type {ViewProperty} from './generated.js';
import {checksShown,factsOf,ownAway,placesQuiet,placesWords,planningShown,markYou,troublesOn,lockOf,lockWords,waitOf,waitWords,dayNumber,weekdayOf,weekdayName,fixCount,dayCount,awaySign,dayKeys,type LayoutBoard,type Shown} from './schedule_layout.js';
import {troubleWords,type SessionFacts} from './schedule_facts.js';
import {deepEqual,diffScheduleData,displayedNameChangedShiftIds,registerSchedulePatcher} from './schedule_patch.js';
import {rowsWithSaving,withSaving} from './saving_shown.js';
import type {Row} from './types.js';

export type MonthShow='names'|'diff'|'marks'|'rows';
export interface MonthOptions{/** On paper: every line, none behind "+N more". */whole?:boolean;show:MonthShow;/** The view's own properties. */props?:ViewProperty[]|null;cells:'names'|'codes'|'counts';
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
type Line={sessions:readonly Row[];urgent:boolean;draw:()=>HTMLElement};
/** The properties a line of one session can say beside its name; the marks and open places are drawn, not written. */
const WRITTEN=new Set<PropKey>([...ITEM_DRAWS.pill].filter(k=>!['label','lead','overtime','supervisor','open','rule'].includes(k)));

export function monthLayout(host:HTMLElement,b:LayoutBoard,o:MonthOptions):void{
  let rawB=b;
  b={...b,data:withSaving(b.data),sessions:rowsWithSaving(b.sessions,String(b.data.workspace.id))};
  let facts=factsOf(b),byDay=facts.byDay(b.sessions),shows=b.shows||(()=>true);
  const key=b.legend,{heads,cells}=monthCells(b.days,b.weekStart),buttons=new Map<string,HTMLElement>(),dayCards=new Map<string,HTMLElement>();
  const weekHeads:{row:(string|null)[];node:HTMLElement}[]=[],outDays:string[]=[];
  const root=el('div',{class:`wl-month ${b.density}`,role:'group','aria-label':'Month'}),props=o.props?.length?propertiesOf(o.props,'pill'):null;
  root.style.setProperty('--cols',String(Math.max(1,heads.length)));
  root.append(el('span',{class:'wl-month-head','aria-hidden':'true'}));
  for(const d of heads)root.append(el('span',{class:'wl-month-head','aria-hidden':'true'},weekdayName(d)));
  const me=String(b.ctx.me.person_id||'');
  let groupsAll=b.groupLabel?b.groups(b.sessions).map(g=>g.shown):[];
  const idleOn=(list:readonly Row[])=>{const on=new Set(b.groups(list).map(g=>g.shown.key));return groupsAll.filter(g=>!on.has(g.key)).map(g=>g.name);};
  /** The reader first, then team leads. */
  const people=(list:readonly Row[])=>{const seen=new Set<string>();
    return list.flatMap(s=>[...drawnPeople(s).shown].sort((x,y)=>Number(String(y.person_id)===me)-Number(String(x.person_id)===me)||Number(!!y.team_lead)-Number(!!x.team_lead))).map(p=>String(p.person_id)).filter(p=>!seen.has(p)&&!!seen.add(p));};
  const times=(s:Row)=>`${formatTime(s.start,b.zone)}–${formatTime(s.end,b.zone)}`;
  interface Said{tip:string;/** Drawn before the words, which it completes. */sign?:HTMLElement|null;/** The day has this one to fix, and its head says so: no second sign, unless it counts more than one. */told?:boolean;go:()=>void;/** What the line stands for. */sessions:readonly Row[];person?:string;bad?:boolean;cls?:string;/** Kept on the card when it is full. */wanting?:boolean;/** Open places its words do not name, and closed sessions it stands for beside the others. */open?:number;closed?:number;marks?:readonly (HTMLElement|null)[];/** Proposal preview line: never a drop target. */preview?:boolean;
    /** Reuse the group's count of sessions awaiting a check. */old?:number;mark?:(n:HTMLElement)=>void;
    /** When the reader's own duties here run: never cut, whatever else gives way; and what is wrong with them, in full under it. */times?:readonly string[];notice?:string}
  // A pointer finds every line; the keyboard has one stop per day, then the lines of that day with Tab.
  const savingBadge=(sessions:readonly Row[]):HTMLElement|null=>{
    const state=sessions.some(s=>s.saving==='unconfirmed')?'unconfirmed':sessions.some(s=>s.saving)?'saving':'';
    if(!state)return null;
    const n=state==='unconfirmed'
      ?el('span',{class:'save-mark failed',role:'status','aria-live':'polite'},icon('alert'),el('span',{},'Not confirmed'))
      :savingMark('Saving…');
    if(state!=='unconfirmed'){n.setAttribute('role','status');n.setAttribute('aria-live','polite');}
    n.classList.add('wk-saving');
    return n;
  };
  type Words=string|{text:string;name?:string;nodes?:Child[]};
  const textOf=(w:Words)=>typeof w==='string'?w:w.text;
  const nameWord=(text:string):Words=>({text,name:text});
  const wordEl=(w:Words)=>{
    if(!w)return null;
    if(typeof w==='string')return el('b',{class:'truncate'},w);
    if(w.name!==undefined)return el('b',{},el('bdi',{class:'truncate'},w.name));
    return el('b',{class:'truncate'},...(w.nodes||[]));
  };
  const line=(shown:Shown,words:Words,more:string,x:Said):Line=>{
    const saving=savingBadge(x.sessions),plainWords=textOf(words),old=saving?0:x.old??facts.tally(x.sessions).old;
    const locks=lockWords(b,x.sessions),waits=saving?'':waitWords(b,old);if(locks&&!x.tip.toLowerCase().includes(locks))x={...x,tip:`${x.tip} · ${locks}`};if(waits)x={...x,tip:`${x.tip} · ${waits}`,wanting:true};
    // Marks register with the key even on a crowded day. Defer the rest until keepLines has picked the visible buttons.
    const open=x.open&&shows('open')?openMark(b,x.open):null,lock=lockOf(b,x.sessions),status=saving||waitOf(b,old);
    const button=()=>el('button',{type:'button',class:`wl-line ${x.bad?'bad':''} ${x.cls||''}`.trim(),tabindex:-1,...(b.hooks?{'data-ctip':plainWords||x.times?.join(', ')}:{'data-tip':x.tip})});
    const dress=(n:HTMLElement)=>dressSessions(b,n,x.sessions,{person:x.person,title:shown.name});
    // Published sessions receive their key entry from dressSessions itself.
    const context=b.hooks&&x.sessions[0]?.context,stamped=context?dress(button()):x.mark?button():null;
    const issues=!saving&&b.hooks&&(props||x.sessions.some(s=>facts.of(s).state==='fix'))?issuesMark(b,x.sessions,shown.name||plainWords,{inside:true,person:x.person}):null;
    if(stamped)x.mark?.(stamped);
    const draw=()=>{
      const n=stamped||button(),glyph=shown.icon();
      const parts=[glyph?el('span',{class:`wl-ico duty-${shown.hue}`,'aria-hidden':'true'},glyph):null,x.sign,wordEl(words),x.times?.length?el('span',{class:'wl-at'},...x.times.map(t=>el('span',{},t))):null,more?(/^\+|^\d+(?:\/\d+)?$/.test(more)?el('span',{class:'wl-more'},more):el('bdi',{class:'wl-more truncate'},more)):null,...(x.marks||[]),x.closed?el('span',{class:'wl-more'},`${x.closed} closed`):null,open,lock,status,x.notice?el('span',{class:'wl-notice'},x.notice):null];
      const menu=context?n.children[0]:null;  // dressSessions may already have appended a menu on a published line
      for(const part of parts)if(part)menu?menu.before(part):n.append(part);
      n.addEventListener('click',e=>{e.stopPropagation();x.go();});
      if(!context)dress(n);
      const one=x.sessions.length===1?x.sessions[0]:null;
      if(!x.preview&&b.hooks?.editable&&!b.hooks.open&&one&&!one.locked&&!one.saving&&!isClosed(one)&&!one.context&&!n.matches('.draggable[data-assignment]')&&hasOpenPlace(one))n.dataset.moveTarget='1';
      // The day says its Could improve once; a view that chose its own properties has them on every line too.
      if(issues&&!(x.told&&!issues.querySelector('.iss-n'))){n.append(issues);openMarkerFrom(n);}
      nameByShown(n,x.tip);
      // Two places at once: its own small window, where one of the two can be cancelled.
      const clash=b.hooks&&x.sessions.map(s=>clashMark(s,()=>b.hooks!.refresh(),()=>b.hooks!.live?.().shifts.find(y=>y.id===s.id)||s)).find(Boolean);
      return clash?el('div',{class:'wl-with'},n,clash):n;
    };
    return {sessions:x.sessions,urgent:!!(x.bad||x.wanting),draw};};
  /** The session to say first: one that must be fixed, else one with an open place. */
  const worst=(list:readonly Row[])=>list.find(s=>facts.of(s).state==='fix')||list.find(s=>{const t=facts.of(s).trouble;return !!t&&(t.kind!=='open'||shows('open'));});
  /** What the view's own properties write on a line of one session, in their order. */
  const written=(s:Row,person='')=>props?itemWords(itemParts(b.ctx,s,person,b.zone,props,{only:WRITTEN})).join(' · '):'';
  const namesLine=(shown:Shown,live:Row[],who:string[],tip:string,go:()=>void,closed:number,out:number,old:number):Line=>{
    const first=who[0],on=live.filter(s=>(s.participants as Row[]).some(p=>String(p.person_id)===first)),p=on.flatMap(s=>s.participants as Row[]).find(x=>String(x.person_id)===first),you=!!me&&first===me;
    const star=p?wishStar(b,p):null,rest=who.length>1?`+${who.length-1}`:'',said=[p?.team_lead?'team lead':'',p?.overtime?'overtime':'',star?.words||''].filter(Boolean);
    // Your own duty says when and where, as it does everywhere else; beside colleagues their number stands instead of the
    // place. Its ring says "You", so your name is in the tip and on paper only: the times need the room.
    const noticeOf=(s:Row)=>ownDutyNotice(s,me,!!s.context||b.data.workspace.status==='published'),unique=(all:string[])=>[...new Set(all.filter(Boolean))].join(' · ');
    const own=you?on.map(s=>[noticeOf(s),times(s),shiftPlace(b.ctx,s)].filter(Boolean).join(' · ')).join(', '):'';
    return line(shown,you&&!o.whole?'':first?nameWord(b.name(first)):'No one yet',[you?rest&&!o.whole?'':unique(on.map(s=>shiftPlace(b.ctx,s))):(live.length===1?written(live[0],first||''):''),rest].filter(Boolean).join(' · '),{tip:[tip,own,...said].filter(Boolean).join(' · '),go,sessions:live,closed,old,person:live.length===1&&who.length===1?first:undefined,...(you?{mark:n=>markYou(key,n),times:on.map(times),notice:unique(on.map(noticeOf))}:{}),
      marks:[p?.team_lead&&shows('lead')&&(props||live.length===1)?key.tag('lead'):null,p?.overtime&&shows('overtime')?key.tag('ot'):null,star?.mark||null,out?uncountedNote(key,out):null]});};
  const openOf=(s:Row)=>{const f=facts.of(s);return placesQuiet(b,f)?0:f.open;};
  const hasOpenPlace=(s:Row)=>{if(openOf(s)>0)return true;if(b.data.workspace.validation)return false;
    const reqs=(s.type_snapshot?.definition?.requirements||[]) as Row[];
    return reqs.reduce((m,r)=>Math.max(m,Number(r.minimum||0)),0)>((s.participants||[]) as Row[]).length;};
  /** Everything wrong on these sessions, each named; how many places are open; how many of them are closed. */
  const wrongOn=(list:readonly Row[])=>{const live=list.filter(s=>facts.of(s).state!=='closed'),closed=list.length-live.length,open=live.reduce((n,s)=>n+openOf(s),0);
    return {live,closed,open,said:live.filter(s=>facts.of(s).trouble).map(s=>`${b.duty(s).name} ${times(s)}: ${troublesOn(b,facts.of(s))}`).join('; ')};};
  /** The one line's words: the worst, or all the open places when that is all there is. */
  const troubleWord=(f:SessionFacts):Words=>{
    const t=f.trouble;if(!t)return '';
    const text=troubleWords(t,b.name,b.ctx.me.person_id);
    switch(t.kind){
      case 'away':return t.own&&t.person===me?text:{text,nodes:[el('bdi',{},b.name(t.person)),' away']};
      case 'clash':return t.person?{text,nodes:[el('bdi',{},b.name(t.person)),' in two places']}:text;
      case 'rule':return nameWord(text);
      default:return text;
    }
  };
  const leads=(bad:Row,open:number):Words=>facts.of(bad).trouble!.kind==='open'?`${open} open`:troubleWord(facts.of(bad));
  /** Somebody else away: the key's sign for it before the name, which stays whole; the word is in the tip and the panel. */
  const awayLead=(bad:Row|undefined)=>{const t=bad&&facts.of(bad).trouble;return t?.kind==='away'&&!(t.own&&t.person===me)?{words:nameWord(b.name(t.person)),sign:awaySign(key)}:null;};
  const groupLines=(day:string,list:Row[]):Line[]=>b.groups(list).flatMap(({shown,sessions})=>{
    const {live,closed,open,said:wrongs}=wrongOn(sessions),bad=worst(live),must=!!bad&&facts.of(bad).state==='fix',who=bad?[]:people(live),t=facts.tally(live);
    const said=bad?wrongs:live.length?who.map(b.fullName).join(', ')||'No one yet':'Closed';
    const quietCount=live.some(s=>ownAway(b,facts.of(s)))&&!b.hooks?.editable;  // beside your own absence only who plans reads how many places are filled
    const tip=[shown.name,said,quietCount?'':placesWords(b,t,live),closed&&live.length?`${closed} closed`:''].filter(Boolean).join(' · ');
    const go=()=>bad?b.open('session',String(bad.id),list.map(s=>String(s.id))):live.length===1?b.open('session',String(live[0].id)):b.open('day',day);
    const more=b.hooks?.proposal?live.flatMap(s=>proposed(s,shown)):[];
    if(!live.length)return [line(shown,'Closed','',{tip,go,cls:'closed',sessions})];
    const away=awayLead(bad),wrong:Said={tip,go,sessions:live,old:t.old,bad:must,cls:bad&&!must?'short':'',wanting:!!bad,closed,open:bad&&facts.of(bad).trouble!.kind!=='open'?open:0};
    const out=live.reduce((n,s)=>n+Number(s.uncounted_people||0),0);if(out)wrong.marks=[uncountedNote(key,out)];
    if(o.cells==='counts')return [line(shown,nameWord(shown.name),planningShown(b)&&t.need?`${t.have}/${t.need}`:String(live.length),wrong),...more];
    if(o.cells==='codes')return [line(shown,nameWord([...new Set(live.map(s=>dutyCode(s.type_snapshot)))].join(' ')),'',wrong),...more];
    return [bad?line(shown,away?.words||leads(bad,open),ownAway(b,facts.of(bad))?`${times(bad)} · ${shiftPlace(b.ctx,bad)}`:live.length===1?written(bad):'',{...wrong,sign:away?.sign,told:must&&b.heads.trouble&&facts.toFix(byDay.get(day)||[])===1}):namesLine(shown,live,who,tip,go,closed,out,t.old),...more];
  });
  /** With an auto-schedule proposal shown: who it adds to a session, and who it takes off. */
  const proposed=(s:Row,shown:Shown):Line[]=>{const {adds,gone}=proposedOn(b,s);if(!adds.length&&!gone.size)return [];
    const say=(words:Words,tip:string,mark:(n:HTMLElement)=>void)=>line(shown,words,'',{tip:`${tip} · ${b.duty(s).name} ${times(s)}`,go:()=>b.open('session',String(s.id)),sessions:[s],wanting:true,preview:true,mark});
    return [...(s.participants as Row[]).filter(p=>gone.has(String(p.id))).map(p=>say(nameWord(b.name(String(p.person_id))),`${b.fullName(String(p.person_id))}: proposed removal`,n=>markGone(key,n))),
      ...adds.map(id=>say({text:'+ '+b.name(id),nodes:['+ ',el('bdi',{},b.name(id))]},`Proposed: ${b.fullName(id)}`,n=>markAdded(key,n)))];};
  const different=(list:Row[]):Line[]=>{
    const group=new Map(b.groups(list).flatMap(g=>g.sessions.map(s=>[s,g.shown] as const))),of=(s:Row)=>group.get(s)||b.duty(s),out:Line[]=[];
    const say=(s:Row,words:Words,bad=false,cls='',all=textOf(words),open=0)=>out.push(line(of(s),words,of(s).name,{tip:`${of(s).name} · ${b.duty(s).name} ${times(s)} · ${all}`,go:()=>b.open('session',String(s.id)),sessions:[s],bad,cls,open}));
    for(const s of list){const f=facts.of(s),waits=f.old?waitWords(b,1):'';if(f.trouble)say(s,troubleWord(f),f.state==='fix',f.state==='fix'?'':'short',troublesOn(b,f),f.trouble.kind==='open'?0:openOf(s));else if(waits)say(s,waits[0].toUpperCase()+waits.slice(1));}
    for(const s of list){const f=facts.of(s),usual=o.usual?.(s);
      if(f.state==='closed')say(s,'Closed',false,'closed');
      else if(usual&&`${usual.start}–${usual.end}`!==times(s))say(s,times(s));
      else if(!f.trouble&&!f.old&&lockWords(b,[s]))say(s,'Locked');
      out.push(...proposed(s,of(s)));}
    return out;};
  const groupMarks=(day:string,list:Row[])=>el('div',{class:'wl-marks'},...b.groups(list).map(({shown,sessions})=>{
    const bad=worst(sessions),t=facts.tally(sessions),{closed,live,said}=wrongOn(sessions),wrongs=live.reduce((n,s)=>n+facts.of(s).troubles.length,0),locks=lockWords(b,sessions),tip=`${shown.name} · ${bad?said:placesWords(b,t,live)||[live.length?plural(live.length,'session'):'',closed?`${closed} closed`:''].filter(Boolean).join(' · ')}${closed&&(bad||t.need)?` · ${closed} closed`:''}${locks?' · '+locks:''}${t.old&&waitWords(b,t.old)?' · '+waitWords(b,t.old):''}`;
    const n=el('button',{type:'button',class:`wl-mark duty-${shown.hue}${!bad?'':facts.of(bad).state==='fix'?' bad':' short'}`,tabindex:-1,...(b.hooks?{}:{'data-tip':tip})},shown.icon()||bidi(shown.name.slice(0,2)),wrongs>1?el('span',{class:'iss-n','aria-hidden':'true'},String(wrongs)):null,lockOf(b,sessions),waitOf(b,t.old));nameByShown(n,tip);
    n.addEventListener('click',e=>{e.stopPropagation();if(bad)b.open('session',String(bad.id));else b.open('day',day);});return dressSessions(b,n,sessions,{title:shown.name});}));
  /** The week a row of days is: its number and dates, and a way to open it. */
  const weekHead=(row:(string|null)[])=>{
    const days=row.filter((d):d is string=>!!d);if(!days.length)return el('span',{class:'wl-month-week'});
    const [number,dates]=weekRowLabel(days).split(' · '),list=days.flatMap(d=>byDay.get(d)||[]),idle=list.length?idleOn(list):[],none=list.length||!b.sessions.length?'':b.hooks?.mine||b.hooks?.personOnly?'No duties':'No sessions';
    const tip=[`${number}, ${dates}`,none,idle.length?`${idle.length} without sessions: ${idle.slice(0,6).join(', ')}${idle.length>6?` and ${idle.length-6} more`:''}`:''].filter(Boolean).join(' · ');
    const n=el(o.whole?'span':'button',{...(o.whole?{}:{type:'button','data-tip':tip+' · open the week'}),class:'wl-month-week'},el('b',{},number),el('small',{},dates));  // its empty days show that nothing is planned: said in its name only
    if(!o.whole)nameByShown(n,tip+'. Open the week').addEventListener('click',()=>b.go(days[0],'week'));return n;};
  const buildDayCard=(day:string):HTMLElement=>{
    const list=byDay.get(day)||[],t=facts.tally(list),fix=checksShown(b)?facts.toFix(list):0,marks=b.data.date_set_markers?.[day],away=b.heads.away?b.away?.(day)||0:0,wish=b.heads.wish?b.wishes?.(day)||0:0,outside=outsideDraft(b,day);
    const words=[formatDate(day,b.zone),day===b.today?'today':'',outsideWords(b.data,day),marks?.length?dateMarkWords(marks):'',list.length?plural(list.length,'session'):'nothing planned',placesWords(b,t,list),fix?`${fix} to fix`:'',waitWords(b,t.old),away?`${away} away`:'',wish?plural(wish,'staff wish','staff wishes'):''].filter(Boolean).join(', ');
    const head=el('button',{type:'button',class:'wl-day-head','data-day':day,'data-details':'day:'+day,...(day===b.today?{'aria-current':'date'}:{})},
      el('b',{class:'wl-day-no'},dayNumber(day)),b.heads.trouble&&!b.hooks?fixCount(key,fix,true):null,waitOf(b,t.old),el('span',{class:'grow'}),dayCount(key,'away',away),dayCount(key,'wish',wish));
    buttons.set(day,nameByShown(head,words));
    const card=el('div',{class:`wl-day${isWeekend(day)&&b.shadeWeekends?' weekend':''}${fix?' bad':''}${day===b.today?' today':''}`,...(b.hooks?.editable&&!b.hooks.open?{'data-drop-sessions':list.map(s=>String(s.id)).join(' ')}:{})},el('div',{class:'wl-day-top'},head,b.heads.trouble?issuesMark(b,list,formatDate(day,b.zone),{words:true}):null),dateMarks(marks));
    if(b.hooks){
      if(!outside)tag(head,{kind:'day',day,days:[day],label:formatDate(day,b.zone),shifts:list.map(s=>String(s.id))},{own:true});
      hoverCard(head,()=>{const cur=byDay.get(day)||[];return dayCard(b,day,cur,{away:b.heads.away?b.away?.(day)||0:0,idle:idleOn(cur)});},400);
      const entries=()=>dayEntries(b,day,byDay.get(day)||[]),label='Actions for '+formatDate(day,b.zone);
      withMenu(b,head,label,entries);
      card.addEventListener('contextmenu',e=>{if(!b.hooks!.menu)return;e.preventDefault();head.dispatchEvent(new MouseEvent('contextmenu',{cancelable:true}));});
    }
    markAround(b,card,day);
    if(isWeekend(day)&&b.shadeWeekends)markWeekend(key,card);
    if(day===b.today)markToday(key,card);
    if(o.show==='marks')card.append(groupMarks(day,list));
    else{
      const {shown,hidden}=keepLines(o.show==='diff'?different(list):groupLines(day,list),o.whole?Infinity:MONTH_LINES[b.density],l=>l.urgent);
      card.append(...shown.map(l=>l.draw()));
      if(hidden.length){const more=overflowMore(hidden.length,['line','lines'],{of:`on ${formatDate(day,b.zone)}`,action:'open the day',cls:'wl-line wl-rest',as:'button'});
        const rest=new Set(hidden.flatMap(l=>l.sessions.map(s=>String(s.id))));
        more.dataset.session=[...rest].join(' ');
        markMore(b,more,list.filter(s=>rest.has(String(s.id))),formatDate(day,b.zone));
        more.tabIndex=-1;more.addEventListener('click',e=>{e.stopPropagation();b.open('day',day,b.days);});card.append(more);}
    }
    if(b.heads.count&&placesWords(b,t,list))card.append(el('small',{class:'wl-fill'+(t.short?' short':''),'aria-hidden':'true'},`${t.have}/${t.need}`));
    // The whole card is the pointer's target; its button is the one a keyboard and a screen reader meet.
    card.addEventListener('click',()=>b.open('day',day,b.days));
    head.addEventListener('click',e=>{e.stopPropagation();b.open('day',day,b.days);});
    head.addEventListener('dblclick',()=>b.go(day,'week'));
    dayCards.set(day,card);
    return card;
  };
  const colsPerRow=Math.max(1,heads.length);
  cells.forEach((day,at)=>{
    if(at%colsPerRow===0){const row=cells.slice(at,at+colsPerRow),wh=weekHead(row);weekHeads.push({row,node:wh});root.append(wh);}
    if(!day){
      // Of the month before or after: said quietly, opens like any other day.
      const out=o.around&&heads.length===7?addDays(b.days[0],at-cells.indexOf(b.days[0])):'';
      if(!out){root.append(el('span',{class:'wl-blank','aria-hidden':'true'}));return;}
      outDays.push(out);
      const list=o.around!(out),n=el('button',{type:'button',class:'wl-day wl-out',tabindex:-1,'data-day':out},el('b',{class:'wl-day-no'},dayNumber(out)),...keepLines(list.length?groupLines(out,list):[],MONTH_LINES[b.density],()=>false).shown.map(l=>{const node=l.draw(),line=el('span',{class:'wl-line'},...[...(node.matches('.wl-line')?node:node.querySelector('.wl-line')!).childNodes].filter(x=>!(x instanceof Element&&x.matches('.pchip-more,.iss-mark'))));return line;}));
      nameByShown(n,`${formatDate(out,b.zone)}, ${list.length?plural(list.length,'session'):'another month'}`).addEventListener('click',()=>b.go(out,'month'));root.append(n);return;}
    root.append(buildDayCard(day));
  });
  dayKeys(root,buttons,b.weekStart,b.days.includes(b.today)?b.today:b.days[0],day=>{announce(formatDate(day,b.zone));b.go(day,'month');});
  // Tab goes on from the day in focus to its own lines, and past them to what follows the month.
  let near:HTMLElement|null=null;
  root.addEventListener('focusin',e=>{const card=(e.target as HTMLElement).closest<HTMLElement>('.wl-day:not(.wl-out)');if(!card||card===near)return;
    for(const [c,at] of [[near,-1],[card,0]] as const)for(const n of c?.querySelectorAll<HTMLElement>('.wl-line,.wl-mark,.iss-mark:is(button),.clash-mark')||[])n.tabIndex=at;near=card;});
  for(const n of root.querySelectorAll<HTMLElement>('.wl-day :is(button.iss-mark,.clash-mark)'))n.tabIndex=-1;
  host.replaceChildren(root);
  type PreparedMonthPatch={
    expectedB:LayoutBoard;baseB:LayoutBoard;no:MonthOptions;nb:LayoutBoard;
    nextFacts:ReturnType<typeof factsOf>;nextByDay:Map<string,Row[]>;nextGroupsAll:Shown[];
    affectedDays:Set<string>;affectedWeeks:number[];savingOnly:boolean;
  };
  const applyMonthPlan=(plan:PreparedMonthPatch):boolean=>{
    if(!root.isConnected||b!==plan.expectedB)return false;
    // Commit state with the existing live legend so newly added marks update it in place.
    rawB=plan.baseB;b={...plan.nb,legend:key};o=plan.no;facts=plan.nextFacts;byDay=plan.nextByDay;shows=b.shows||(()=>true);groupsAll=plan.nextGroupsAll;
    for(const d of plan.affectedDays){
      const oldCard=dayCards.get(d)!,oldHead=buttons.get(d),tab=oldHead?.tabIndex??-1,wasNear=near===oldCard;
      const newCard=buildDayCard(d),newHead=buttons.get(d);
      if(newHead)newHead.tabIndex=tab;
      if(wasNear){
        near=newCard;
        for(const n of newCard.querySelectorAll<HTMLElement>('.wl-line,.wl-mark,.iss-mark:is(button),.clash-mark'))n.tabIndex=0;
      }else{
        for(const n of newCard.querySelectorAll<HTMLElement>(':is(button.iss-mark,.clash-mark)'))n.tabIndex=-1;
      }
      keepFocus(oldCard,()=>oldCard.replaceWith(newCard));
    }
    if(!plan.savingOnly)for(const idx of plan.affectedWeeks){
      const entry=weekHeads[idx],oldWh=entry.node,newWh=weekHead(entry.row);
      entry.node=newWh;
      keepFocus(oldWh,()=>oldWh.replaceWith(newWh));
    }
    return true;
  };
  let preparedMonth:PreparedMonthPatch|null=null;
  if(!o.whole)registerSchedulePatcher(host,(raw)=>{
    const next=raw as {savingOnly?:boolean;board?:LayoutBoard;options?:MonthOptions;dryRun?:boolean;planOut?:{commit?:()=>boolean}}|null|undefined;
    if(!next||!root.isConnected||o.whole||next.options?.whole)return false;
    const baseB=next.savingOnly?rawB:next.board!,no=next.savingOnly?o:next.options!;
    const nb:LayoutBoard={...baseB,data:withSaving(baseB.data),sessions:rowsWithSaving(baseB.sessions,String(baseB.data.workspace.id))};
    if(!next.dryRun&&!next.savingOnly&&preparedMonth
      &&preparedMonth.expectedB===b&&preparedMonth.baseB===baseB&&preparedMonth.no===no
      &&preparedMonth.nb.data===nb.data
      &&preparedMonth.nb.sessions.length===nb.sessions.length
      &&preparedMonth.nb.sessions.every((s,i)=>s===nb.sessions[i])){
      const p=preparedMonth;
      preparedMonth=null;
      return applyMonthPlan(p);
    }
    preparedMonth=null;
    if(b.density!==nb.density||b.shadeWeekends!==nb.shadeWeekends||b.weekStart!==nb.weekStart||b.today!==nb.today||b.zone!==nb.zone||b.groupLabel!==nb.groupLabel)return false;
    if(o.show!==no.show||o.cells!==no.cells||!!b.hooks!==!!nb.hooks||b.hooks?.proposal!==nb.hooks?.proposal)return false;
    if(b.days.length!==nb.days.length||b.days.some((d,i)=>d!==nb.days[i]))return false;
    if(!deepEqual(b.heads,nb.heads)||!deepEqual(o.props||null,no.props||null))return false;
    if(!nb.sessions.length)return false;
    const diff=diffScheduleData(b.data,nb.data,b.days,b.zone);
    if(diff.structural)return false;
    const nextFacts=factsOf(nb),nextByDay=nextFacts.byDay(nb.sessions);
    const nextGroupsAll=nb.groupLabel?nb.groups(nb.sessions).map(g=>g.shown):[];
    if(groupsAll.length!==nextGroupsAll.length||groupsAll.some((g,i)=>g.key!==nextGroupsAll[i].key||g.name!==nextGroupsAll[i].name))return false;
    if(outDays.length){
      for(const od of outDays){
        const a=o.around?.(od)||[],c=no.around?.(od)||[];
        if(a.length!==c.length||a.some((s,i)=>s.id!==c[i].id||diff.changedShiftIds.has(String(s.id))))return false;
      }
    }
    const affectedDays=new Set<string>(diff.changedDays);
    for(const d of b.days){
      const prevIds=(byDay.get(d)||[]).map(s=>String(s.id)),nextIds=(nextByDay.get(d)||[]).map(s=>String(s.id));
      if(prevIds.length!==nextIds.length||prevIds.some((id,i)=>id!==nextIds[i]))affectedDays.add(d);
      if(b.heads.away&&(b.away?.(d)||0)!==(nb.away?.(d)||0))affectedDays.add(d);
    }
    if(affectedDays.size>Math.max(7,Math.floor(b.days.length*0.4)))return false;
    const peopleMap=new Map((nb.ctx.catalogues.people||[]).map(p=>[String(p.id),p]));
    const renamedShifts=displayedNameChangedShiftIds(b.sessions,nb.sessions,peopleMap,false,diff.changedShiftIds);
    if(renamedShifts.size){
      for(const od of outDays){
        if((no.around?.(od)||[]).some(s=>renamedShifts.has(String(s.id))))return false;
      }
      for(const d of b.days){
        if((nextByDay.get(d)||[]).some(s=>renamedShifts.has(String(s.id))))affectedDays.add(d);
      }
      if(affectedDays.size>Math.max(7,Math.floor(b.days.length*0.4)))return false;
    }
    const affectedWeeks:number[]=[];
    for(let i=0;i<weekHeads.length;i++){
      if(weekHeads[i].row.some(d=>d!==null&&affectedDays.has(d))){
        if(!weekHeads[i].node.isConnected)return false;
        affectedWeeks.push(i);
      }
    }
    for(const d of affectedDays)if(!dayCards.get(d)?.isConnected)return false;
    const plan:PreparedMonthPatch={expectedB:b,baseB,no,nb,nextFacts,nextByDay,nextGroupsAll,affectedDays,affectedWeeks,savingOnly:!!next.savingOnly};
    if(next.dryRun){
      if(next.planOut){
        let pending:PreparedMonthPatch|null=plan;
        next.planOut.commit=()=>{
          const p=pending;pending=null;
          return p?applyMonthPlan(p):false;
        };
      }else{
        preparedMonth=plan;
      }
      return true;
    }
    return applyMonthPlan(plan);
  });
}
