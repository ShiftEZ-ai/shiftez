/** The new Schedule beside today's: the page (app.ts schedulePage) keeps its loading, checks, permissions and commands;
 *  this gives it the tabs and settings of its views and the look its grids are drawn in. Loaded only while
 *  `workbenchOn('schedule')`, so today's page stays as fast as it is. */
import {el} from './dom.js';
import {onSessionReset} from './api.js';
import {weekView,type GridLook} from './planner_week.js';
import {benchView,choosePlace,peopleBench} from './wb_bench.js';
import {HEAD_ICON,hourIcon,iconTile,summaryNodes} from './wb_grid.js';
import {PageView,type PageState} from './wb_page.js';
import {filteredStrip,viewTabs,viewTools} from './wb_tabs.js';
import {settingsPanel,type SettingsHost} from './wb_settings.js';
import {scheduleStore} from './wb_store.js';
import {wbIcon} from './wb_icons.js';
import {loadStyle} from './wb_switch.js';
import type {Dims} from './wb_dims.js';
import type {ScheduleView,WbDim} from './wb_view.js';
import type {Row} from './types.js';

/** What the grid is drawn from beside today's options: the open view, and how it names and colours things. */
type Board={view:ScheduleView;dims:Dims;/** How many people are away on each day shown; null when the viewer may not read leave. */away?:()=>Promise<Map<string,number>>|null};
let page:PageView|null=null;
onSessionReset(()=>{page=null;});
export const openPage=()=>page;
/** The open view, read once a visit: the address (`asked`) names it, or what was left open, or a default. */
export async function openSchedule(o:{planner:boolean;asked:string;state:PageState;redraw:()=>void;/** What the address shows beside the view. */address:()=>void}):Promise<PageView>{
  if(page){if(o.asked&&o.asked!==page.store.meta.id)page.store.open(o.asked);page.settle();return page;}
  const store=scheduleStore({planner:o.planner,asked:o.asked}),mine=page=new PageView(store,o.state,o.redraw);
  await store.ready;
  // A default opens as it was saved; without one, a link's own period and layout are shown.
  mine.settle(true,o.asked||store.isDefault('personal')||store.isDefault('department')?undefined:o.address);
  return mine;
}

/** A day with far fewer sessions than the busiest is half as wide, so the busy days have room for names. */
const QUIET_DAY=.25;
const gridLook=(b:Board|null):GridLook=>{
  let away:Promise<Map<string,number>>|null|undefined;
  const session=(by:string)=>by!=='none'&&by!=='person'&&by!=='rank'&&by!=='programme'&&by!=='tag';
  return {
    heading:(toggle,by,open,all)=>{
      const key=b&&session(by)&&all.length?b.dims.keys(by as WbDim,all[0])[0]:'';
      toggle.prepend(wbIcon(open?'chevron-down':'chevron-right',14),iconTile(key&&b!.dims.icon(by as WbDim,key)||HEAD_ICON[by],key?b!.view.palette[by as WbDim]?.[key]?.hue:undefined));},
    row:(head,hour,s)=>{if(b&&!b.view.rowHead.icon)return;head.prepend(iconTile(b?.dims.icon('type',String(s.assignment_type_id))||hourIcon(hour)));},
    summary:cell=>b?.view.closed==='off'&&cell.shut?[]:b?.view.closed==='counts'?summaryNodes({...cell,shut:false}):summaryNodes(cell,b?.view.closed==='marks'),
    folded:()=>page?.keep(),
    columns:(grid,heads,n)=>{const most=Math.max(...n);if(n.length<2||n.length>7||b?.view.size.column||!n.some(x=>x<most*QUIET_DAY))return;
      heads.forEach((h,i)=>h.classList.toggle('wg-slim',n[i]<most*QUIET_DAY));
      grid.style.setProperty('--wg-days',n.map(x=>x<most*QUIET_DAY?'minmax(96px,.5fr)':'minmax(var(--wk-col),1fr)').join(' '));},
    day:(head,day)=>{
      const top=head.querySelector<HTMLElement>('.wk-day-top');if(!top)return;
      if(b?.view.head.wish===false)top.querySelector('.wk-wish')?.remove();
      if(!b||!b.view.head.away||!b.view.layers.leave)return;
      if(away===undefined)away=b.away?.()??null;
      // Read beside the page: a failed read is said once, by the people panel's own leave.
      void away?.then(n=>{const count=n.get(day);if(count)top.append(el('span',{class:'wg-away',role:'img','aria-label':`${count} away`,'data-tip':`${count} away`},wbIcon('palmtree',12),String(count)));},()=>{});},
    tint:b?(s,p)=>b.dims.tint(s,p):undefined,
    under:host=>b?.view.bench.on==='off'?null:peopleBench(host),fill:choosePlace,
  };};
/** Before each draw of the Schedule: the look its grids are drawn in, for the open view when there is one. */
export function dressSchedule(panel:HTMLElement,board:Board|null=null):Promise<void>{
  weekView.look=gridLook(board);panel.classList.add('wb-schedule');
  const v=board?.view;if(v)benchView(v.bench,height=>page?.quietly(x=>{x.bench.height=height;}));
  panel.classList.toggle('wg-roomy',v?.size.density==='roomy');panel.classList.toggle('wg-plain-days',v?.shadeWeekends===false);
  for(const k of ['place','time'] as const)panel.classList.toggle('wg-no-'+k,v?.rowHead[k]===false);
  for(const k of ['count','trouble'] as const)panel.classList.toggle('wg-no-'+k,v?.head[k]===false);
  if(v?.size.text)panel.style.setProperty('--wg-text',v.size.text+'px');else panel.style.removeProperty('--wg-text');
  return Promise.all([loadStyle('workbench.css'),loadStyle('wb_schedule.css')]).then(()=>{});
}
/** The groups the view draws closed: by its rule, and those opened or closed by hand. */
export const shutGroups=(b:Board,sessions:readonly Row[])=>b.view.group==='none'?[]:b.dims.groups(sessions).filter(g=>!b.dims.isOpen(g)).map(g=>g.name);
/** The page's sessions as the view keeps them: its quick filters, and no group it hides. */
export function keptSessions<T>(b:Board,list:T[]):T[]{
  const v=b.view,by=v.group,quick={...v,filter:null};
  return (list as Row[]).filter(s=>(!quick.status.length||(v.statusMatch==='all'?v.status.every(k=>b.dims.isStatus(s,k)):v.status.some(k=>b.dims.isStatus(s,k))))
    &&(by==='none'||!v.hiddenGroups.length||b.dims.sessionKeys(by,s).some(k=>!v.hiddenGroups.includes(k)))) as T[];
}
/** The row above the view, in place of today's toolbar: tabs, the period, the tools; and what is hidden, in words. */
export function scheduleBar(p:PageView,host:SettingsHost,nav:HTMLElement):{bar:HTMLElement;strip:HTMLElement;panel:HTMLElement}{
  return {bar:el('div',{class:'planner-toolbar wb-bar'},viewTabs(p.store,{planner:host.planner}),nav,viewTools(p.store,host)),
    strip:filteredStrip(p.store,host),panel:settingsPanel(p.store,host)};
}
