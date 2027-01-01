/** What the details panel (details.ts) shows for the department's own records (a clinic, duty type, place, rank,
 *  programme, cohort, rotation type, skill, tag) and for a day. Each reads what the screen already holds: its sessions
 *  (setDetailsSource), the lists this reader has, and the rule catalogue where they may look rules up. Nothing here
 *  decides who matches a rule or whether a session is covered: a rule line is listed because it names the record, and a
 *  session's places and problems come from the rota's last check. */
import {CAPABILITY,bidi,button,colourOf,departmentToday,el,emptyLine,formatDay,formatTime,icon,labelOf,plural,rankColour,toLocal,typeColour,weekOrder,WEEKDAYS,type Child} from './dom.js';
import {readFailed,alive} from './dom.js';
import {activeOn,type Context} from './forms.js';
import {skeleton} from './loading.js';
import {absentFrom,addDays,isClosed} from './planner_logic.js';
import {coverOf} from './planner_week.js';
import {countWords,isOn,lineWords,linesOf,namer,readRuleCatalogue,valuesOf,type Entry} from './rule_catalogue.js';
import {scheduleLeave,weekOf} from './schedule.js';
import {sessionCode,shiftPlace} from './schedule_item.js';
import {findingMessage,findingNumbers,leaveText} from './findings.js';
import {teamOrder} from './planner_teams.js';
import {detailsChip,detailsChips,detailsSource,nameIn,openDetails,provideDetails,DETAILS_KINDS,type DetailsBody,type DetailsKind,type DetailsSource,type DetailsTab,type DetailsView} from './details.js';
import {dayChanges} from './session_tabs.js';
import {wishWords} from './wishes.js';
import type {Row,WorkspaceData} from './types.js';

export type DetailsHost={
  ctx:()=>Context;
  /** The published sessions of these days, for a page that shows none itself (a rule, People). */read:(from:string,to:string)=>Promise<DetailsSource>;
  /** This reader may look rules up, and the department keeps them in the catalogue. */rules:()=>boolean;
  /** The Schedule filtered to this record, or to `people` (who belongs to it) for a group of people; null where it cannot be. */filter:(kind:DetailsKind,id:string,people:string[])=>(()=>unknown)|null;
  /** Its own form or page, for whoever may change it. */edit:(kind:DetailsKind,id:string)=>{label:string;run:()=>unknown}|null;
  /** Opens a day on the Schedule. */day:(day:string)=>unknown};

type RecordKind=Exclude<DetailsKind,'person'|'session'|'day'|'rule'|'line'>;
type Shape={/** The catalogue that holds it. */list:string;/** The rule-line fields that name it. */fields:readonly string[];
  /** The dated records that tie people to it: their list and field. */ties?:readonly [string,string];
  /** How a session belongs to it; absent for a group of people (their sessions are theirs). */at?:(s:Row,ids:ReadonlySet<string>)=>boolean};
const SHAPES:Record<RecordKind,Shape>={
  clinic:{list:'services',fields:['service_ids','eligible_service_ids'],ties:['eligibilities','service_id'],at:(s,ids)=>((s.service_ids||[]) as string[]).some(x=>ids.has(x))},
  duty:{list:'assignment_types',fields:['assignment_type_ids'],at:(s,ids)=>ids.has(String(s.assignment_type_id))},
  place:{list:'locations',fields:['location_ids'],at:(s,ids)=>ids.has(String(s.location_id))},
  rank:{list:'categories',fields:['category_ids'],ties:['memberships','category_id']},
  programme:{list:'programmes',fields:['programme_ids'],ties:['programme_memberships','programme_id']},
  cohort:{list:'cohorts',fields:['cohort_ids'],ties:['rotations','cohort_id']},
  rotation:{list:'rotation_types',fields:['rotation_type_ids'],ties:['rotations','rotation_type_id']},
  skill:{list:'capabilities',fields:['capability_ids'],ties:['grants','capability_id']},
  tag:{list:'tags',fields:[]},
};
const RECORD_KINDS=Object.keys(SHAPES) as RecordKind[];
const KIND_OF_LIST=new Map(RECORD_KINDS.map(k=>[SHAPES[k].list,k]));
/** The panel's kind for a catalogue list ("services" → "clinic"), for screens that hold a list's name. */
export const detailsKindOf=(list:string):DetailsKind|undefined=>list==='people'?'person':KIND_OF_LIST.get(list);

/** The panel's kind for a rule filter's field ("service_ids" → "clinic"). */
export const detailsKindOfField=(field:string):DetailsKind|undefined=>field==='person_ids'?'person':RECORD_KINDS.find(k=>SHAPES[k].fields.includes(field));

const rowsOf=(ctx:Context,list:string)=>(ctx.catalogues[list]||[]) as Row[];
const hueOf=(kind:RecordKind,r:Row)=>kind==='duty'?typeColour(r.id,r.colour||''):kind==='rank'?rankColour(r.id):kind==='clinic'||kind==='tag'?colourOf(r,r.id):'';
const nameOf=(kind:RecordKind,r:Row)=>(kind==='tag'?'#':'')+labelOf(r);
const zoneOf=(ctx:Context)=>ctx.me.organisation.timezone;
const dayOf=(ctx:Context,s:Row)=>toLocal(s.start,zoneOf(ctx)).slice(0,10);
const peopleOn=(s:Row)=>[...new Set(((s.participants||[]) as Row[]).map(p=>String(p.person_id)).filter(x=>x&&x!=='undefined'&&x!=='null'))];
const unique=(ids:readonly string[])=>[...new Set(ids)];
const daysBetween=(from:string,to:string)=>{const out:string[]=[];for(let d=from;d<=to;d=addDays(d,1))out.push(d);return out;};

// ---- Shared parts -----------------------------------------------------------------------------------------------
export const section=(title:Child,...content:Child[])=>el('section',{class:'det-section'},el('h3',{},title),...content);
export const facts=(rows:[string,Node|null][])=>{const shown=rows.filter((r):r is [string,Node]=>!!r[1]);
  return shown.length?el('dl',{class:'det-facts'},...shown.map(([k,v])=>el('div',{},el('dt',{},k),el('dd',{},v)))):null;};
/** One number with its word; it opens the tab that lists it. */
const stat=(n:number,label:string,tab?:string,bad=false)=>{
  const inside=[el('b',{},String(n)),el('span',{},label)],cls='det-stat'+(bad&&n?' bad':'');
  if(!tab||!n)return el('div',{class:cls},...inside);
  const b=el('button',{type:'button',class:cls,'aria-label':`${n} ${label}`},...inside);
  // The tab strip's own button, so it behaves as a click there.
  b.addEventListener('click',()=>b.closest('.details-panel')?.querySelector<HTMLElement>(`[role=tab][id$="-${tab}-tab"]`)?.click());
  return b;
};
/** A list's first `limit` entries, then one button that adds the rest where they belong. */
export function capped(items:readonly HTMLElement[],limit:number,noun:[string,string]):HTMLElement[]{
  if(items.length<=limit+2)return [...items];
  const rest=items.slice(limit),more:HTMLElement=el('li',{class:'det-more'},button(`Show all ${plural(items.length,...noun)}`,()=>{more.replaceWith(...rest);rest[0].querySelector<HTMLElement>('button')?.focus();},'link-button'));
  return [...items.slice(0,limit),more];
}
const personChip=(ctx:Context,id:string)=>detailsChip({kind:'person',id},nameIn(ctx,id),{icon:null});
export function recordChip(ctx:Context,kind:DetailsKind,id:string):HTMLElement|null{
  if(kind==='person')return personChip(ctx,id);
  const shape=SHAPES[kind as RecordKind],r=shape&&rowsOf(ctx,shape.list).find(x=>x.id===id);
  return r?detailsChip({kind,id},nameOf(kind as RecordKind,r),{hue:hueOf(kind as RecordKind,r)}):null;
}
const recordChips=(ctx:Context,kind:RecordKind,ids:readonly string[])=>{
  const chips=unique(ids).map(id=>recordChip(ctx,kind,id)).filter((n):n is HTMLElement=>!!n);
  return chips.length?detailsChips(chips,[DETAILS_KINDS[kind][0].toLowerCase(),DETAILS_KINDS[kind][1]]):null;};

/** What the rota's last check says of each session: its places and its must-fix findings. */
function checksOf(src:DetailsSource){
  const cover=src.checks?coverOf({workspace:{validation:{coverage:src.checks.coverage||[],findings:src.checks.findings||[]}}} as unknown as WorkspaceData):new Map<string,ReturnType<typeof coverOf> extends Map<string,infer C>?C:never>();
  const must=new Map<string,Row[]>();
  for(const f of (src.checks?.findings||[]) as Row[])if(f.severity==='error'&&f.shift_id){const k=String(f.shift_id),l=must.get(k);if(l)l.push(f);else must.set(k,[f]);}
  return {open:(s:Row)=>isClosed(s)?0:cover.get(String(s.id))?.open||0,must:(s:Row)=>isClosed(s)?[]:must.get(String(s.id))||[]};
}
type Checks=ReturnType<typeof checksOf>;
const troubled=(c:Checks,s:Row)=>c.open(s)>0||c.must(s).length>0;
/** Each problem in its own words, with whose it is; a leave's type and dates only as the server disclosed them. */
export const problemWords=(f:Row,name:(id:string)=>string)=>{
  const who=f.person_id?name(String(f.person_id)):'';
  if(who&&f.code==='UNAVAILABLE')return [who+' is away',f.leave?leaveText(f.leave):''].filter(Boolean).join(' · ');
  const said=findingMessage(f as Parameters<typeof findingMessage>[0]);
  if(!who)return [said,findingNumbers(f)].filter(Boolean).join(' · ');
  return said.includes(who)?said:`${who}: ${said}`;};
/** Shortages of people "1 open place" already says; a missing skill or supervisor stays. */
const SAID_BY_OPEN=new Set(['COVERAGE_GAP','SCOPED_COVERAGE_GAP','OPEN_EXTRA_COVER','DISTINCT_PERSON_GAP']);
const troubles=(ctx:Context,c:Checks,s:Row)=>[c.open(s)?plural(c.open(s),'open place'):'',...unique(c.must(s).filter(f=>!(c.open(s)&&SAID_BY_OPEN.has(String(f.code)))).map(f=>problemWords(f,id=>nameIn(ctx,id))))].filter(Boolean);

/** One session as a row: its duty mark, what and where, its hours, who is on it, and what must be fixed. */
function sessionRow(src:DetailsSource,c:Checks,s:Row,siblings:readonly string[],o:{people?:boolean}={}):HTMLElement{
  const {ctx}=src,zone=zoneOf(ctx),place=shiftPlace(ctx,s),type=String(s.type_snapshot?.name||'Session'),bad=troubled(c,s),closed=isClosed(s);
  const name=`${type}${place?', '+place:''}, ${formatTime(s.start,zone)}–${formatTime(s.end,zone)}`;
  const open=el('button',{type:'button',class:'det-session','data-details':'session:'+s.id,'aria-label':name+(closed?', closed':'')+(bad?', '+troubles(ctx,c,s).join(', '):'')},
    el('span',{class:`det-code duty-${typeColour(String(s.assignment_type_id),s.type_snapshot?.colour||'')}`,'aria-hidden':'true'},sessionCode(ctx,s)),
    el('span',{class:'det-what'},el('b',{},bidi(type)),place?el('span',{},bidi(place)):null),
    el('span',{class:'det-time'},`${formatTime(s.start,zone)}–${formatTime(s.end,zone)}`));
  open.addEventListener('click',()=>openDetails({kind:'session',id:String(s.id)},{siblings}));
  // As the grid says them: a supervisor before their trainees, who leads, who is with whom, and whoever is away struck through.
  const people=o.people===false?[]:teamOrder(((s.participants||[]) as Row[]).filter(p=>p.person_id)),away=absentFrom(s,'',c.must(s));
  const member=({p}:(typeof people)[number])=>{const id=String(p.person_id),name=nameIn(ctx,id);
    return detailsChip({kind:'person',id},[name,p.team_lead?'team lead':'',p.supervisor_person_id&&p.supervisor_person_id!==id?'with '+nameIn(ctx,String(p.supervisor_person_id)):''].filter(Boolean).join(' · '),{icon:null,name,class:away.has(id)?'away':''});};
  return el('li',{class:'det-row'+(closed?' is-closed':'')},open,
    people.length?detailsChips(people.map(member),['person','people'],6):null,
    bad?el('ul',{class:'det-bads'},...troubles(ctx,c,s).map(t=>el('li',{class:'det-bad'},icon('alert'),el('span',{},bidi(t))))):closed?el('p',{class:'det-note'},'Closed'):null);
}
/** Sessions under their days, each day opening too. */
function sessionList(src:DetailsSource,c:Checks,list:readonly Row[],limit=20):HTMLElement{
  if(!list.length)return emptyLine('No sessions in these days');
  const ids=list.map(s=>String(s.id)),box=el('ul',{class:'det-list'});let last='';
  const items:HTMLElement[]=[];
  for(const s of list){const day=dayOf(src.ctx,s),row=sessionRow(src,c,s,ids);
    if(day!==last){last=day;row.prepend(dayButton(day));row.classList.add('new-day');}items.push(row);}
  box.append(...capped(items,limit,['session','sessions']));return box;
}
const dayButton=(day:string)=>{const b=el('button',{type:'button',class:'det-day','data-details':'day:'+day},formatDay(day,'UTC'));
  b.addEventListener('click',()=>openDetails({kind:'day',id:day}));return b;};

/** The covered days as a small calendar: a mark per duty type on each, a problem said by its outline and in words. */
function calendar(src:DetailsSource,c:Checks,list:readonly Row[]):HTMLElement|null{
  const ws=src.ctx.me.organisation.week_start,first=weekOf(src.from,ws),days=daysBetween(first,addDays(weekOf(src.to,ws),6));
  if(daysBetween(src.from,src.to).length<8)return null;  // one week: the list below says it all
  const by=new Map<string,Row[]>();for(const s of list){const d=dayOf(src.ctx,s),l=by.get(d);if(l)l.push(s);else by.set(d,[s]);}
  const today=departmentToday(),cells=days.map(d=>{
    const on=by.get(d)||[],bad=on.filter(s=>troubled(c,s)).length,out=d<src.from||d>src.to;
    if(out)return el('span',{class:'det-cell out','aria-hidden':'true'});
    const b=el('button',{type:'button',class:['det-cell',on.length?'':'none',bad?'bad':'',d===today?'today':''].filter(Boolean).join(' '),'data-details':'day:'+d,
      'aria-label':[formatDay(d,'UTC'),plural(on.length,'session'),bad?`${bad} to fix`:''].filter(Boolean).join(', ')},el('b',{},String(Number(d.slice(8)))),
      el('span',{class:'det-dots','aria-hidden':'true'},...unique(on.map(s=>String(s.assignment_type_id))).slice(0,4).map(t=>el('i',{class:'duty-'+typeColour(t)}))));
    b.addEventListener('click',()=>openDetails({kind:'day',id:d},{siblings:daysBetween(src.from,src.to)}));return b;});
  return el('div',{class:'det-cal'},...weekOrder().map(i=>el('small',{'aria-hidden':'true'},WEEKDAYS[i].slice(0,2))),...cells);
}

/** People with a bar for how much each has here, most first; everyone opens. */
export function peopleList(ctx:Context,list:readonly {id:string;n:number;/** The limit it counts against. */of?:number;sub?:string}[],unit:[string,string],none='Nobody',counted=true,/** After the number ("h"). */suffix=''):HTMLElement{
  if(!list.length)return emptyLine(none);
  const most=Math.max(1,...list.map(x=>Math.max(x.n,x.of||0))),named=list.map(x=>({...x,name:nameIn(ctx,x.id)})).sort((a,b)=>b.n-a.n||a.name.localeCompare(b.name)),ids=named.map(x=>x.id);
  return el('ul',{class:'det-list det-people'},...capped(named.map(x=>{
    const bar=el('span',{class:'det-bar','aria-hidden':'true'},el('i',{}));(bar.firstChild as HTMLElement).style.setProperty('width',`${Math.round(x.n/most*100)}%`);
    return el('li',{class:'det-person'},detailsChip({kind:'person',id:x.id},x.name,{icon:null,siblings:ids,class:'plain'}),x.sub?el('small',{},x.sub):null,...(!counted?[]:[bar,
      el('span',{class:'det-num'},String(x.n)+(suffix?' '+suffix:''),x.of==null?'':` of ${x.of}`,suffix?null:el('span',{class:'sr-only'},' '+(x.n===1?unit[0]:unit[1])))]));}),24,['person','people']));
}

/** A tab whose content is read on demand, with its own failure and Retry. */
export function reading<T>(what:string,read:()=>Promise<T>,paint:(value:T)=>Node):HTMLElement{
  const box=el('div',{});
  const run=()=>{box.replaceChildren(skeleton('lines',`Loading ${what}…`));
    read().then(v=>{if(alive(box))box.replaceChildren(paint(v));},e=>{if(alive(box))box.replaceChildren(readFailed(what,e,run,what));});};
  run();return box;
}

/** The rule lines that name a record, under their rules; a line on hold or a rule switched off says so. */
export function linesNaming(entries:readonly Entry[],fields:readonly string[],id:string){
  return entries.map(entry=>({entry,lines:linesOf(entry).filter(l=>[...valuesOf(l.who),...valuesOf(l.where)].some(v=>v.value===id&&(!fields.length||fields.includes(v.field))))})).filter(x=>x.lines.length);
}
function ruleList(ctx:Context,found:ReturnType<typeof linesNaming>):Node{
  if(!found.length)return emptyLine('No rule names this directly');
  const names=namer(ctx);
  return el('div',{class:'det-rules'},...found.map(({entry,lines})=>{
    const rule=el('button',{type:'button',class:'det-rule','data-details':'rule:'+entry.id},icon('rules'),el('b',{},entry.name),isOn(entry)?null:el('small',{},'Off'),el('span',{class:'det-num'},String(lines.length),el('span',{class:'sr-only'},lines.length===1?' line':' lines')));
    rule.addEventListener('click',()=>openDetails({kind:'rule',id:entry.id},{siblings:found.map(f=>f.entry.id)}));
    const ids=lines.map(l=>`${entry.id}/${l.id}`);
    return el('section',{class:'det-section'},rule,el('ul',{class:'det-list'},...capped(lines.map((l,i)=>{
      const b=el('button',{type:'button',class:'det-line','data-details':'line:'+ids[i]},
        el('b',{},countWords(l.who,names,'Everyone')),el('span',{},lineWords(entry,l,names)));
      b.addEventListener('click',()=>openDetails({kind:'line',id:ids[i]},{siblings:ids}));return el('li',{},b);}),5,['line','lines'])));}));
}

// ---- Records ----------------------------------------------------------------------------------------------------
/** The people tied to a record on a day (a clinic: who may work there; a rank: who holds it). */
export function tiedPeople(ctx:Context,kind:RecordKind,id:string,day:string):string[]{
  if(kind==='tag')return unique(rowsOf(ctx,'tag_members').filter(m=>m.tag_id===id&&m.kind==='people').map(m=>String(m.member_id)));
  const ties=SHAPES[kind].ties;if(!ties)return [];
  return unique(rowsOf(ctx,ties[0]).filter(r=>r[ties[1]]===id&&r.person_id&&activeOn(r,day)).map(r=>String(r.person_id)));
}
/** The record and, for a place, everything inside it. */
function withInside(ctx:Context,kind:RecordKind,id:string):Set<string>{
  const out=new Set([id]);if(kind!=='place')return out;
  for(let grew=true;grew;){grew=false;for(const r of rowsOf(ctx,'locations'))if(r.parent_id&&out.has(r.parent_id)&&!out.has(r.id)){out.add(r.id);grew=true;}}
  return out;
}
/** The day a record's people are read on: today where it is among the days covered, else their first. */
export const shownDay=(days:{from:string;to:string}|null)=>{const today=departmentToday();return !days||today>=days.from&&today<=days.to?today:days.from;};
/** A record's sessions in the days covered, and who belongs to it or works on them. */
export function recordFacts(src:DetailsSource,kind:RecordKind,id:string){
  const {ctx}=src,at=SHAPES[kind].at,ids=withInside(ctx,kind,id);
  const tied=tiedPeople(ctx,kind,id,shownDay(src)),group=new Set(tied);
  const tagged=kind==='tag'?rowsOf(ctx,'tag_members').filter(m=>m.tag_id===id&&m.kind!=='people'):[];
  const sessions=src.shifts.filter(s=>at?at(s,ids):peopleOn(s).some(p=>group.has(p))||tagged.some(m=>{const k=KIND_OF_LIST.get(m.kind),f=k&&SHAPES[k].at;return !!f&&f(s,new Set([m.member_id]));}))
    .sort((a,b)=>String(a.start).localeCompare(String(b.start)));
  const count=new Map<string,number>();for(const s of sessions)if(!isClosed(s))for(const p of peopleOn(s))count.set(p,(count.get(p)||0)+1);
  // A clinic, duty or place counts whoever works there too; a group of people is its members only.
  const people=(at||tagged.length?unique([...tied,...count.keys()]):tied).map(p=>({id:p,n:count.get(p)||0}));
  return {sessions,people,tied:group,tagged};
}

async function sourceNow(host:DetailsHost):Promise<DetailsSource>{
  const today=departmentToday(),from=weekOf(today,host.ctx().me.organisation.week_start);
  return host.read(from,addDays(from,27));
}
const rangeWords=(src:DetailsSource)=>src.from===src.to?formatDay(src.from,'UTC'):`${formatDay(src.from,'UTC')} – ${formatDay(src.to,'UTC')}`;

function recordBody(host:DetailsHost,src:DetailsSource,kind:RecordKind,id:string,rules:Entry[]|null):DetailsBody{
  const {ctx}=src,r=rowsOf(ctx,SHAPES[kind].list).find(x=>x.id===id)!,c=checksOf(src),{sessions,people,tagged}=recordFacts(src,kind,id);
  const bad=sessions.filter(s=>troubled(c,s)),fields=SHAPES[kind].fields,found=rules?linesNaming(rules,fields,id):null,lines=found?.reduce((n,x)=>n+x.lines.length,0)||0;
  const of=(k:RecordKind,pick:(s:Row)=>string[])=>k===kind?null:recordChips(ctx,k,sessions.flatMap(pick));
  const tiesOf=(k:RecordKind)=>{const t=SHAPES[k].ties;if(!t||k===kind)return null;const ids=new Set(people.map(p=>p.id)),day=departmentToday();
    return recordChips(ctx,k,rowsOf(ctx,t[0]).filter(x=>ids.has(String(x.person_id))&&activeOn(x,day)).map(x=>String(x[t[1]]||'')));};
  const group=!SHAPES[kind].at;
  const overview=()=>el('div',{class:'det'},
    el('p',{class:'det-range'},rangeWords(src)),
    el('div',{class:'det-stats'},stat(sessions.length,sessions.length===1?'session':'sessions','sessions'),stat(people.length,people.length===1?'person':'people','people'),
      found?stat(lines,lines===1?'rule line':'rule lines','rules'):null,src.checks?stat(bad.length,'to fix',undefined,true):null),
    bad.length?section('To fix',sessionList(src,c,bad,4)):null,
    r.description?el('p',{},bidi(String(r.description))):null,
    facts([
      ['Inside',kind==='place'&&r.parent_id?recordChip(ctx,'place',r.parent_id):null],
      ['Holds',kind==='place'?recordChips(ctx,'place',rowsOf(ctx,'locations').filter(x=>x.parent_id===id).map(x=>x.id)):null],
      ['Labels',tagged.length?el('div',{class:'det-chips'},...tagged.map(m=>{const k=KIND_OF_LIST.get(m.kind);return k?recordChip(ctx,k,m.member_id):null;}).filter((n):n is HTMLElement=>!!n)):null],
      ['Duty types',of('duty',s=>[String(s.assignment_type_id)])],
      ['Clinics',of('clinic',s=>(s.service_ids||[]) as string[])],
      ['Locations',of('place',s=>[String(s.location_id)])],
      ['Ranks',tiesOf('rank')],['Programmes',group?tiesOf('programme'):null],
      ['Tags',kind==='tag'?null:recordChips(ctx,'tag',rowsOf(ctx,'tag_members').filter(m=>m.kind===SHAPES[kind].list&&m.member_id===id).map(m=>m.tag_id))],
    ]));
  const tabs:DetailsTab[]=[
    {key:'overview',label:'Overview',build:overview},
    {key:'sessions',label:'Sessions',count:sessions.length,build:()=>el('div',{class:'det'},el('p',{class:'det-range'},rangeWords(src)),calendar(src,c,sessions),sessionList(src,c,sessions))},
    {key:'people',label:'People',count:people.length,build:()=>el('div',{class:'det'},peopleList(ctx,people,['session','sessions']))},
    ...(found?[{key:'rules',label:'Rules',count:lines,build:()=>ruleList(ctx,found)}]:[]),
  ];
  const filter=host.filter(kind,id,tiedPeople(host.ctx(),kind,id,shownDay(detailsSource()))),edit=host.edit(kind,id);
  return {tabs,foot:[filter&&button('Show on Schedule',()=>filter(),'secondary small'),edit&&button(edit.label,()=>edit.run(),'secondary small')]};
}

function recordView(host:DetailsHost,kind:RecordKind,id:string):DetailsView|null{
  const ctx=host.ctx(),held=detailsSource(),list=rowsOf(ctx,SHAPES[kind].list),r=list.find(x=>x.id===id)||(held&&rowsOf(held.ctx,SHAPES[kind].list).find(x=>x.id===id));
  if(!r)return null;
  return {title:nameOf(kind,r),lead:{hue:hueOf(kind,r)},sub:r.active===false?'Archived':undefined,
    siblings:list.filter(x=>x.active!==false).map(x=>x.id),
    load:()=>{
      const rules=()=>host.rules()?readRuleCatalogue(ctx).then(c=>c.entries,()=>null):Promise.resolve(null);
      // A draft: the whole rota's sessions, not only the days on screen; those stand in where the rest cannot be read.
      const src=detailsSource(),all=src?.whole?src.whole().then(w=>({...src,...w}),()=>src):src||sourceNow(host);
      if(src&&!src.whole&&!host.rules())return recordBody(host,src,kind,id,null);
      return Promise.all([all,rules()]).then(([s,e])=>recordBody(host,s,kind,id,e));
    }};
}

// ---- A day ------------------------------------------------------------------------------------------------------
function dayBody(host:DetailsHost,src:DetailsSource,day:string):DetailsBody{
  const {ctx}=src,c=checksOf(src),zone=zoneOf(ctx),list=src.shifts.filter(s=>dayOf(ctx,s)===day).sort((a,b)=>String(a.start).localeCompare(String(b.start)));
  const live=list.filter(s=>!isClosed(s)),bad=live.filter(s=>troubled(c,s)),ids=list.map(s=>String(s.id));
  const on=new Map<string,Row[]>();for(const s of live)for(const p of peopleOn(s)){const l=on.get(p);if(l)l.push(s);else on.set(p,[s]);}
  const hours=(id:string,ss:Row[])=>ss.reduce((n,s)=>{const p=((s.participants||[]) as Row[]).find(x=>String(x.person_id)===id);return n+(Date.parse(p?.end||s.end)-Date.parse(p?.start||s.start))/36e5;},0);
  const clinics=()=>{
    // What to fix stands first; the other sessions follow under their clinics.
    const badSet=new Set(bad),by=new Map<string,Row[]>();for(const s of list){if(badSet.has(s))continue;const k=((s.service_ids||[]) as string[]).join('+'),l=by.get(k);if(l)l.push(s);else by.set(k,[s]);}
    return el('div',{class:'det'},
      el('div',{class:'det-stats'},stat(live.length,live.length===1?'session':'sessions'),stat(on.size,'on duty','people'),src.checks&&!bad.length?stat(0,'to fix'):null),
      bad.length?section(`To fix · ${bad.length}`,el('ul',{class:'det-list'},...bad.map(s=>sessionRow(src,c,s,ids)))):null,
      list.length?null:emptyLine('No sessions on this day'),
      ...[...by].map(([key,ss])=>section(key?recordChips(ctx,'clinic',key.split('+'))||'Clinic':'No clinic',el('ul',{class:'det-list'},...ss.map(s=>sessionRow(src,c,s,ids))))));
  };
  const leave=()=>scheduleLeave(ctx.me,day,addDays(day,1),src.revisions!).p.then(r=>r.availability.filter(a=>a.counts_as_unavailable!==false&&toLocal(a.start,zone).slice(0,10)<=day&&toLocal(new Date(Date.parse(a.end)-1).toISOString(),zone).slice(0,10)>=day));
  const away=()=>reading('leave',leave,rows=>{
    if(!rows.length)return emptyLine('Nobody is away');
    const people=unique(rows.map(a=>a.person_id));
    return el('div',{class:'det'},el('ul',{class:'det-list'},...rows.map(a=>el('li',{class:'det-person'},detailsChip({kind:'person',id:a.person_id},nameIn(ctx,a.person_id),{icon:null,siblings:people,class:'plain'}),
      el('small',{},`until ${formatDay(new Date(Date.parse(a.end)-1).toISOString(),zone)}`)))));});
  const draft=src.draft,planner=ctx.permits(CAPABILITY.COORDINATOR,CAPABILITY.APPROVER,CAPABILITY.PROGRAMME_LEAD,CAPABILITY.AUDITOR);
  const wished=(draft?.wishes||[]).filter(w=>w.first_day<=day&&day<=w.last_day),wishers=unique(wished.map(w=>String(w.person_id)));
  // A session still in the rota opens; one that was removed is named by its duty and time.
  const changedSession=(s:Row)=>{const now=src.shifts.find(x=>x.id===s.id),name=`${now?String(now.type_snapshot?.name||''):labelOf(rowsOf(ctx,'assignment_types').find(t=>t.id===s.assignment_type_id))||'Session'} ${formatTime(s.start,zone)}`;
    return now?detailsChip({kind:'session',id:String(s.id)},name,{icon:null}):el('b',{},bidi(name));};
  const people=[...on].map(([id,ss])=>({id,n:Math.round(hours(id,ss)*10)/10,sub:ss.map(s=>`${String(s.type_snapshot?.name||'')} ${formatTime(s.start,zone)}`).join(', ')}));
  return {tabs:[
    {key:'overview',label:'Clinics',build:clinics},
    {key:'people',label:'On duty',count:on.size,build:()=>el('div',{class:'det'},peopleList(ctx,people,['hour','hours'],'Nobody is on duty',true,'h'))},
    ...(src.revisions?[{key:'away',label:'Away',count:leave().then(rows=>unique(rows.map(a=>a.person_id)).length),build:away}]:[]),
    ...(draft&&planner?[{key:'wishes',label:'Wishes',count:wished.length,build:()=>el('div',{class:'det'},wished.length?el('ul',{class:'det-list'},...wished.map(w=>el('li',{class:'det-person'},
        detailsChip({kind:'person',id:String(w.person_id)},nameIn(ctx,String(w.person_id)),{icon:null,siblings:wishers,class:'plain'}),el('small',{},wishWords(w,rowsOf(ctx,'assignment_types')))))):emptyLine('No wishes on this day'))},
      {key:'changes',label:'Changes',build:()=>dayChanges(ctx,draft.id,day,changedSession)}]:[]),
  ],foot:[button('Open the day',()=>host.day(day),'secondary small')]};
}
const DAY=/^\d{4}-\d{2}-\d{2}$/;
function dayView(host:DetailsHost,day:string):DetailsView|null{
  if(!DAY.test(day)||Number.isNaN(Date.parse(day)))return null;
  const held=detailsSource(),inside=held&&day>=held.from&&day<=held.to?held:null;
  return {title:formatDay(day,'UTC',true),siblings:inside?daysBetween(inside.from,inside.to):[addDays(day,-1),day,addDays(day,1)],
    load:()=>{const s=detailsSource();return s&&day>=s.from&&day<=s.to?dayBody(host,s,day):host.read(day,day).then(x=>dayBody(host,x,day));}};
}

/** Everyone who shares a session with this person, with how many, and as whose supervisor or trainee. */
export function workedWith(shifts:readonly Row[],id:string){
  const out=new Map<string,{n:number;supervises:boolean;supervised:boolean}>();
  for(const s of shifts){if(isClosed(s))continue;
    const on=(s.participants||[]) as Row[],mine=on.filter(p=>p.person_id===id);if(!mine.length)continue;
    for(const other of peopleOn(s)){if(other===id)continue;const was=out.get(other)||{n:0,supervises:false,supervised:false};
      was.n++;was.supervised||=mine.some(p=>p.supervisor_person_id===other);
      was.supervises||=on.some(p=>p.person_id===other&&p.supervisor_person_id===id);out.set(other,was);}}
  return [...out].map(([other,x])=>({id:other,...x}));
}
let registered:DetailsHost|null=null;
/** A person's Team tab: who they work with most in the days on screen (elsewhere, the four weeks from this one). */
export function personTeam(id:string):HTMLElement{
  const paint=(src:DetailsSource)=>el('div',{class:'det'},el('p',{class:'det-range'},rangeWords(src)),
    peopleList(src.ctx,workedWith(src.shifts,id).map(x=>({id:x.id,n:x.n,sub:[x.supervised?'Supervises them':'',x.supervises?'Supervised by them':''].filter(Boolean).join(' · ')||undefined})),['session together','sessions together'],'No shared sessions in these days'));
  const held=detailsSource();if(held)return paint(held);
  return registered?reading('their team',()=>sourceNow(registered!),paint):el('div',{});
}

/** Registered once by app.ts. */
export function registerDetailsRecords(host:DetailsHost){
  registered=host;
  for(const kind of RECORD_KINDS)provideDetails(kind,{view:id=>recordView(host,kind,id)});
  provideDetails('day',{view:id=>dayView(host,id)});
}
