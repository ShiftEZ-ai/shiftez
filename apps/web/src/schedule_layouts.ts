/** The new Schedule's other layouts behind one door: what the page has (its sessions, its view, how the view names and
 *  colours things) becomes the board each layout is drawn from. The page loads this only when it draws one of them. */
import {bidi,el,labelOf,toLocal} from './dom.js';
import {addDays,isWeekend,waitsForCheck} from './planner_logic.js';
import {coverOf,weekView} from './planner_week.js';
import {bucketsOf} from './schedule_axes.js';
import {isTime} from './schedule_dimensions.js';
import {openPlacesOf} from './schedule.js';
import {displayName,distinctNames,fullNameOf,paperLabels} from './person_label.js';
import {wbIcon} from './wb_icons.js';
import {wbDim,type Dims} from './wb_dims.js';
import {checksShown,dayNumbers,factsOf,planned,planningShown,type DayNumbers,weekdayOf,type LayoutBoard,type OpenKind,type Shown} from './schedule_layout.js';
import {monthLayout} from './schedule_month.js';
import {getSchedulePatcher} from './schedule_patch.js';
import {rowsWithSaving,withSaving} from './saving_shown.js';
import {hoursLayout} from './schedule_hours.js';
import {yearLayout,type YearDays} from './schedule_year.js';
import {coverageLayout,dayColumns,type CoverColumn} from './schedule_coverage.js';
import {boardLayout} from './schedule_board.js';
import {matrixLayout,type MatrixColumn} from './schedule_matrix.js';
import {ITEM_DRAWS,itemParts,itemWords,propertiesOf,type PropKey} from './schedule_item.js';
import type {WeekHooks} from './planner_week.js';
import type {Legend} from './dom.js';
import type {Context} from './forms.js';
import type {ScheduleView,WbDim} from './wb_view.js';
import type {Row,WorkspaceData} from './types.js';

export type OtherLayout='hours'|'month'|'year'|'coverage'|'board'|'grid'|'people';
export const isOtherLayout=(layout:string):layout is OtherLayout=>['hours','month','year','coverage','board'].includes(layout);
export interface LayoutsInput{
  /** Two drafts: what differs. */marks?:LayoutBoard['marks'];
  ctx:Context;data:WorkspaceData;/** Filtered, in the days shown. */sessions:readonly Row[];days:readonly string[];today:string;zone:string;weekStart:number;
  view:ScheduleView;dims:Dims;legend:Legend;name:(person:Row|undefined)=>string;
  open:(kind:OpenKind,id:string,siblings?:readonly string[])=>void;go:LayoutBoard['go'];fill?:(session:Row)=>void;
  /** Changes one option of the view (kept, or saved, by the page). */change:(edit:(view:ScheduleView)=>void,o?:{/** Opens or closes a part: a locked view allows it too. */showing?:boolean})=>void;
  /** The Filter's own switches: sessions with open places, sessions that must be fixed. */only?:{open:boolean;fix:boolean};
  /** The page's menus, selection, proposal and Fix list, as its Week grid has them. */hooks?:WeekHooks;
  /** For paper: nothing to press, every name whole, no line for now. */paper?:boolean;
  /** The page's "nothing here" and its next step. */empty?:()=>HTMLElement;
  /** People away on a day, where this reader may see leave. */away?:(day:string)=>number;
  /** The week around a single day, from the day summaries: the page may hold that one day's sessions alone. */week?:{days:Promise<YearDays|null>;source:string};
  year?:{of:number;days:YearDays;drafts:readonly string[];create?:(month:string)=>void;checks:boolean}}

/** The properties a card writes under its heading; its time, people and marks are drawn. */
const CARD_WORDS=new Set<PropKey>([...ITEM_DRAWS.card].filter(k=>!['label','time','lead','overtime','supervisor','open','rule'].includes(k)));
/** "Heart failure": HF, "Room 12": R12. */
export const shortMark=(name:string)=>{const words=name.match(/[\p{L}]+|\d+/gu)||[];return words.length===1?words[0].slice(0,2):words.slice(0,3).map(w=>/\d/.test(w)?w:w[0].toUpperCase()).join('').slice(0,3);};
/** A value of the person dimension is that person; an open place ('') is nobody. */
const personOf=(dim:WbDim,key:string)=>dim==='person'&&key?{person:key}:{};
export function boardOf(i:LayoutsInput):LayoutBoard{
  const {view:v,dims}=i,people=new Map((i.ctx.catalogues.people||[]).map(p=>[String(p.id),p])),names=new Map<string,string>();
  // Two people whose short names are the same say more of them, as the grid does.
  const said=i.name===displayName?(i.paper?paperLabels:distinctNames)(i.sessions.flatMap(s=>(s.participants as Row[]).map(p=>people.get(String(p.person_id))))):i.name;
  // A value without an icon of its own is told apart by its initials: the same icon on every row would say nothing.
  const shown=(dim:WbDim,key:string):Shown=>{const icon=dims.icon(dim,key),name=dims.name(dim,key);return {key,name,hue:dims.hue(dim,key),icon:()=>icon&&(icon!==wbDim(dim).icon||dim==='part')?wbIcon(icon,12):icon?el('span',{class:'wl-code'},bidi(shortMark(name))):null,...personOf(dim,key)};};
  const duties=new Map<string,Shown>(),wishes=new Map<string,number>();
  for(const w of i.data.wishes||[])for(let d=String(w.first_day);d<=String(w.last_day);d=addDays(d,1))wishes.set(d,(wishes.get(d)||0)+1);
  const shows=new Map(propertiesOf(v.props,v.layout==='month'?'pill':v.layout==='hours'?'bar':'card').map(p=>[p.key,!!p.on]));
  // A colour rule may name a person: the session takes the first of its own duties'.
  return {ctx:i.ctx,data:i.data,sessions:[...i.sessions].sort(dims.compare),days:i.days,today:i.today,zone:i.zone,weekStart:v.weekStart??i.weekStart,legend:i.legend,
    name:id=>{let n=names.get(id);if(n===undefined)names.set(id,n=said(people.get(id)));return n;},fullName:id=>fullNameOf(people.get(id)),
    groupLabel:v.group==='none'?'':wbDim(v.group).label,
    groups:list=>dims.groups(list).filter(g=>g.sessions.length).map(g=>({shown:v.group==='none'?{key:g.key,name:g.name,hue:g.hue,icon:()=>null}:shown(v.group as WbDim,g.key),sessions:g.sessions})),
    duty:s=>{const k=String(s.assignment_type_id);let d=duties.get(k);if(!d)duties.set(k,d=shown('type',k));return d;},tint:s=>dims.tint(s),
    open:i.open,go:i.go,fill:i.fill,away:v.layers.leave?i.away:undefined,wishes:v.layers.wishes&&i.data.wishes?.length?d=>wishes.get(d)||0:undefined,
    marks:i.marks,hooks:i.paper?undefined:i.hooks,shown:(d,k)=>shown(d as WbDim,k),shows:k=>shows.get(k)!==false,heads:v.head,density:v.size.density,shadeWeekends:v.shadeWeekends};
}
/** The seven days around `day`, from the view's first weekday. */
export const weekAround=(day:string,weekStart:number)=>{const first=addDays(day,-((weekdayOf(day)-weekStart+7)%7));return Array.from({length:7},(_,n)=>addDays(first,n));};

/** A duty type's usual times, from its own definition: "What differs" in Month names a session at other times. */
function usualTimes(ctx:Context){
  const types=new Map((ctx.catalogues.assignment_types||[]).map(t=>[String(t.id),t.definition?.default_timing as Row|undefined]));
  return (s:Row)=>{const t=types.get(String(s.assignment_type_id));return t?.start_time&&t.end_time?{start:String(t.start_time),end:String(t.end_time)}:null;};
}
/** The sessions of the days shown: the page may hand over a whole rota. By the hour, a night that runs into the day too. */
export function inDays(sessions:readonly Row[],days:readonly string[],zone:string,carried:boolean):Row[]{
  const shown=new Set(days),first=days[0];
  return sessions.filter(s=>{const from=toLocal(s.start,zone).slice(0,10);if(shown.has(from))return true;
    const to=carried&&from<first?toLocal(s.end,zone):'';return to>first+'T00:00'&&to.slice(0,10)>=first;});
}
/** How many people are away on each day: leave that stops duties, each person once. */
export function awayByDay(leave:readonly {person_id:string;start:string;end:string;retracted?:boolean|null;counts_as_unavailable?:boolean|null}[],zone:string):Map<string,number>{
  const on=new Map<string,Set<string>>();
  for(const a of leave){if(a.retracted||a.counts_as_unavailable===false)continue;
    const last=toLocal(new Date(Date.parse(a.end)-1).toISOString(),zone).slice(0,10);
    for(let d=toLocal(a.start,zone).slice(0,10);d<=last;d=addDays(d,1)){const l=on.get(d);if(l)l.add(a.person_id);else on.set(d,new Set([a.person_id]));}}
  return new Map([...on].map(([d,p])=>[d,p.size]));
}
/** What the page's footer says of the layout drawn. */
export interface Drawn{/** The layout's own switch, beside the key. */tools?:HTMLElement;/** Year: days that need attention. */attention?:number;/** Day: sessions that differ from what is published. */changes?:number}
function filteredSessions(given:LayoutsInput,f:ReturnType<typeof factsOf>){
  if(!given.only?.open&&!given.only?.fix)return given.sessions;
  const cover=given.only.open?coverOf(given.data):null;
  return given.sessions.filter(s=>waitsForCheck(given.data.workspace,s)||(!cover||!!cover.get(s.id)?.gap)&&(!given.only?.fix||f.of(s).must.length>0));
}
export function patchLayout(host:HTMLElement,given:LayoutsInput,dryRun=false,planOut?:{commit?:()=>boolean}):boolean{
  const patch=getSchedulePatcher(host);
  if(!patch||given.view.layout!=='month'||given.paper)return false;
  const f=factsOf(given),kept=filteredSessions(given,f);
  const i={...given,sessions:inDays(planned(given,kept),given.days,given.zone,false)},{view:v}=i;
  if(!i.sessions.length)return false;
  const b=boardOf(i),around=f.byDay(planned(given,kept));
  const innerPlan=planOut?{} as {commit?:()=>boolean}:undefined;
  const ok=patch({board:b,options:{show:v.monthShow==='rows'?'names':v.monthShow,cells:v.cells,whole:i.paper,props:v.props,usual:usualTimes(i.ctx),around:(day:string)=>around.get(day)||[]},dryRun,planOut:innerPlan});
  if(ok&&dryRun&&planOut&&innerPlan?.commit){
    let run:(()=>boolean)|null=innerPlan.commit;
    let keptIds:string[]|null=i.sessions.map(s=>String(s.id));
    innerPlan.commit=undefined;
    planOut.commit=()=>{
      const fn=run,ids=keptIds;
      run=null;keptIds=null;
      if(!fn)return false;
      const done=fn();
      if(done&&ids)weekView.kept=ids;
      return done;
    };
  }
  if(ok&&!dryRun)weekView.kept=i.sessions.map(s=>String(s.id));
  return ok;
}
export function drawLayout(host:HTMLElement,given:LayoutsInput):Drawn{
  if(given.view.layout!=='month'){
    const rotaId=String(given.data.workspace.id);
    given={...given,data:withSaving(given.data),sessions:rowsWithSaving(given.sessions,rotaId)};
  }
  const f=factsOf(given),kept=filteredSessions(given,f),flat=given.view.layout==='month'||given.view.layout==='board';
  const i={...given,sessions:inDays(flat?planned(given,kept):kept,given.days,given.zone,given.view.layout==='hours')},{view:v,dims}=i,b=boardOf(i);if(v.layout!=='year')weekView.kept=i.sessions.map(s=>String(s.id));host.classList.add('wl-host');host.classList.toggle('wl-paper',!!i.paper);
  if(v.size.text)host.style.setProperty('--wl-text',v.size.text+'px');
  if(v.layout==='year'){if(i.year)return yearLayout(host,b,i.year.days,{year:i.year.of,show:v.yearShow,setShow:show=>i.change(x=>{x.yearShow=show;}),drafts:i.year.drafts,create:i.paper?undefined:i.year.create,checks:i.year.checks});return {};}
  const none=i.empty&&!i.sessions.length?i.empty():null;
  if(none&&v.layout!=='hours'&&v.layout!=='month'){host.replaceChildren(none);return {};}
  if(v.layout==='month'){
    const around=f.byDay(planned(given,kept));
    monthLayout(host,b,{show:v.monthShow==='rows'?'names':v.monthShow,cells:v.cells,whole:i.paper,props:v.props,usual:usualTimes(i.ctx),around:day=>around.get(day)||[]});if(none)host.append(none);return {};}
  if(v.layout==='hours'){
    // The day itself as drawn; the week's others from their summaries, which know nothing of a filter: then they say none.
    // They come when they are read: the day never waits for them.
    const own=factsOf(b).byDay(planned(b,i.sessions));let others:YearDays|null=null;
    const numbers=(day:string):DayNumbers|null=>{
      if(i.days.includes(day))return dayNumbers(b,own.get(day)||[]);
      const e=others?.days[day]?.find(x=>x.source===i.week!.source)||others?.days[day]?.find(x=>others!.sources.find(s=>s.id===x.source)?.kind==='published');
      if(!e)return null;
      const have=e.away?.people_on??e.people_on??e.places_filled??0,checks=checksShown(b),planning=planningShown(b),need=planning?e.places_needed??0:0,short=planning&&(openPlacesOf(e)>0||have<need);
      return {fix:checks?(e.sessions_to_fix??0)+(e.away?.to_fix??0):0,have,need,short,over:planning&&!short&&have>need,pct:need?Math.min(100,Math.round(have/need*100)):0,sessions:e.sessions,old:e.sessions_waiting??0};};
    const drawn=hoursLayout(host,b,{window:v.window,props:v.props,still:i.paper,week:i.paper?undefined:weekAround(i.days[0],b.weekStart),numbers,later:i.week?.days.then(d=>{others=d;})});if(none)host.append(none);return drawn;}
  // Coverage and Board: their columns are days, buckets of days (week, weekday, month) or the values of a dimension.
  const by=v.columns==='day'||v.columns==='date'?'day':v.columns;
  const board=(columns?:{shown:Shown;sessions:Row[]}[])=>{
    const props=v.props?.length?propertiesOf(v.props,'card'):null;
    boardLayout(host,b,{still:i.paper,written:props?s=>itemWords(itemParts(b.ctx,s,'',b.zone,props,{only:CARD_WORDS})).join(' · '):undefined,compare:v.sort.length?dims.compare:undefined,columns});
    return {};
  };
  // The status Board makes its own columns from the drawn sessions' facts.
  if(v.layout==='board'&&by==='status')return board();
  let columns:CoverColumn[],columnOf:(s:Row)=>string;
  if(by==='day'){columns=dayColumns(b);columnOf=s=>factsOf(b).of(s).day;}
  else if(isTime(by)){const buckets=bucketsOf([...i.days],by,b.weekStart,i.zone,i.today);columns=buckets.list.map(c=>({key:c.key,head:c.head,sub:c.sub,label:c.label}));columnOf=s=>buckets.of(factsOf(b).of(s).day);}
  else{const dim=by as WbDim;columns=dims.ordered(dim,new Set(i.sessions.flatMap(s=>dims.sessionKeys(dim,s)))).map(k=>({key:k,head:dims.name(dim,k),label:dims.name(dim,k),...personOf(dim,k)}));columnOf=s=>dims.keys(dim,s)[0];}
  if(v.layout==='board'){
    const dim=isTime(by as string)||by==='day'?null:by as WbDim,put=new Map<string,Row[]>();
    for(const s of i.sessions){const k=columnOf(s),l=put.get(k);if(l)l.push(s);else put.set(k,[s]);}
    const shown=(c:CoverColumn):Shown=>{const icon=dim&&dims.icon(dim,c.key);return {key:c.key,name:c.label,hue:dim?dims.hue(dim,c.key):'slate',icon:()=>icon?wbIcon(icon,12):null,person:c.person};};
    return board(columns.filter(c=>put.has(c.key)).map(c=>({shown:shown(c),sessions:put.get(c.key)!})));}
  // A group is kept by its name, as the Week and People grids keep it: closed in one, it can be opened in the other.
  const toggle=(k:string)=>i.change(x=>{const name=dims.name(v.group as WbDim,k),had=x.flipped.includes(k)||x.flipped.includes(name);x.flipped=had?x.flipped.filter(f=>f!==k&&f!==name):[...x.flipped,name];},{showing:true});
  if(v.layout==='grid'){
    const day=(d:string):MatrixColumn=>({key:d,day:d,head:'',label:d,weekend:isWeekend(d),today:d===i.today});
    const time=isTime(by as string)||by==='day',dim=time?null:by as WbDim;
    matrixLayout(host,b,{still:i.paper,view:v,dims,columns:by==='day'?i.days.map(day):columns,columnsOf:(s,p)=>dim?dims.keys(dim,s,p):[columnOf(s)],
      toggle});return {};}
  // Rows of duties say their time and place too; any other rows are the view's own.
  const places=new Map((i.ctx.catalogues.locations||[]).map(l=>[String(l.id),labelOf(l)]));
  const rows=v.rows,rowDim=rows!=='none'&&rows!=='duty'&&rows!=='type'&&!wbDim(rows).person?rows:null;
  const shut=new Set(dims.groups(i.sessions).filter(g=>!dims.isOpen(g)).map(g=>g.key));
  coverageLayout(host,b,{still:i.paper,columns,columnOf,place:s=>places.get(String(s.location_id))||'',totals:v.totals?.length!==0,shut:k=>shut.has(k),lines:rowDim?list=>dims.groups(list,rowDim).filter(g=>g.sessions.length).map(g=>({key:g.key,duty:b.shown!(rowDim,g.key),time:'',start:0,place:'',sessions:g.sessions})):undefined,
    toggle});
  return {};
}
