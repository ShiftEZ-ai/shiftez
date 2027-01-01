/** The new Schedule's grid: today's Week grid (planner_week.ts) with quieter headings. The grid stays the one that draws,
 *  checks and edits; this only dresses what it drew, so nothing it can do is lost. */
import {el,overflowMore} from './dom.js';
import {wbIcon,type WbIcon} from './wb_icons.js';
import type {Band,HeadBy,SummaryCell} from './planner_week.js';
import type {Row} from './types.js';

export const HEAD_ICON:Record<HeadBy,WbIcon>={service:'stethoscope',type:'clipboard-list',location:'map-pin',time:'clock',person:'user',rank:'award',programme:'graduation-cap',tag:'tag',none:'calendar-days'};
/** The icon of a part of the day, by the hour a duty starts. */
export const hourIcon=(hour:number):WbIcon=>hour<5||hour>=21?'moon':hour<11?'sunrise':hour<16?'sun':'sunset';
/** A small tinted tile: an icon that stands beside a name, never alone. */
export const iconTile=(name:WbIcon,hue='')=>el('span',{class:'wg-tile'+(hue?' duty-'+hue:''),'aria-hidden':'true'},wbIcon(name,14));

/** Leave and rotations are one kind of band over their days, as the exported page has them (schedule_page.ts): the icon and the name stay in
 *  sight. Every day says it in words of its own, so the band is drawn only. */
export function band(b:Band):HTMLElement{const n=el('span',{class:`wg-band ${b.kind}${b.hue?' duty-'+b.hue:''}`,'aria-hidden':'true'},wbIcon(b.kind==='rot'?'repeat':'palmtree',12),el('span',{},b.words));
  n.style.setProperty('--run',String(b.days));return n;}

/** Sessions with a problem a closed group's day names before "+N". */
const NAMED=2;
/** A group's day: a quiet number ("3/4 short", "5/4 over"; one that is just filled needs no word), or, while the group is closed, its sessions with a problem by name; each one opens.
 *  `marks`: by icon alone, for a narrow day. */
export function summaryNodes(o:SummaryCell,marks=false):HTMLElement[]{
  const bad=o.shut?o.sessions.filter(o.trouble):[];
  if(!bad.length)return [el('span',{class:'wg-sum'+(o.state==='ok'&&o.waiting?'':' '+o.state),'data-tip':o.note,'aria-label':`${o.have} of ${o.need}, ${o.note}`,role:'img'},`${o.have}/${o.need}${o.state==='ok'?'':' '+o.state}`),...(o.waiting?[o.waiting]:[])];
  const pill=(s:Row)=>{const name=String(s.type_snapshot?.name||''),b=el('button',{type:'button',class:'wg-bad','data-shift':s.id,'aria-label':`${name}, ${o.words(s)}: to fix. Open the session`,'data-tip':`${name} · ${o.words(s)}`},
      wbIcon(hourIcon(o.hour(s)),12),marks?null:el('span',{class:'truncate'},name));
    b.addEventListener('click',()=>o.open(s));return b;};
  const named=marks?NAMED*2:NAMED,rest=bad.length-named;
  return [...bad.slice(0,named).map(pill),...(rest>0?[overflowMore(rest,['session to fix','sessions to fix'],{all:bad.length,cls:'wg-bad-more',list:()=>bad.map(pill)})]:[]),...(o.waiting?[o.waiting]:[])];
}
