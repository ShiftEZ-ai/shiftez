/** The new Schedule beside today's: the page (app.ts schedulePage) keeps its loading, checks, permissions and commands;
 *  this gives it the tabs and settings of its views and the look its grids are drawn in. Loaded only while
 *  `workbenchOn('schedule')`, so today's page stays as fast as it is. */
import {nameByShown,el,legendMark,plural} from './dom.js';
import {onSessionReset} from './api.js';
import {collapsed,weekView,type GridLook} from './planner_week.js';
import {benchView,choosePlace,patchPeopleBench,peopleBench} from './wb_bench.js';
export {prepareGap} from './wb_bench.js';
import {band,HEAD_ICON,hourIcon,iconTile,summaryNodes} from './wb_grid.js';
import {STATUS_FILTERS,wbDim} from './wb_dims.js';
import {STATUS_OF_PERSON} from './wb_dim_defs.js';
import {PageView,type PageState} from './wb_page.js';
import {filteredStrip,viewTabs,viewTools} from './wb_tabs.js';
export {showAll} from './wb_tabs.js';
import {openSettings,settingsPanel,type SettingsHost} from './wb_settings.js';
import {scheduleStore} from './wb_store.js';
import {wbIcon} from './icons.js';
import {dayNumber,weekdayName} from './schedule_layout.js';
import {scheduleStyles} from './wb_switch.js';
import type {Dims} from './wb_dims.js';
import {setAxis,setLayout,type ScheduleView,type SortField,type WbDim} from './wb_view.js';
import type {Arrangement,Column} from './table_view.js';
import type {FilterName} from './export_filtered.js';
import type {Row} from './types.js';

/** Between a group's name and the one inside it, as the grids name what is closed (planner_week.ts). */
const INSIDE=' › ';
/** What the grid is drawn from beside today's options: the open view, and how it names and colours things. */
type Board={view:ScheduleView;dims:Dims;/** How many people are away on each day shown; null when the viewer may not read leave. */away?:()=>Promise<Map<string,number>>|null};
let page:PageView|null=null,opening:Promise<PageView>|null=null,session=0;
onSessionReset(()=>{page=opening=null;session++;});
export const openPage=()=>page;
/** The page's own view, kept for the visit; `settled`: from here on its changes draw. Made out of reach of the draw that
 *  opens it: what the listener can see stays in memory as long as the view does. */
function firstView(store:ReturnType<typeof scheduleStore>,state:PageState,redraw:()=>void){let settling=true;
  return {mine:new PageView(store,state,()=>{if(!settling)redraw();}),settled:()=>{settling=false;}};}
/** The open view, read once a visit: the address (`asked`) names it, or what was left open, or a default. */
export async function openSchedule(o:{planner:boolean;asked:string;/** The department's services, for a view of each that has several (ready_views.ts). */services:readonly {id:string;name:string}[];state:PageState;redraw:()=>void;/** What the address shows beside the view; `layout`: its own layout and period too. */address:(layout:boolean)=>void;
  /** This draw has the open view, with what its address asks for. */visited:boolean;/** The address names what must be seen (PageView.settle). `session`: one session, shown in the link's own layout. */link:{reveal:boolean;session:boolean}|null;/** The address cleared the search (PageView.settle). */cleared:boolean}):Promise<PageView>{
  if(page&&o.visited){page.settle();return page;}
  const later=!!opening;
  opening??=(async()=>{const store=scheduleStore({planner:o.planner,asked:o.asked,services:o.services,overtime:(m=>m.on?m.short:'')(legendMark('ot'))}),its=session;
    await store.ready;
    // Loading saved views may change the open view. Attach the redraw listener only after that initial state is ready,
    // so the first settlement is folded into this render instead of starting an unguarded second render.
    const {mine,settled}=firstView(store,o.state,o.redraw);
    // A default opens as it was saved; without one, a link's own period and layout are shown.
    mine.settle(true,()=>o.address(!!o.link?.session||!(o.asked||store.isDefault('personal')||store.isDefault('department'))),o.link);
    settled();
    if(its===session)page=mine;return mine;})().catch(e=>{opening=null;throw e;});
  const it=await opening;
  // A newer draw waited for the one that opened the view; what its own address asks for comes on top of what that chose.
  if(later){if(o.asked)await it.visit(o.asked,()=>o.address(false),o.link);else{o.address(true);it.settle(false,undefined,o.link,o.cleared);}}
  return it;
}
/** The grid and Month both put the leave count in the day heading. */
export const showsAwayCount=(v:ScheduleView)=>v.layers.leave&&v.head.away;
/** A day with far fewer sessions than the busiest is half as wide, so the busy days have room for names. */
const QUIET_DAY=.25;
const gridLook=(b:Board|null):GridLook=>{
  let away:Promise<Map<string,number>>|null|undefined;
  const session=(by:string)=>by!=='none'&&by!=='person'&&by!=='rank'&&by!=='programme'&&by!=='tag';
  const look:GridLook={
    heading:(toggle,by,open,all)=>{
      const name=toggle.querySelector('strong')?.textContent,key=!b||!all.length||by==='none'?'':session(by)?b.dims.keys(by as WbDim,all[0])[0]:b.dims.groups(all,by as WbDim).find(g=>g.name===name)?.key||'';
      toggle.prepend(wbIcon(open?'chevron-down':'chevron-right',14),iconTile(key&&b!.dims.icon(by as WbDim,key)||HEAD_ICON[by],key?b!.view.palette[by as WbDim]?.[key]?.hue:undefined));},
    row:(head,hour,s)=>{if(b&&!b.view.rowHead.icon)return;head.prepend(iconTile(b?.dims.icon('type',String(s.assignment_type_id))||hourIcon(hour)));},
    summary:cell=>b?.view.closed==='off'&&cell.shut?[]:b?.view.closed==='counts'?summaryNodes({...cell,shut:false}):summaryNodes(cell,b?.view.closed==='marks'),
    folded:()=>page?.keep(),
    groups:sessions=>b?b.dims.groups(sessions).map(g=>g.name):null,
    hides:name=>{const by=b?.view.group;return !!b&&!!by&&by!=='none'&&b.view.hiddenGroups.some(k=>b.dims.name(by,k)===name);},
    leaves:(s,p)=>!!b&&!!lacksSign(b.view)?.(s,p),
    teamRows:()=>b?.view.teamRows,
    rows:(x,y)=>{if(!b?.view.sort.length)return 0;
      // A row stands where its first session would by the same sort: its worst, its emptiest, its earliest.
      const first=(l:Row[])=>l.reduce((a,s)=>b.dims.compare(s,a)<0?s:a);return b.dims.compare(first(x),first(y));},
    person:(chip,p,s)=>{const form=b?.view.rankMark,key=b&&form&&form!=='none'?b.dims.keys('rank',s,p)[0]:'',said=chip.getAttribute('aria-label')||'';if(!b||!key){nameByShown(chip,said);return;}
      const name=b.dims.name('rank',key),icon=form==='icon'?b.dims.icon('rank',key):null;
      chip.prepend(el('span',{class:'wg-rank'+(icon?' duty-'+b.dims.hue('rank',key):''),'aria-hidden':'true'},icon?wbIcon(icon,12):name.slice(0,1)));
      nameByShown(chip,`${said}, ${name}`);},
    columns:(grid,heads,n)=>{const most=Math.max(...n);if(n.length<2||n.length>7||b?.view.size.column||!n.some(x=>x<most*QUIET_DAY))return;
      heads.forEach((h,i)=>h.classList.toggle('wg-slim',n[i]<most*QUIET_DAY));
      grid.style.setProperty('--wg-days',n.map(x=>x<most*QUIET_DAY?'minmax(96px,.5fr)':'minmax(var(--wk-col),1fr)').join(' '));},
    day:(head,day)=>{
      const top=head.querySelector<HTMLElement>('.wk-day-top');if(!top)return;
      if(b&&!(b.view.head.wish&&b.view.layers.wishes))top.querySelector('.wk-wish')?.remove();
      if(!b||!showsAwayCount(b.view))return;
      if(away===undefined)away=b.away?.()??null;
      // Read beside the page: a failed read is said once, by the people panel's own leave.
      void away?.then(n=>{const count=n.get(day);if(count)top.append(el('span',{class:'wg-away',role:'img','aria-label':`${count} away`,'data-tip':`${count} away`},wbIcon('palmtree',12),String(count)));},()=>{});},
    tint:b?(s,p)=>b.dims.tint(s,p):undefined,
    load:b?{form:b.view.totalForm,number:b.view.totalNumber,...(page?{open:()=>{if(page)openSettings(page.store,'totals');}}:{})}:undefined,
    table:b?{band,
      everyone:()=>(!b.view.hideEmpty||!!b.view.search)&&!b.view.filter?.conditions.length&&!b.view.status.length,leave:()=>b.view.layers.leave,
      day:(head,day,n,narrow)=>{
        const h=b.view.head,bar=n?.need&&h.count&&(!n.waiting||n.short)?el('span',{class:'wk-bar'+(n.short?' short':n.over?' over':''),'aria-hidden':'true'},el('span',{})):null;
        if(bar)(bar.firstChild as HTMLElement).style.setProperty('width',n!.pct+'%');
        const top=el('div',{class:'wk-day-top'},el('strong',{},weekdayName(day)),el('span',{},dayNumber(day)),n?.fix&&h.trouble?el('span',{class:'wg-fix',role:'img','aria-label':`${n.fix} to fix`,'data-tip':`${n.fix} to fix`},wbIcon('triangle-alert',12),String(n.fix)):null,
          n?.need&&h.count?el('span',{class:'wk-cov'},`${n.have}/${n.need}`):null,n?.waiting);
        head.classList.toggle('wg-narrow',narrow);head.append(top,...(bar?[bar]:[]));if(!narrow)look.day!(head,day);},
      chip:(chip,s,timed)=>{const at=b.dims.clock(s);
        // Overtime and team lead take the room of the duty's picture, so they cover neither its code nor its time; both of them may take a second line.
        const marks=chip.querySelectorAll(':scope>:is(.wk-tag.lead,.wk-tag.ot)');chip.classList.toggle('wg-two',marks.length>1);
        if(!marks.length)chip.prepend(wbIcon(b.dims.icon('type',String(s.assignment_type_id))||hourIcon(Number(at.slice(0,2))),12));
        if(!timed&&b.view.rowHead.time){chip.append(el('span',{class:'wg-at'},at.replace(':00','')));chip.classList.toggle('wg-long',!at.endsWith(':00'));}
        chip.append(...marks);},
      people:b.dims.comparePeople,
    }:undefined,
    list:b?.view.layout==='list'?(columns,sessions)=>listLook(b,columns,sessions):undefined,
    under:host=>b?.view.bench.on==='off'?null:peopleBench(host),
    patchUnder:(root,host,people)=>b?.view.bench.on==='off'?null:patchPeopleBench(root,host,people),fill:choosePlace,
  };
  return look;};
/** An export's pages order, sort and tint as the view they are drawn from, which may not be the open tab's. `data`: a
 *  table of data, one row for each session and no headings between them. */
export const dressPaper=(board:Board,data=false)=>{weekView.look=gridLook(board);if(data)weekView.look.list=(columns,sessions)=>{const l=listLook(board,columns,sessions);return {...l,arrange:{...l.arrange,state:{...l.arrange.state,group:'',then:''}}};};};
/** Before each draw of the Schedule: the look its grids are drawn in, for the open view when there is one. */
export function dressSchedule(panel:HTMLElement,board:Board|null=null):Promise<void>{
  weekView.look=gridLook(board);panel.classList.add('wb-schedule');
  const v=board?.view;if(v)benchView(v.bench,v.layers,height=>page?.quietly(x=>{x.bench.height=height;}));
  panel.classList.toggle('wg-roomy',v?.size.density==='roomy');panel.classList.toggle('wg-plain-days',v?.shadeWeekends===false);
  for(const k of ['place','time'] as const)panel.classList.toggle('wg-no-'+k,v?.rowHead[k]===false);
  for(const k of ['count','trouble'] as const)panel.classList.toggle('wg-no-'+k,v?.head[k]===false);
  if(v?.size.text)panel.style.setProperty('--wg-text',v.size.text+'px');else panel.style.removeProperty('--wg-text');
  return scheduleStyles();
}
/** A grid only this look can draw: names in rows or columns the Week grid does not have, or a dimension today's page has
 *  not. Today's grids keep the rest, with everything they can do. */
export function isMatrix(v:ScheduleView):boolean{
  if(v.layout!=='grid')return false;
  const extra=(k:string)=>['part','status','date','team','duty'].includes(k),plain=v.rows==='duty'&&(v.columns==='day'||v.columns==='date');
  if(plain&&v.cells==='names')return ['part','status','team','rank','programme','tag','person'].some(k=>k===v.group||k===v.then);
  return v.cells==='names'||extra(v.rows)&&v.rows!=='duty'||extra(v.columns)||extra(v.group)||extra(v.then)||v.rows==='duty'&&v.cells==='codes';
}
/** The groups the view draws closed: by its rule, and those opened or closed by hand, the ones inside a group included. */
export const shutGroups=(b:Board,sessions:readonly Row[])=>{if(b.view.group==='none')return [];const groups=b.dims.groups(sessions);
  return [...groups.filter(g=>!b.dims.isOpen(g)).map(g=>g.name),...b.view.flipped.filter(n=>groups.some(g=>n.startsWith(g.name+INSIDE)))];};
/** The Schedule letter of the layout today's page says is open already, when the open view only looks like it there (a
 *  Board, or a grid of other rows): the tab with that layout. */
export function showLayout(key:string):boolean{
  const to=({week:'grid',day:'hours',month:'month'} as Record<string,ScheduleView['layout']>)[key],store=page?.store;if(!to||!store)return false;
  const is=(v:ScheduleView)=>v.layout===to&&!isMatrix(v);if(is(store.view))return false;
  const tab=store.find(is);if(tab)store.open(tab);
  else store.change(v=>{setLayout(v,to);if(isMatrix(v))Object.assign(v,{rows:'duty',columns:'day',cells:'names',group:'service',then:'none'});});
  return true;}
/** What the List's columns are in the view: the value each groups by, and what it sorts by. */
const LIST_DIM:Record<string,WbDim>={when:'date',duty:'type',place:'location',service:'service',status:'status'};
const LIST_SORT:Record<string,SortField>={when:'time',duty:'type',place:'location',service:'service',people:'people',status:'trouble',filled:'filled',hours:'hours',code:'code'};
const listColumn=(from:Record<string,string>,value:string)=>Object.keys(from).find(k=>from[k]===value);
/** The List as the view groups, sorts and folds it; what is changed in its headings goes back to the view. */
function listLook(b:Board,columns:Column<Row>[],sessions:Row[]):{columns:Column<Row>[];arrange:{state:Arrangement;changed:(now:Arrangement)=>void}}{
  const {view,dims}=b,levels=[view.group,view.then].filter((d):d is WbDim=>d!=='none'),key=(d:WbDim)=>listColumn(LIST_DIM,d)||d,
    names=new Map<string,string>(),shut:string[]=[],groups=levels.length?dims.groups(sessions):[];
  for(const g of groups){names.set(g.key,g.name);if(!dims.isOpen(g))shut.push(g.key);
    if(levels[1])for(const s of dims.groups(g.sessions,levels[1])){const id=g.key+INSIDE+s.key,name=g.name+INSIDE+s.name;names.set(id,name);if(collapsed.has(name))shut.push(id);}}
  const grouping=(d:WbDim)=>({group:(s:Row)=>dims.sessionKeys(d,s).filter(k=>d!==view.group||!view.hiddenGroups.includes(k)).map(k=>({key:k,label:dims.name(d,k)})),
    ordered:(d===view.group?groups:dims.groups(sessions,d)).map(g=>g.key)});
  const hidden=(k:string,label:string):Column<Row>=>({key:k,label,hidden:true,cell:()=>''}),own=columns.map(c=>({...c,...(c.key==='status'?{sort:(s:Row)=>-dims.trouble(s)}:{})}));
  own.push({...hidden('code','Short code'),sort:s=>String(s.type_snapshot?.definition?.code||'')});
  for(const d of levels){const c=own.find(c=>c.key===key(d));if(c)Object.assign(c,grouping(d));else own.push({...hidden(d,d),...grouping(d)});}
  const sort=view.sort.flatMap(s=>{const k=listColumn(LIST_SORT,s.key);return k?[[k,s.dir] as [string,'asc'|'desc']]:[];});
  const state:Arrangement={group:levels[0]?key(levels[0]):'',then:levels[1]?key(levels[1]):'',sort:sort.length?sort:[['when','asc']],collapsed:weekView.forPrint?[]:shut};
  let was=state;const same=(x:unknown,y:unknown)=>JSON.stringify(x)===JSON.stringify(y);
  return {columns:own,arrange:{state,changed:now=>{
    const before=was;was={...now,collapsed:[...now.collapsed]};const p=page;if(weekView.forPrint||!p)return;
    for(const id of new Set([...before.collapsed,...now.collapsed])){const name=names.get(id);if(name&&before.collapsed.includes(id)!==now.collapsed.includes(id)){if(now.collapsed.includes(id))collapsed.add(name);else collapsed.delete(name);}}
    p.note();
    const grouped=before.group!==now.group||before.then!==now.then,sorted=!same(before.sort,now.sort);if(!grouped&&!sorted)return;
    const dim=(k:string)=>k?LIST_DIM[k]||k:'none';
    if(!p.store.change(v=>{if(grouped){setAxis(v,'group',dim(now.group));setAxis(v,'then',dim(now.then));}
      if(sorted)v.sort=now.sort.map(([k,dir])=>({key:LIST_SORT[k],dir}));}))p.redraw();}}};
}
/** The page's sessions as the view keeps them: its quick filters, and no group it hides. */
export function keptSessions<T>(b:Board,list:T[]):T[]{
  const v=b.view,by=v.group,quick={...v,filter:null};
  return (list as Row[]).filter(s=>(!quick.status.length||(v.statusMatch==='all'?v.status.every(k=>b.dims.keepsStatus(s,k)):v.status.some(k=>b.dims.keepsStatus(s,k))))
    &&(by==='none'||!v.hiddenGroups.length||b.dims.sessionKeys(by,s).some(k=>!v.hiddenGroups.includes(k)))) as T[];
}
/** Where rows are people: the duties its quick filters for a person (Overtime, Team lead) do not hold of. Any of several filters, one
 *  of them about the session itself, keeps the session with everybody on it. */
function lacksSign(v:ScheduleView):((s:Row,p:Row)=>boolean)|null{
  const signs=v.status.map(k=>STATUS_OF_PERSON[k]),asked=signs.filter(k=>!!k),all=v.statusMatch==='all';
  return v.rows!=='person'||!['people','grid'].includes(v.layout)||!asked.length||!all&&asked.length<signs.length?null:(_,p)=>!(all?asked.every(k=>p[k!]):asked.some(k=>p[k!]));
}
/** Whom the view hides on a session it keeps: whoever is only in groups it hides, where each group has its own people (People,
 *  Grid), and whoever lacks what it asks of a person (lacksSign). The other
 *  layouts name everybody on a session. */
export function hidesPeople({view:v,dims}:Board):((s:Row,p:Row)=>boolean)|null{
  const grouped=v.group!=='none'&&v.hiddenGroups.length>0&&wbDim(v.group).person&&['people','grid'].includes(v.layout);
  const lacks=lacksSign(v);
  return !grouped&&!lacks?null:(s,p)=>{
    if(lacks?.(s,p))return true;
    if(!grouped)return false;const own=dims.keys(v.group as WbDim,s,p);return own.length>0&&own.every(k=>v.hiddenGroups.includes(k));};
}
/** The one quick filter no sheet names (it says that somebody on it is on leave), and the groups named by their kind alone. */
const UNSAID='away',PRIVATE:readonly string[]=['tag','team','person','status'];
/** What `keptSessions` leaves out, as an export names it. `said`: the quick filters the page's own filter names. A hidden
 *  rank counts with nobody on duty in it too: its people are missing all the same. */
export function keptNames(b:Board,list:readonly unknown[],said:readonly string[]):FilterName[]{
  const v=b.view,by=v.group,keys=v.status.filter(k=>!said.includes(k)),quick=keys.map(k=>STATUS_FILTERS.find(x=>x.key===k)!.name).join(v.statusMatch==='all'?' and ':' or '),out:FilterName[]=[];
  if(quick)out.push(keys.includes(UNSAID)?{text:'by status',full:'by status'}:{text:quick,full:`Quick filter: ${quick}`});
  if(by==='none'||!v.hiddenGroups.length)return out;
  const dim=wbDim(by),there=dim.person?null:new Set((list as Row[]).flatMap(s=>b.dims.sessionKeys(by,s))),hidden=v.hiddenGroups.filter(k=>!there||there.has(k)),text=`${plural(hidden.length,'group')} hidden`;
  if(hidden.length)out.push({text,full:PRIVATE.includes(by)?`${dim.label}: ${text}`:`${dim.label}: without ${hidden.map(k=>b.dims.name(by,k)).join(', ')}`});
  return out;
}
/** The row above the view, in place of today's toolbar: tabs, the period, the tools; and what is hidden, in words. */
export function scheduleBar(p:PageView,host:SettingsHost,nav:HTMLElement):{bar:HTMLElement;strip:HTMLElement;panel:HTMLElement}{
  return {bar:el('div',{class:'planner-toolbar wb-bar',role:'group','aria-label':'Schedule'},viewTabs(p.store,{planner:host.planner}),nav,viewTools(p.store,host)),
    strip:filteredStrip(p.store,host),panel:settingsPanel(p.store,host)};
}
