/** What a view can put on rows, columns and groups, read once for a draw: the values of a session or of one duty, their
 *  names, icons and colours, and the view's own order, hidden values, filter and sort. Values are record ids, so a
 *  renamed clinic keeps its place, colour and icon in every saved view. */
import {collator,colourOf,departmentTimeZone,formatTime,formatDay,labelOf,rankColour,toLocal,typeColour} from './dom.js';
import {activeOn} from './forms.js';
import {fullNameOf} from './person_label.js';
import {coverOf,dutyColour,openPlaces,roleGap} from './planner_week.js';
import {absentFrom,findingAppliesTo,findingsNow,isClosed,outOfDate,waitsForCheck,hasCheck} from './planner_logic.js';
import {teamOf} from './planner_teams.js';
import {timeOfDayAt} from './times_of_day.js';
import {DIMENSIONS,isDim,personTags,priorityTag} from './schedule_dimensions.js';
import type {Conditions,TimeOfDay} from './generated.js';
import type {Row,WorkspaceData} from './types.js';
import type {WbIcon} from './wb_icons.js';
import type {ScheduleView,SortField,WbDim,WbStatus} from './wb_view.js';

/** `key` is what a view saves; `person` is read from the person on the duty, as on that day. */
export type WbDimension={key:WbDim;label:string;many:string;icon:WbIcon;person:boolean;/** The value nothing has. */empty:string};
const ICONS:Record<string,WbIcon>={type:'tag',service:'service',location:'map-pin',time:'clock',person:'user',rank:'award',programme:'graduation-cap',tag:'hash'};
const cap=(s:string)=>s[0].toUpperCase()+s.slice(1);
export const WB_DIMS:readonly WbDimension[]=[
  ...DIMENSIONS.map(d=>({key:d.key as WbDim,label:d.label,many:cap(d.many),icon:ICONS[d.key],person:d.person,empty:d.empty})),
  {key:'duty',label:'Duty',many:'Duties',icon:'briefcase',person:false,empty:'No duty'},
  {key:'team',label:'Supervision team',many:'Supervision teams',icon:'network',person:true,empty:'No team'},
  {key:'part',label:'Time of day',many:'Times of day',icon:'sun',person:false,empty:'No time'},
  {key:'status',label:'Status',many:'Statuses',icon:'circle-alert',person:false,empty:'Not checked'},
  {key:'date',label:'Day',many:'Days',icon:'calendar',person:false,empty:'No day'}];
export const wbDim=(key:WbDim)=>WB_DIMS.find(d=>d.key===key)!;
/** What a session is said to be when it is grouped by status, worst first. */
export const STATUS_GROUPS:readonly {key:string;name:string;icon:WbIcon}[]=[{key:'breaks',name:'Must fix',icon:'triangle-alert'},{key:'open',name:'Needs cover',icon:'circle-alert'},
  {key:'improve',name:'Could improve',icon:'info'},{key:'closed',name:'Closed',icon:'door-closed'},{key:'staffed',name:'Staffed',icon:'check'}];
/** The quick filters, in the order they are offered. */
export const STATUS_FILTERS:readonly {key:WbStatus;name:string;icon:WbIcon}[]=[{key:'breaks',name:'Breaks a rule',icon:'triangle-alert'},{key:'open',name:'Open places',icon:'plus'},
  {key:'improve',name:'Could improve',icon:'info'},{key:'away',name:'Someone is away',icon:'palmtree'},{key:'overtime',name:'Overtime',icon:'clock-plus'},{key:'locked',name:'Locked',icon:'lock'},{key:'staffed',name:'Fully staffed',icon:'check'}];

/** A Filter tree on sessions, as today's page reads it (app.ts sessionTest). */
export type SessionTest=(tree:Conditions)=>{keeps:(s:Row)=>boolean;keepsFor:(s:Row,person:string)=>boolean};
export interface DimSource{catalogues:Record<string,Row[]>;/** Null on a page without a rota: no status, cover or trouble. */data:WorkspaceData|null;
  times:readonly TimeOfDay[];zone?:string;/** A person's name as this view writes it. */name:(person:Row|undefined)=>string;test:SessionTest}
export type DimGroup={key:string;name:string;icon:WbIcon|null;hue:string;sessions:Row[]};
const NONE='';
/** Whether a person dimension has no value because nobody is on the place, not because the person has none. */
export const OPEN_NAMED=new Set<WbDim>(['person','rank']);

export function dimensions(src:DimSource,view:ScheduleView){
  const {catalogues,data}=src,zone=src.zone||departmentTimeZone(),shifts=(data?.shifts||[]) as unknown as Row[];
  const index=(kind:string)=>new Map((catalogues[kind]||[]).map((r,i)=>[r.id,{row:r,at:i}] as const));
  const lazy=<T>(make:()=>T)=>{let got:{v:T}|undefined;return ()=>(got??={v:make()}).v;};
  const kinds={service:lazy(()=>index('services')),type:lazy(()=>index('assignment_types')),location:lazy(()=>index('locations')),
    person:lazy(()=>index('people')),rank:lazy(()=>index('categories')),programme:lazy(()=>index('programmes'))};
  const kindOf=(d:WbDim)=>d==='team'?kinds.person():d in kinds?kinds[d as keyof typeof kinds]():undefined;
  const byPerson=(kind:string)=>lazy(()=>{const m=new Map<string,Row[]>();for(const r of catalogues[kind]||[]){const l=m.get(r.person_id);if(l)l.push(r);else m.set(r.person_id,[r]);}return m;});
  const ranks=byPerson('memberships'),programmes=byPerson('programme_memberships'),tagRecords=lazy(()=>personTags(catalogues));
  const starts=new Map<string,string>(),local=(s:Row)=>{let v=starts.get(s.id);if(!v)starts.set(s.id,v=toLocal(s.start,zone));return v;};
  const dayOf=(s:Row)=>local(s).slice(0,10);

  // ---- what the rota's last check says of each session, read once
  const checked=lazy(()=>{
    const cover=data?coverOf(data):new Map(),error=new Set<string>(),warning=new Set<string>(),wide:Row[]=[];
    for(const f of findingsNow(data?.workspace)){
      if(f.shift_id)(f.severity==='error'?error:warning).add(f.shift_id);
      if(Array.isArray(f.detail?.affected_shift_ids))wide.push(f);}
    for(const f of wide)for(const s of shifts)if(findingAppliesTo(f,s.id))(f.severity==='error'?error:warning).add(s.id);
    return {cover,error,warning,old:outOfDate(data?.workspace),known:hasCheck(data?.workspace)};});
  const isStatus=(s:Row,k:WbStatus):boolean=>{const c=checked();
    return k==='breaks'?c.error.has(s.id):k==='open'?!isClosed(s)&&!!c.cover.get(s.id)?.gap:k==='improve'?c.warning.has(s.id)
      :k==='away'?absentFrom(s,data?.workspace.status||'',findingsNow(data?.workspace)).size>0:k==='overtime'?(s.participants||[]).some((p:Row)=>p.overtime)
      :k==='locked'?!!s.locked:!isClosed(s)&&c.known&&!c.old.has(String(s.id))&&!c.cover.get(s.id)?.gap&&!c.error.has(s.id);};
  /** Whether a quick filter keeps a session. One that waits for its check may be any of what a check says, so it stays,
   *  with its clock: dropped, it would look as if nothing were wrong. */
  const fromCheck=(k:WbStatus)=>k!=='locked'&&k!=='overtime';
  const keepsStatus=(s:Row,k:WbStatus)=>isStatus(s,k)||fromCheck(k)&&waitsForCheck(data?.workspace,s);
  const statusKey=(s:Row)=>isClosed(s)?'closed':isStatus(s,'breaks')?'breaks':isStatus(s,'open')?'open':checked().old.has(String(s.id))?NONE:isStatus(s,'improve')?'improve':checked().known?'staffed':NONE;
  const openOf=(s:Row)=>openPlaces(checked().cover.get(s.id));
  const gapOf=(s:Row)=>data?roleGap(data,s.id,checked().cover.get(s.id)):'';
  /** Bigger is worse: what must be fixed, then open places, then what could improve. */
  const trouble=(s:Row)=>isClosed(s)?0:(isStatus(s,'breaks')?1000:0)+(isStatus(s,'open')?100+openOf(s):0)+(isStatus(s,'improve')?1:0);

  // ---- values
  const memo=new Map<string,string[]>();
  /** The ids `dim` has for a session, or for one person's duty on it; `['']` is none, or an open place. */
  function keys(dim:WbDim,s:Row,p?:Row):string[]{
    const pid=wbDim(dim).person?String(p?.person_id||''):'',id=dim+'|'+s.id+'|'+pid,hit=memo.get(id);if(hit)return hit;
    const day=dayOf(s),on=(list:Row[]|undefined,key:string)=>(list||[]).filter(r=>activeOn(r,day)).map(r=>String(r[key]));
    const out=dim==='service'?[[...(s.service_ids||[]) as string[]].sort().join('+')]:dim==='type'?[s.assignment_type_id]:dim==='location'?[s.location_id]
      :dim==='time'?[`${formatTime(s.start,zone)}–${formatTime(s.end,zone)}`]:dim==='part'?[timeOfDayAt(src.times,local(s).slice(11,16)).code]
      :dim==='duty'?[[s.assignment_type_id,s.location_id,keys('time',s)[0]].join('|')]:dim==='status'?[statusKey(s)]:dim==='date'?[day]:!pid?[NONE]:dim==='person'?[pid]
      :dim==='rank'?on(ranks().get(pid),'category_id'):dim==='programme'?on(programmes().get(pid),'programme_id')
      :dim==='team'?[teamOf(s.participants||[],p as Parameters<typeof teamOf>[1])]:(kinds.person().get(pid)?.row.tags||[]) as string[];
    const kept=[...new Set((out as unknown[]).map(x=>String(x||'')).filter(Boolean))],value=kept.length?kept:[NONE];
    memo.set(id,value);return value;
  }
  /** Every value a session has on `dim`, its people's included; an open place adds the empty one. */
  function sessionKeys(dim:WbDim,s:Row):string[]{
    if(!wbDim(dim).person)return keys(dim,s);
    const out=new Set<string>();for(const p of s.participants||[])for(const k of keys(dim,s,p))out.add(k);
    if(!out.size||OPEN_NAMED.has(dim)&&openOf(s)>0)out.add(NONE);return [...out];
  }
  const typeNames=new Map<string,string>();for(const s of shifts)if(s.type_snapshot?.name)typeNames.set(s.assignment_type_id,s.type_snapshot.name);
  function name(dim:WbDim,key:string):string{
    if(key===NONE)return OPEN_NAMED.has(dim)?'Open places':wbDim(dim).empty;
    if(dim==='person'||dim==='team')return src.name(kinds.person().get(key)?.row)||fullNameOf(undefined);
    if(dim==='service')return key.split('+').map(id=>labelOf(kinds.service().get(id)?.row)).sort(collator.compare).join(' + ');
    if(dim==='type')return kinds.type().has(key)?labelOf(kinds.type().get(key)!.row):typeNames.get(key)||labelOf(undefined);
    if(dim==='duty'){const [type,place,time]=key.split('|');return [name('type',type),name('location',place),time].join(' · ');}
    if(dim==='part')return src.times.find(t=>t.code===key)?.name||key;
    if(dim==='status')return STATUS_GROUPS.find(x=>x.key===key)?.name||key;
    if(dim==='date')return formatDay(key,'UTC');
    return kindOf(dim)?labelOf(kindOf(dim)!.get(key)?.row):key;
  }
  // ---- icons and colours: the view's own choice first, then the department's
  const chosen=(dim:WbDim,key:string)=>view.palette[dim==='team'?'person':dim]?.[key];
  const typePart=lazy(()=>{const m=new Map<string,string>();for(const s of shifts)if(!m.has(s.assignment_type_id))m.set(s.assignment_type_id,local(s).slice(11,16));return m;});
  const partIcon=(start:string):WbIcon=>start<'04:00'||start>='20:00'?'moon':start<'11:00'?'sunrise':start<'16:00'?'sun':'sunset';
  function icon(dim:WbDim,key:string):WbIcon|null{
    if(dim==='duty')return icon('type',key.split('|')[0]);const own=chosen(dim,key)?.icon;if(own)return own;if(key===NONE||dim==='person'||dim==='team'||dim==='date')return null;
    if(dim==='type'){const at=typePart().get(key);return at?partIcon(at):'tag';}
    if(dim==='part'){const at=src.times.find(t=>t.code===key)?.start;return at?partIcon(at):'sun';}
    return dim==='status'?STATUS_GROUPS.find(x=>x.key===key)?.icon||null:wbDim(dim).icon;
  }
  /** The tint's class is `duty-<hue>`. */
  function hue(dim:WbDim,key:string):string{
    if(dim==='duty')return hue('type',key.split('|')[0]);const own=chosen(dim,key)?.hue;if(own)return own;if(key===NONE)return 'slate';
    if(dim==='type')return typeColour(key,snapshotColour().get(key));
    if(dim==='rank')return rankColour(key);
    if(dim==='part')return src.times.find(t=>t.code===key)?.colour||'slate';
    if(dim==='status')return ({breaks:'coral',open:'amber',improve:'amber'} as Record<string,string>)[key]||'slate';
    return dim==='date'||dim==='time'?'slate':colourOf(dim==='tag'?undefined:kindOf(dim)?.get(key)?.row,dim==='tag'?key.toLowerCase():key);
  }
  const snapshotColour=lazy(()=>new Map(shifts.map(s=>[s.assignment_type_id as string,s.type_snapshot?.definition?.colour as string|undefined])));
  const tests=new Map<object,ReturnType<SessionTest>>(),testOf=(tree:Conditions)=>{let t=tests.get(tree);if(!t)tests.set(tree,t=src.test(tree));return t;};
  /** The colour of a session, or of one duty on it: the first colour rule that holds, else Colour by. */
  function tint(s:Row,p?:Row):string{
    for(const r of view.colourRules)if(r.when.conditions.length){const t=testOf(r.when);if(p?.person_id?t.keepsFor(s,p.person_id):t.keeps(s))return r.hue;}
    const by=view.colour;if(by==='none')return 'slate';
    if(by==='type')return chosen('type',s.assignment_type_id)?.hue||dutyColour(s);
    if(by==='tag'){const t=priorityTag(tagRecords().get(String(p?.person_id||'')),view.colourTags);return t?chosen('tag',t.id)?.hue||colourOf(t):'slate';}
    if(wbDim(by).person&&!p)return 'slate';
    return hue(by,keys(by,s,p)[0]);
  }
  // ---- order
  const collate=(dim:WbDim)=>(a:string,b:string)=>collator.compare(name(dim,a),name(dim,b));
  /** The order a dimension has of itself: the clock, the calendar, the department's rank order; the rest by name. */
  function natural(dim:WbDim){const by=collate(dim),end=(k:string)=>k===NONE?(OPEN_NAMED.has(dim)?-1:1):0;
    const place=(k:string):number=>dim==='rank'?kinds.rank().get(k)?.at??1e6:dim==='status'?STATUS_GROUPS.findIndex(x=>x.key===k):dim==='part'?src.times.findIndex(t=>t.code===k):0;
    if(dim==='duty'){const t=(k:string)=>k.split('|')[2]||'';return (a:string,b:string)=>t(a)<t(b)?-1:t(a)>t(b)?1:by(a,b);}
    return (a:string,b:string)=>end(a)-end(b)||place(a)-place(b)||(dim==='time'||dim==='date'?(a<b?-1:a>b?1:0):by(a,b));}
  /** The values as the view orders them. `sessions`: each value's, for Trouble and Most. */
  function ordered(dim:WbDim,values:Iterable<string>,sessions:(key:string)=>Row[]=()=>[]):string[]{
    const base=natural(dim),way=(dim===view.then&&dim!==view.group?view.thenDir:view.groupDir)==='desc'?-1:1,list=[...new Set(values)];
    const own=dim===view.group&&view.groupOrder==='own'?new Map(view.ownOrder.map((k,i)=>[k,i])):null;
    const worst=new Map(view.groupOrder==='trouble'?list.map(k=>[k,sessions(k).reduce((a,s)=>a+trouble(s),0)]):view.groupOrder==='most'?list.map(k=>[k,sessions(k).length]):[]);
    // Open places stay first and "No …" last, whichever way the rest runs.
    const end=(k:string)=>k===NONE?(OPEN_NAMED.has(dim)?-1:1):0,by=view.groupOrder==='az'?collate(dim):base;
    return list.sort((a,b)=>own?.size?(own.get(a)??1e6)-(own.get(b)??1e6)||base(a,b):end(a)-end(b)||(worst.size?worst.get(b)!-worst.get(a)!||base(a,b):way*by(a,b)));
  }
  /** Every value a view may order, hide or colour, whether or not a session has it now. */
  function all(dim:WbDim,sessions:readonly Row[]=shifts):string[]{
    const seen=new Set<string>();for(const s of sessions)for(const k of sessionKeys(dim,s))seen.add(k);
    if(dim==='part')for(const t of src.times)seen.add(t.code);if(dim==='status')for(const x of STATUS_GROUPS)seen.add(x.key);
    if(isDim(dim)&&dim!=='person'&&dim!=='time'&&dim!=='tag')for(const [id,{row}] of kindOf(dim)||[])if(row.active!==false&&!row.archived)seen.add(id);
    return [...seen].sort(natural(dim));
  }
  /** `sessions` in the view's groups (`dim` its Group by unless given): ordered, without the hidden ones. A session is in
   *  each group one of its people is in. */
  function groups(sessions:readonly Row[],dim:WbDim|'none'=view.group):DimGroup[]{
    if(dim==='none')return [{key:NONE,name:'',icon:null,hue:'slate',sessions:[...sessions]}];
    const held=new Map<string,Row[]>(),main=dim===view.group,put=(k:string,s:Row)=>{const l=held.get(k);if(l)l.push(s);else held.set(k,[s]);};
    for(const s of sessions)for(const k of sessionKeys(dim,s))put(k,s);
    if(main&&!view.hideEmpty)for(const k of all(dim,sessions))if(!held.has(k))held.set(k,[]);
    return ordered(dim,held.keys(),k=>held.get(k)||[]).filter(k=>!main||!view.hiddenGroups.includes(k)).map(k=>({key:k,name:name(dim,k),icon:icon(dim,k),hue:hue(dim,k),sessions:held.get(k)!}));
  }
  /** Whether a group is open: the view's rule, turned round for those opened or closed by hand. An older view names
   *  them by their words. Where trouble opens a group, one with a session that waits for its check stays open: it may
   *  have any, and a group opened by hand must not close over it. */
  function isOpen(g:Pick<DimGroup,'key'|'name'|'sessions'>):boolean{
    if(view.open==='trouble'&&g.sessions.some(s=>waitsForCheck(data?.workspace,s)))return true;
    const flipped=view.flipped.includes(g.key)||view.flipped.includes(g.name);
    return (view.open==='all'||view.open==='trouble'&&g.sessions.some(s=>trouble(s)>=100||keepsStatus(s,'breaks')))!==flipped;}
  // ---- filter and sort
  const quick=(s:Row)=>!view.status.length||(view.statusMatch==='all'?view.status.every(k=>keepsStatus(s,k)):view.status.some(k=>keepsStatus(s,k)));
  /** The view's filter. The search is the page's own (it has words this does not read). */
  const matches=(s:Row)=>quick(s)&&(!view.filter?.conditions.length||testOf(view.filter).keeps(s));
  const filled=(s:Row)=>{const c=checked().cover.get(s.id);return c?.required?Math.min(1,c.available/c.required):1;};
  const hoursOf=(s:Row)=>(Date.parse(s.end)-Date.parse(s.start))/36e5;
  const SESSION:Partial<Record<SortField,(a:Row,b:Row)=>number>>={time:(a,b)=>a.start<b.start?-1:a.start>b.start?1:0,service:(a,b)=>natural('service')(keys('service',a)[0],keys('service',b)[0]),
    type:(a,b)=>natural('type')(keys('type',a)[0],keys('type',b)[0]),location:(a,b)=>natural('location')(keys('location',a)[0],keys('location',b)[0]),
    code:(a,b)=>collator.compare(String(a.type_snapshot?.definition?.code||''),String(b.type_snapshot?.definition?.code||'')),
    trouble:(a,b)=>trouble(b)-trouble(a),filled:(a,b)=>filled(a)-filled(b),hours:(a,b)=>hoursOf(a)-hoursOf(b),people:(a,b)=>(a.participants||[]).length-(b.participants||[]).length};
  /** The view's sort on sessions; ties by start, then duty type. */
  function compare(a:Row,b:Row):number{
    for(const {key,dir} of view.sort){const n=(SESSION[key]?.(a,b)||0)*(dir==='desc'?-1:1);if(n)return n;}
    return SESSION.time!(a,b)||SESSION.type!(a,b);}
  type Load={duties:number;hours:number};
  /** The view's sort on people, given each one's load in the days shown; ties by name. */
  const comparePeople=(load:(id:string)=>Load,day:string)=>{
    const rankAt=(id:string)=>Math.min(1e6,...(ranks().get(id)||[]).filter(m=>activeOn(m,day)).map(m=>kinds.rank().get(m.category_id)?.at??1e6)),byName=collate('person');
    const code=(id:string)=>String(kinds.person().get(id)?.row.short_code||'');
    const by:Partial<Record<SortField,(a:string,b:string)=>number>>={name:byName,code:(a,b)=>collator.compare(code(a),code(b)),rank:(a,b)=>rankAt(a)-rankAt(b),duties:(a,b)=>load(a).duties-load(b).duties,hours:(a,b)=>load(a).hours-load(b).hours};
    return (a:string,b:string)=>{for(const {key,dir} of view.sort){const n=(by[key]?.(a,b)||0)*(dir==='desc'?-1:1);if(n)return n;}return byName(a,b);};};
  return {keys,sessionKeys,name,icon,hue,tint,all,ordered,groups,isOpen,matches,compare,comparePeople,trouble,isStatus,keepsStatus,/** A quick filter asks what only a check says. */asksCheck:view.status.some(fromCheck),openOf,gapOf,dayOf,/** The local time a session starts. */clock:(s:Row)=>local(s).slice(11,16),cover:(s:Row)=>checked().cover.get(s.id)};
}
export type Dims=ReturnType<typeof dimensions>;
/** The dimensions a view may still choose for `slot`: rows, columns, the group and Then by are never the same one. */
export const takenBy=(v:ScheduleView,slot:'rows'|'columns'|'group'|'then')=>(key:string)=>key!=='none'&&(['rows','columns','group','then'] as const).some(s=>s!==slot&&v[s]===key);
