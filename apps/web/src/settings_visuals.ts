/** Small pictures for the settings pages: what a group of settings adds up to, drawn instead of written. Each keeps its
 *  meaning in words for a screen reader (`say`), and is repainted while its settings change. */
import {duration,el,icon,plural,type IconName} from './dom.js';

/** The parts of a whole on one bar, always in the same order and colour, with a gap between them. */
export interface Share{key:string;label:string;pct:number}
export const SHARE_TONES=['sky','amber','violet','coral','indigo'] as const;
export function shareBar(cls=''){
  const node=el('span',{class:`share-bar ${cls}`.trim(),'aria-hidden':'true'});
  return {node,paint:(parts:readonly Share[])=>node.replaceChildren(...parts.flatMap((p,i)=>{if(p.pct<=0)return [];
    const seg=el('i',{class:`duty-${SHARE_TONES[i%SHARE_TONES.length]}`,'data-tip':`${p.label} ${p.pct}%`});seg.style.setProperty('--share',String(p.pct));return [seg];}))};
}

/** Steps in order, each with who or what does it: how a swap reaches the rota. */
export interface Step{icon:IconName;what:string;who:string;/** Nobody has to act. */auto?:boolean}
export function flow(name:string){
  const node=el('ol',{class:'set-flow','aria-label':name});
  return {node,paint:(steps:readonly Step[])=>node.replaceChildren(...steps.map(s=>el('li',s.auto?{class:'auto'}:{},el('span',{class:'set-flow-mark','aria-hidden':'true'},icon(s.icon)),
    el('span',{class:'set-flow-text'},el('b',{},s.what),el('small',{},s.who)))))};
}

/** Moments on a line, evenly spaced and labelled: the order is drawn, the distance is written. */
export interface Moment{when:string;what:string;end?:boolean;repeat?:boolean}
export function timeline(name:string){
  const node=el('ol',{class:'set-timeline','aria-label':name});
  return {node,paint:(moments:readonly Moment[])=>node.replaceChildren(...moments.map(m=>el('li',{class:[m.end?'end':'',m.repeat?'repeat':''].filter(Boolean).join(' ')},el('b',{},m.when),el('small',{},m.what))))};
}

/** How long a run may take, to scale: its search time, what Add time can still add, and what ends it sooner. */
export interface RunTime{search:number;max:number;stall:number;fairness:number;gap:number|'';score:number|''}
export function runTimeline(say:HTMLElement){
  const used=el('i',{class:'used'}),track=el('span',{class:'run-time-track','aria-hidden':'true'},used),search=el('b',{}),most=el('span',{}),sooner=el('ul',{class:'run-time-sooner','aria-hidden':'true'});
  const node=el('div',{class:'run-time'},say,track,el('div',{class:'run-time-ends','aria-hidden':'true'},search,most),sooner);
  const chip=(glyph:IconName,text:string)=>el('li',{},icon(glyph),text);
  return {node,paint:(t:RunTime)=>{
    const ok=![t.search,t.max,t.stall,t.fairness].some(Number.isNaN);node.classList.toggle('unknown',!ok);if(!ok)return;
    track.style.setProperty('--used',`${Math.max(2,Math.min(100,t.search/Math.max(t.max,t.search)*100))}%`);
    search.textContent=duration(t.search*60);most.textContent=`${duration(t.max*60)} with Add time`;
    const chips:(HTMLElement|null)[]=[t.stall?chip('clock',`${duration(t.stall)} with no gain`):null,t.stall&&t.fairness>t.stall?chip('clock',`${duration(t.fairness)} while fairness improves`):null,
      t.gap===''?null:chip('check',`within ${t.gap}% of the best`),t.score===''?null:chip('check',`score ${t.score}`)];sooner.replaceChildren(...chips.flatMap(c=>c?[c]:[]));
    sooner.classList.toggle('none',!sooner.children.length);}};
}
/** "24 h", "2 days": hours before a duty, as short as a mark on a line allows. */
export const hoursShort=(h:number)=>h>=48&&h%24===0?plural(h/24,'day'):`${h} h`;

/** A day drawn to scale from midnight to midnight, each named part in its colour; the last runs on past midnight. */
export function dayBar(){
  const track=el('span',{class:'day-strip-track'}),node=el('div',{class:'day-strip','aria-hidden':'true'},track,el('span',{class:'day-strip-hours'},...['00','06','12','18','24'].map(h=>el('i',{},h))));
  const at=(t:string)=>Number(t.slice(0,2))*60+Number(t.slice(3));
  return {node,paint:(parts:readonly {start:string;code:string;colour:string}[])=>{
    const order=parts.filter(p=>/^\d\d:\d\d$/.test(p.start)).sort((a,b)=>a.start.localeCompare(b.start));if(!order.length){track.replaceChildren();return;}
    const cuts=[...(at(order[0].start)?[{from:0,part:order[order.length-1]}]:[]),...order.map(part=>({from:at(part.start),part}))];
    track.replaceChildren(...cuts.map(({from,part},i)=>{const long=(cuts[i+1]?.from??1440)-from,seg=el('i',{class:`duty-${part.colour}`},long>=60?part.code:'');seg.style.setProperty('--share',String(long));return seg;}));}};
}
