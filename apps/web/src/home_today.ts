/* Home › Today: who is on now, what is next and where the gaps are, from the one published read of today's sessions.
 * `todayModel` works everything out from that answer and the time (no DOM: tests/test_client_home_today.py); the rest
 * draws it, as a day strip per clinic on a desktop and a short list on a phone. */
import {departmentToday,el,button,icon,emptyLine,legend,plural,popover,popup,table,toLocal,formatTime,keepFocus,type Child,type Legend} from './dom.js';
import {addDays,absentFrom,isClosed} from './planner_logic.js';
import {pageReadSignal} from './api.js';
import {personRef,nameText,shownName} from './person_label.js';
import type {Row} from './types.js';

const HOUR=36e5;
/** Clinics listed before "Show all": one with a gap is never behind it. */
export const TODAY_ROWS=10;
export type TodayState='now'|'next'|'done';
/** The sessions of one clinic at one time. */
export interface TodayGroup {clinic:string;list:Row[];start:number;end:number;/** "08:00–12:00"; one that began yesterday names its day. */label:string;
  on:number;open:number;/** People assigned here who are away now, from the shared #5014 projection. */awayIds:string[];
  /** A gap that is not headcount (a lead, a skill), in the check's own words. */named:string[];short:Row[];state:TodayState;lane:number}
export interface TodayClinic {name:string;groups:TodayGroup[];lanes:number;state:TodayState;/** A gap not over yet. */gap:boolean;
  /** People assigned here who are away now, from the shared #5014 projection. */awayIds:string[];/** On duty at this moment. */people:{p:Row;s:Row}[]}
export interface TodayModel {clinics:TodayClinic[];groups:TodayGroup[];from:number;to:number;at:number;ticks:{at:number;label:string}[];
  onNow:number;next:{time:string;groups:TodayGroup[];on:number}|null;open:number;otherGaps:number;awayIds:string[];
  /** Every session still ahead has a coverage result, so "no open places" is known. */coverKnown:boolean}

/** The instant a local day starts, on a clock-change day too. */
export function localMidnight(day:string,zone:string):number{
  const wall=Date.parse(day+'T00:00:00Z'),offset=(t:number)=>Date.parse(toLocal(new Date(t).toISOString(),zone)+':00Z')-t;
  const first=wall-offset(wall);
  return wall-offset(first);
}

/** Today's published sessions at `at`. Counts are the server's staffing per session (on_duty, places_open), else the
 *  stored check's coverage; nothing is worked out for a session neither of them covers. */
export function todayModel(data:Row,today:string,zone:string,at:number):TodayModel{
  const shifts=(data.shifts as Row[]).filter(s=>!isClosed(s)).sort((a,b)=>Date.parse(a.start)-Date.parse(b.start)||Date.parse(a.end)-Date.parse(b.end));
  const day0=localMidnight(today,zone),day1=localMidnight(addDays(today,1),zone);
  const clinicOf=(s:Row)=>(s.service_ids as string[]).map(id=>data.services[id]?.name).filter(Boolean).join(' + ')||data.locations[s.location_id]?.name||s.type_snapshot.name;
  const weekday=(iso:string)=>new Intl.DateTimeFormat('en-GB',{weekday:'short',timeZone:zone}).format(new Date(iso));
  const label=(s:Row)=>(toLocal(s.start,zone).slice(0,10)<today?weekday(s.start)+' ':'')+`${formatTime(s.start,zone)}–${formatTime(s.end,zone)}`;
  // Open places are headcount short of the minimum; a gap with enough people (a missing lead or skill) is named by the
  // check's first blocking finding on that session, never counted as places.
  const open=new Map<string,number>(),named=new Map<string,string>(),covered=new Set<string>();
  for(const c of (data.coverage||[]) as Row[]){covered.add(c.shift_id);if(c.status!=='gap')continue;
    const short=(Number(c.required)||0)-(Number(c.scheduled)||0);
    if(short>0)open.set(c.shift_id,Math.max(open.get(c.shift_id)||0,short));else named.set(c.shift_id,'');}
  for(const f of (data.findings||[]) as Row[])if(named.get(f.shift_id)===''&&f.severity==='error'&&f.message)named.set(f.shift_id,String(f.message));
  const places=(s:Row)=>Number(s.staffing?s.staffing.places_open:open.get(s.id)||0);
  const byKey=new Map<string,TodayGroup>();
  for(const s of shifts){
    const clinic=clinicOf(s),start=Date.parse(s.start),end=Date.parse(s.end),key=JSON.stringify([clinic,start,end]);
    let g=byKey.get(key);
    if(!g)byKey.set(key,g={clinic,list:[],start,end,label:label(s),on:0,open:0,awayIds:[],named:[],short:[],state:end<=at?'done':start<=at?'now':'next',lane:0});
    const short=places(s),participants=s.participants as Row[],awayIds=[...new Set(absentFrom(s,'published'))],awayPeople=new Set(awayIds.filter(id=>participants.some(p=>p.person_id===id)));
    const uniquePeople=new Set(participants.map(p=>p.person_id)).size;
    const rawOn=Number(s.staffing?.on_duty??uniquePeople),presentCount=uniquePeople-awayPeople.size;
    // apps/api/services/schedule_view.py sets staffing.on_duty from all unique participants; preserve a
    // pre-subtracted count when already excluding away people, otherwise remove away participants once.
    const on=rawOn>presentCount?Math.max(0,rawOn-awayPeople.size):rawOn;
    g.list.push(s);g.on+=on;g.open+=short;
    if(g.state!=='done')g.awayIds.push(...awayIds);
    if(short>0)g.short.push(s);
    else if(named.has(s.id)){g.short.push(s);const words=named.get(s.id)||'Open place';if(!g.named.includes(words))g.named.push(words);}
  }
  const groups=[...byKey.values()],ahead=groups.filter(g=>g.state!=='done');
  // The strip runs from an hour before the day's first start to its last end (midnight when a duty runs past it); a duty
  // from yesterday always keeps an hour in view.
  const first=Math.min(...groups.map(g=>g.start>=day0?g.start:g.end),at>=day0&&at<day1?at:Infinity)-HOUR;
  const last=Math.max(...groups.map(g=>g.end),at>=day0&&at<day1?at+HOUR:0);
  const from=Math.max(day0,day0+Math.floor((first-day0)/HOUR)*HOUR),to=Math.max(from+6*HOUR,Math.min(day1,day0+Math.ceil((last-day0)/HOUR)*HOUR));
  const hours=Math.round((to-from)/HOUR),step=[1,2,3,4].find(n=>hours/n<=8)||6,ticks:TodayModel['ticks']=[];
  for(let t=from;t<=to;t+=HOUR){const iso=new Date(t).toISOString();if(+toLocal(iso,zone).slice(11,13)%step===0)ticks.push({at:t,label:formatTime(iso,zone)});}
  const byClinic=new Map<string,TodayGroup[]>();
  for(const g of groups)byClinic.set(g.clinic,[...(byClinic.get(g.clinic)||[]),g]);
  const least=(to-from)/14;  // a short session is still drawn wide enough to read and press
  const clinics=[...byClinic].map(([name,list]):TodayClinic=>{
    const ends:number[]=[];
    for(const g of list){const start=Math.max(g.start,from);let lane=ends.findIndex(e=>e<=start);if(lane<0)lane=ends.length;
      g.lane=lane;ends[lane]=Math.max(g.end,start+least);}
    const seen=new Set<string>(),people:TodayClinic['people']=[];
    for(const g of list)if(g.state==='now')for(const s of g.list){const away=absentFrom(s,'published');for(const p of s.participants as Row[])
      if(!away.has(p.person_id)&&!seen.has(p.person_id)&&Date.parse(p.start||s.start)<=at&&at<Date.parse(p.end||s.end)){seen.add(p.person_id);people.push({p,s});}}
    for(const g of list)g.awayIds=[...new Set(g.awayIds)];
    return {name,groups:list,lanes:ends.length,state:list.some(g=>g.state==='now')?'now':list.some(g=>g.state==='next')?'next':'done',
      gap:list.some(g=>g.state!=='done'&&(g.short.length>0||g.awayIds.length>0)),awayIds:[...new Set(list.filter(g=>g.state!=='done').flatMap(g=>g.awayIds))],people};
  });
  const nextStart=(c:TodayClinic)=>Math.min(...c.groups.filter(g=>g.state==='next').map(g=>g.start),Infinity);
  const rank=(c:TodayClinic)=>c.gap?0:c.state==='now'?1:c.state==='next'?2:3;
  clinics.sort((a,b)=>rank(a)-rank(b)||(rank(a)===2?nextStart(a)-nextStart(b):0)||a.name.localeCompare(b.name));
  const upcoming=ahead.filter(g=>g.state==='next'),soonest=Math.min(...upcoming.map(g=>g.start)),starting=upcoming.filter(g=>g.start===soonest);
  return {clinics,groups,from,to,at,ticks,onNow:new Set(clinics.flatMap(c=>c.people.map(x=>x.p.person_id))).size,
    next:starting.length?{time:formatTime(new Date(soonest).toISOString(),zone),groups:starting,on:starting.reduce((n,g)=>n+g.on,0)}:null,
    open:ahead.reduce((n,g)=>n+g.open,0),otherGaps:ahead.reduce((n,g)=>n+g.short.filter(s=>!(places(s)>0)).length,0),
    awayIds:[...new Set(ahead.flatMap(g=>g.awayIds))],
    coverKnown:ahead.every(g=>g.list.every(s=>covered.has(s.id)))};
}

/** What the strip cannot count for the reader: the places still open ("No open places" only when the check covers them
 *  all), and, for a phone's short list, how many are on duty now. */
export function todayWords(m:TodayModel):{now:string;gaps:string;short:boolean}{
  const gaps=[m.awayIds.length?plural(m.awayIds.length,'away','away'):'',m.open?plural(m.open,'open place'):'',m.otherGaps?plural(m.otherGaps,m.open?'other gap':'gap'):''].filter(Boolean).join(' · ');
  return {now:m.onNow?`${plural(m.onNow,'person','people')} on duty now`:'Nobody is on duty now',
    gaps:gaps||(m.coverKnown&&m.groups.some(g=>g.state!=='done')?'No open places':''),short:!!gaps};
}

/** A person on duty: the department's label as a shared person link, with the full name and duty in its tip. */
export function personChip(id:string,known:string,p:Row,key:Legend,tip:string,navigate:(path:string)=>unknown){
  const link=personRef(id,known,navigate,{class:'rp person',missing:'Someone'});
  link.replaceChildren(...nameText(id,known,{missing:'Someone'}).childNodes);
  link.dataset.tip=`${known||'Someone'} · ${tip}`;
  return el('span',{class:'home-person'},link,p.team_lead?key.tag('lead'):null,p.overtime?key.tag('ot'):null);
}

/** Opens a published duty itself, or, for several at one time, that day on the published Schedule filtered to their
 *  service with every short one marked. */
function openGroup(g:TodayGroup,zone:string,navigate:(path:string)=>unknown){
  const list=g.short.length?g.short:g.list,first=list[0],day=toLocal(first.start,zone).slice(0,10);
  if(list.length===1){navigate(`schedule/day/${day}?edit=none&shift=${encodeURIComponent(String(first.id))}&panel=session`);return;}
  const q=new URLSearchParams({edit:'none'});
  const one=(key:string,ids:unknown[],many=false)=>{const u=[...new Set(ids.map(x=>String(x||'')).filter(Boolean))];
    if(!u.length||!many&&u.length>1)return false;q.set(key,u.join(','));return true;};
  one('service',list.flatMap(s=>(s.service_ids as string[])||[]),true)||one('location',list.map(s=>s.location_id))||one('type',list.map(s=>s.assignment_type_id));
  if(g.short.length){q.set('shifts',list.map(s=>String(s.id)).join(','));q.set('time',`${formatTime(first.start,zone)}–${formatTime(first.end,zone)}`);}
  navigate(`schedule/day/${day}?${q.toString()}`);
}
/** A gap in words. Once the duty is over it is a fact about it, no longer an open place. */
const gapWords=(g:TodayGroup)=>[g.awayIds.length?plural(g.awayIds.length,'away','away'):'',...(g.state==='done'?[g.open?`${g.open} not filled`:'',...g.named.map(w=>`Not met: ${w}`)]:[g.open?`${g.open} open`:'',...g.named])].filter(Boolean);
/** The clinics a desktop shows before "Show all": the first ones, and every clinic with a gap today, also one that is over. */
export const clinicsInView=(m:TodayModel,all:boolean)=>m.clinics.filter((c,i)=>all||i<TODAY_ROWS||c.groups.some(g=>g.short.length||g.awayIds.length));
/** The gaps of a clinic a reader can still act on. */
export const openGaps=(c:TodayClinic)=>c.groups.filter(g=>g.state!=='done'&&(g.short.length||g.awayIds.length));

/** One clock for whichever Today is on screen. A card replaced by a live update, or built for one and never shown, is not
 *  on the page, so it is never moved; leaving Home stops the clock (api.ts leavePage). */
const ticks=new WeakMap<Element,()=>void>();let clock=0;
function keepTime(host:HTMLElement,tick:()=>void){
  ticks.set(host,tick);if(clock)return;
  const run=()=>{for(const node of document.querySelectorAll('.home-today-view'))ticks.get(node)?.();},signal=pageReadSignal();
  const mine=clock=window.setInterval(run,30_000);
  signal.addEventListener('abort',()=>{clearInterval(mine);if(clock===mine)clock=0;},{once:true});
  // A tab that was in the background, or a device that slept, may be hours behind: right at once, not at the next half minute.
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)run();},{signal});
  for(const back of ['focus','pageshow'])window.addEventListener(back,run,{signal});
}
/** What Home gives Today: `hold` keeps the reader's place while its rows change, `all` is whether the card this one replaces
 *  showed every clinic. */
export interface TodayKept {hold:(run:()=>void)=>void;all:boolean}

/** Today's card body. It redraws itself when a duty starts or ends, and moves the now line in between. When the department's
 *  day is over it asks its card to read the new one (`new-day`), which shows nothing of the old day meanwhile. */
export function todayView(data:Row,today:string,zone:string,navigate:(path:string)=>unknown,phone:boolean,kept:TodayKept):Node[]{
  const host=el('div',{class:'home-today-view'});let {all}=kept,drawn='';
  const dayOver=()=>{if(departmentToday()===today)return false;
    kept.hold(()=>host.closest('.home-today')?.dispatchEvent(new Event('new-day')));return true;};
  if(!(data.shifts as Row[]).some(s=>!isClosed(s))){host.append(emptyLine('No published sessions today.',null,'home-none'));keepTime(host,()=>void dayOver());return [host];}
  const nameOf=(id:string)=>String(data.people[id]?.display_name||'');
  const tip=(s:Row)=>`${formatTime(s.start,zone)}–${formatTime(s.end,zone)} · ${s.type_snapshot.name}`;
  // The now line never runs through a count or a time: just after a start the count stands past it, near the end the time goes.
  const clear=(m:TodayModel,g:TodayGroup)=>g.state!=='now'?'':[(m.at-Math.max(g.start,m.from))/(m.to-m.from)<.1&&(g.end-m.at)/(m.to-m.from)>.09?'late':'',(Math.min(g.end,m.to)-m.at)/(m.to-m.from)<.25?'ending':''].filter(Boolean).join(' ');
  const state=(m:TodayModel)=>JSON.stringify([m.groups.map(g=>g.state+clear(m,g)),m.clinics.map(c=>c.people.map(x=>x.p.person_id)),m.from,m.to]);
  const draw=(m:TodayModel)=>{drawn=state(m);keepFocus(host,()=>host.replaceChildren(...(phone?[summary(m),...phoneList(m)]:dayStrip(m))));};
  function summary(m:TodayModel){const w=todayWords(m);
    return el('p',{class:'home-today-now'},phone?el('strong',{},w.now):null,w.gaps?el('span',{class:w.short?'short':'fine'},icon(w.short?'alert':'check'),w.gaps):null);}
  const share=(m:TodayModel,t:number)=>(Math.min(Math.max(t,m.from),m.to)-m.from)/(m.to-m.from);
  const at=(node:HTMLElement,name:string,v:number)=>{node.style.setProperty(name,(v*100).toFixed(3)+'%');return node;};
  const nowIn=(m:TodayModel)=>m.at>=m.from&&m.at<=m.to;

  // ---- desktop: a strip of the day per clinic, then who is there now ----
  function dayStrip(m:TodayModel):Node[]{
    const key=legend('Key'),inView=clinicsInView(m,all),hidden=m.clinics.length-inView.length;
    // A small department names everyone on duty; a large one the first few of each clinic, the rest behind +N.
    const names=Math.min(12,Math.max(3,Math.floor(24/Math.max(1,inView.filter(c=>c.people.length).length))));
    const line=()=>nowIn(m)?key.mark(el('span',{class:'home-strip-line','aria-hidden':'true'}),'line','lg-now-line','Now',3):null;
    const grid=()=>m.ticks.map(t=>at(el('span',{class:'home-strip-tick','aria-hidden':'true'}),'--x',share(m,t.at)));
    const nowAt=share(m,m.at),strip=el('div',{class:'home-strip','data-all':all});
    at(strip,'--now',nowAt);
    const block=(g:TodayGroup)=>{
      const x=share(m,g.start),w=share(m,g.end)-x,gaps=gapWords(g),over=g.state==='done',duties=[...new Set(g.list.map(s=>String(s.type_snapshot.name)))].join(', '),who=[...new Set(g.list.flatMap(s=>(s.participants as Row[]).map(p=>nameOf(p.person_id)||'Someone')))].sort();
      const names=who.slice(0,8).join(', ')+(who.length>8?` +${who.length-8}`:'');  // who, on every block: now, earlier and later
      const b=el('button',{type:'button',class:['home-block',g.state,gaps.length?'short':'',g.awayIds.length?'away':'',g.start<m.from?'before':'',g.end>m.to?'after':'',clear(m,g)].filter(Boolean).join(' '),
        'aria-label':shownName([g.on,g.label],`${g.clinic}, ${duties}, ${g.on} on duty${names?': '+names:''}${gaps.length?', '+gaps.join(', '):''}. Open in Schedule`),
        'data-tip':[duties,g.label,names,...gaps].filter(Boolean).join(' · ')},
        icon('people'),el('span',{class:'home-filled'},String(g.on)),el('span',{class:'home-block-time mono'},g.label));
      at(b,'--x',x);at(b,'--w',w);b.style.setProperty('--lane',String(g.lane));
      b.addEventListener('click',()=>openGroup(g,zone,navigate));
      key.mark(b,g.state==='now'?'now':'other','lg-block '+(g.state==='now'?'now':''),g.state==='now'?'On duty now':'Earlier or later',g.state==='now'?0:1);
      return !gaps.length?b:over?key.mark(b,'missed','lg-block short done','Was not filled',4):key.mark(b,'open','lg-block short','Open place or gap',2);};
    const nowCell=(c:TodayClinic):Child[]=>{
      const chip=({p,s}:{p:Row;s:Row},k=key)=>personChip(p.person_id,nameOf(p.person_id),p,k,tip(s),navigate);
      const list=c.people.slice().sort((a,b)=>nameOf(a.p.person_id).localeCompare(nameOf(b.p.person_id))),rest=list.length-names;
      const shown=rest===1?list:list.slice(0,names);  // "+1" takes the room of the name it hides
      const gaps=openGaps(c).flatMap(g=>gapWords(g).map(w=>{
        const words=`${w} · ${formatTime(new Date(g.start).toISOString(),zone)}`;
        const b=el('button',{type:'button',class:'rp open','aria-label':shownName([words],`${c.name}, ${g.label}. Open in Schedule`),'data-tip':words},el('span',{class:'truncate'},words));
        b.addEventListener('click',()=>openGroup(g,zone,navigate));return b;}));
      const next=c.groups.filter(g=>g.state==='next').sort((a,b)=>a.start-b.start)[0],last=c.groups.reduce((a,b)=>b.end>a.end?b:a);
      const more:HTMLButtonElement|null=list.length>shown.length?button(`+${list.length-shown.length}`,()=>popover(more!,panel=>{const tags=legend('Tags');
        panel.append(el('div',{class:'home-chips home-now-people'},...list.map(x=>chip(x,tags))),tags.root);},{label:`On duty now, ${c.name}`}),'',
        {class:'link-button',title:`Everyone on duty now at ${c.name}`,'aria-label':shownName([`+${list.length-shown.length}`],`everyone on duty now at ${c.name}, ${plural(list.length,'person','people')}`),...popup('dialog')}):null;
      return [...gaps,...shown.map(x=>chip(x)),more,
        c.people.length||gaps.length&&(next?.short.length||next?.awayIds.length)?null:el('span',{class:'muted'},next?`From ${formatTime(new Date(next.start).toISOString(),zone)}`:c.state==='now'?'Nobody':`Finished ${formatTime(new Date(last.end).toISOString(),zone)}`)];};
    strip.append(el('div',{class:'home-strip-row home-strip-head'},summary(m),
      el('div',{class:'home-strip-axis','aria-hidden':'true'},...m.ticks.map(t=>{const x=share(m,t.at);
        return at(el('span',{class:'home-strip-hour mono'+(x<.02?' first':x>.98?' last':'')+(nowIn(m)&&Math.abs(x-nowAt)<.11?' covered':'')},t.label),'--x',x);}),
        nowIn(m)?el('span',{class:'home-strip-clock mono'+(nowAt<.04?' first':nowAt>.96?' last':'')},formatTime(new Date(m.at).toISOString(),zone)):null),
      el('span',{'aria-hidden':'true'},'Now')),
      el('ul',{class:'home-strip-rows','aria-label':'Today by clinic'},...inView.map(c=>{
        const track=el('div',{class:'home-strip-track'},...grid(),line(),...c.groups.map(block));track.style.setProperty('--lanes',String(c.lanes));
        return el('li',{class:['home-strip-row',c.state,c.awayIds.length?'away':''].filter(Boolean).join(' '),'data-row':c.name},el('strong',{class:'home-strip-clinic'},c.name),track,el('div',{class:'home-chips home-strip-now'},...nowCell(c)));})));
    const showAll=hidden?button(`Show all ${m.clinics.length} clinics`,()=>{all=true;draw(todayModel(data,today,zone,Date.now()));host.querySelector<HTMLElement>('.home-strip-rows li:last-child button')?.focus();},'',{class:'link-button home-strip-all'}):null;
    return [strip,...(showAll?[showAll]:[]),key.root];
  }

  // ---- phone: every gap still to come, then what is on now or next, with the names of those there ----
  function phoneList(m:TodayModel):Node[]{
    const live=m.groups.filter(g=>g.state!=='done'),gaps=live.filter(g=>g.short.length||g.awayIds.length);
    const shown=[...gaps,...live.filter(g=>!g.short.length&&!g.awayIds.length).sort((a,b)=>a.start-b.start)].slice(0,Math.max(5,gaps.length));
    const others=m.groups.filter(g=>!shown.some(x=>x.clinic===g.clinic)),rest=new Set(others.map(g=>g.clinic)).size;
    const when=(g:TodayGroup)=>g.state==='next'?`From ${formatTime(new Date(g.start).toISOString(),zone)}`:`Until ${formatTime(new Date(g.end).toISOString(),zone)}`;
    const people=(g:TodayGroup)=>{const list=g.list.flatMap(s=>s.participants as Row[]),LIMIT=4;if(!list.length)return null;
      return el('small',{class:'muted home-today-names'},...list.slice(0,LIMIT).flatMap((p,i)=>[i?', ':'',personRef(p.person_id,nameOf(p.person_id),navigate,{missing:'Someone'})]),
        list.length>LIMIT?` +${list.length-LIMIT}`:'');};
    return [el('ul',{class:'home-duty-list home-today-list'},...shown.map(g=>{
      const words=gapWords(g),time=el('span',{class:'muted home-today-when'},when(g)),name=el('span',{class:'home-clinic'},g.clinic);
      const place={'data-row':`${g.clinic} ${g.label}`};
      if(!words.length)return el('li',place,el('span',{class:'home-today-main'},name,time),people(g),el('span',{class:'muted home-today-count','data-tip':`${g.on} on duty`},icon('people'),String(g.on),el('span',{class:'sr-only'},' on duty')));
      const row=el('button',{type:'button',class:['home-today-row',g.awayIds.length?'away':''].filter(Boolean).join(' '),'aria-label':shownName([g.clinic,when(g),words[0]],`${g.label}${g.short.length>1?`, ${plural(g.short.length,'short session')}`:''}. Open in Schedule`)},
        el('span',{class:'home-today-main'},name,time),el('span',{class:'rp open'},words[0]),icon('chevronRight'));
      row.addEventListener('click',()=>openGroup(g,zone,navigate));
      return el('li',{class:'home-today-short',...place},row,people(g));}),
      rest?el('li',{class:'muted home-today-more'},`${plural(rest,'more clinic')}${m.coverKnown&&!others.some(g=>g.short.length||g.awayIds.length)?' · all filled':''}`):null)];
  }

  draw(todayModel(data,today,zone,Date.now()));
  // The now line moves by itself; the rows change only when someone comes on or goes off, and never under an open menu.
  keepTime(host,()=>{
    if(dayOver()||document.hidden)return;  // Midnight still reloads the card. On waking, keepTime runs this again.
    const m=todayModel(data,today,zone,Date.now());
    if(state(m)!==drawn){if(!host.querySelector('.is-open'))kept.hold(()=>draw(m));return;}
    const strip=host.querySelector<HTMLElement>('.home-strip'),time=host.querySelector('.home-strip-clock');
    if(strip&&time&&nowIn(m)){at(strip,'--now',share(m,m.at));time.textContent=formatTime(new Date(m.at).toISOString(),zone);}
  });
  return [host];
}
