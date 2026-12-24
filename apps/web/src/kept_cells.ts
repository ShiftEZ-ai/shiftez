import {PLANNER_BOX_CHANGE} from './dom.js';
import type {Issue} from './issue_marker.js';
import type {Row} from './types.js';

/** The Week and Month grid keeps the cells a redraw would draw again exactly as they are (#4496): a save changes one of a
 *  thousand cells, and building the others again took most of the redraw. A cell is kept only when everything it was
 *  drawn from is equal (CellInputs, and the facts of planner_week.ts CELL_FACTS, where a new one is entered); else it is
 *  drawn. Its nodes move to the new grid in the moment that grid enters the page, so a redraw that is given up leaves the
 *  grid on screen whole. */

/** What the controls inside a cell do and say, by id, answered by the newest draw. */
export interface CellActs {
  session(id:string|undefined):Row|undefined;
  refresh():unknown;
  person(shift:string,assignment:string):void;
  details(shift:string):void;
  /** Opens what repairs a session: its cause in the Fix list for a `must` fix, else its panel (`kind`). */
  fix(shift:string,kind:'fill'|'session',must:boolean):void;
  personIssues(shift:string,assignment:string,boxed:boolean):readonly Issue[];
  sessionIssues(shift:string,atGap:boolean,split:boolean):readonly Issue[];
}
/** The one thing a cell's controls hold on to: a kept cell's link is pointed at the newest draw. The controls are made
 *  here, outside the grid's own function, so that no kept cell keeps the whole grid it was first drawn in alive. */
export type CellLink={acts:CellActs};
export const personMarks=(link:CellLink,shift:string,assignment:string,boxed:boolean)=>({
  act:()=>link.acts.person(shift,assignment),now:()=>link.acts.personIssues(shift,assignment,boxed)});
export const teamMarks=(link:CellLink,shift:string)=>({more:()=>link.acts.details(shift),act:()=>link.acts.fix(shift,'session',false)});
export const openPlaceMarks=(link:CellLink,shift:string,split:boolean,must:boolean)=>({
  act:()=>link.acts.fix(shift,'fill',must),now:()=>link.acts.sessionIssues(shift,true,split)});
export const sessionMarks=(link:CellLink,shift:string,split:boolean,must:boolean)=>({
  act:()=>link.acts.fix(shift,'session',must),now:()=>link.acts.sessionIssues(shift,false,split)});
export const clashActs=(link:CellLink,shift:string)=>({after:()=>link.acts.refresh(),now:()=>link.acts.session(shift)});

/** A node drawn as an entry of the view's key (dom.ts legend `mark`): the node, then the entry. */
export type CellMark=[node:Element,key:string,swatch:string|HTMLElement,text:string,order?:number];
/** Where marks stand among all marks of a draw: the view's key lists its entries in the order they were drawn. `loose`:
 *  their swatches are a cell's own copies, not to be put in a key. */
export type MarkSlot={marks:readonly CellMark[];loose:boolean};
/** Everything a cell is drawn from that can differ between two draws of the same view. */
export type CellInputs=readonly unknown[];
type KeptCell={cell:HTMLElement;kids:readonly Node[];marks:readonly CellMark[];inputs:CellInputs;link:CellLink;again:()=>boolean};

const texts=new WeakMap<object,string>();
const textOf=(v:unknown):string=>{
  if(!v||typeof v!=='object')return JSON.stringify(v)??'';
  let t=texts.get(v);if(t===undefined)texts.set(v,t=JSON.stringify(v));return t;};
/** The same rows (an edit keeps the rows it does not touch), or rows that say the same (the rota read again). */
export const sameInputs=(a:unknown,b:unknown):boolean=>a===b||(Array.isArray(a)&&Array.isArray(b)
  ?a.length===b.length&&a.every((x,i)=>sameInputs(x,b[i])):textOf(a)===textOf(b));

/** The grid on screen, and what its cells were drawn from. */
let shown:{grid:HTMLElement;view:CellInputs;cells:Map<string,KeptCell>}|null=null;
/** An edit's answer is in, and its redraw is still to come: draws the cells on screen that show these sessions from the
 *  rota as held now. False when that cannot be all there is to show (no such cell, or a session now belongs elsewhere):
 *  only the redraw is right then. */
export function drawSessionsNow(ids:readonly string[]):boolean{
  if(!shown?.grid.isConnected||shown.grid.hasAttribute('aria-busy')||!ids.length)return false;
  const left=new Set(ids),cells=[...shown.cells.values()].filter(k=>(k.cell.dataset.session||'').split(' ').some(id=>ids.includes(id)&&(left.delete(id),true)));
  ahead=!left.size&&cells.every(k=>k.again());return ahead;
}
let ahead=false;
/** Resolves once the browser has shown what drawSessionsNow drew (at once when it drew nothing): the redraw of the whole
 *  page can then follow without holding up the closed editor and the saved change. A hidden page paints no frames. */
export function shownFirst():Promise<void>{
  if(!ahead)return Promise.resolve();ahead=false;
  return new Promise(done=>{const late=setTimeout(done,document.hidden?0:1000);requestAnimationFrame(()=>setTimeout(()=>{clearTimeout(late);done();},0));});}
/** What a passing highlight leaves on a name: a grid drawn anew is plain. */
const PASSING=['issue-spot','asl-changed','drop-target','dragging'];

export interface CellKeeper {
  /** Fills `cell`: with the nodes of the cell on screen drawn from equal `inputs`, else by `build`. `turn` brings what
   *  `inputs` leave out up to date in a kept cell; false: it could not, so the cell is drawn. `again`: drawSessionsNow. */
  fill(id:string,cell:HTMLElement,inputs:CellInputs,build:()=>void,again:()=>boolean,turn?:()=>boolean):void;
}
/** `view`: what every cell depends on. `record` runs a build and returns the marks it drew; `slot` is the place of a kept
 *  cell's marks in the draw; `shown`: the grid is in the page, `moved` when kept cells came in with it. `keep` false draws everything (paper, a published grid). */
export function cellKeeper(grid:HTMLElement,o:{keep:boolean;view:CellInputs;link:CellLink;record:(build:()=>void)=>CellMark[];
  slot:()=>MarkSlot;shown:(moved:boolean)=>void}):CellKeeper{
  const cells=new Map<string,KeptCell>(),claimed=new Set<KeptCell>();
  let from=o.keep&&shown&&sameInputs(shown.view,o.view)?shown.cells:null;
  // A copy for each entry: the drawn swatch sits in its key, and would hold on to the whole page around it.
  const swatches=new Map<string,HTMLElement>();
  const loose=(key:string,swatch:HTMLElement)=>{let c=swatches.get(key);if(!c)swatches.set(key,c=swatch.cloneNode(true) as HTMLElement);return c;};
  let owed:{id:string;cell:HTMLElement;inputs:CellInputs;build:()=>void;again:()=>boolean;turn?:()=>boolean;kept:KeptCell;slot:MarkSlot}[]=[];
  const draw=(id:string,cell:HTMLElement,inputs:CellInputs,build:()=>void,again:()=>boolean)=>{
    if(!o.keep){build();return;}
    const marks=o.record(build).map(([node,key,swatch,...words]):CellMark=>[node,key,typeof swatch==='string'?swatch:loose(key,swatch),...words]);
    cells.set(id,{cell,kids:[...cell.childNodes],marks,inputs,link:o.link,again});};
  // Still the nodes that were drawn: not shown in full since (a "+N"), nor changed by a live auto-schedule run.
  const whole=(k:KeptCell)=>k.cell.childNodes.length===k.kids.length&&k.kids.every(n=>n.parentNode===k.cell)
    &&!k.cell.closest('.wk-grid')?.hasAttribute('aria-busy');
  const enterPage=()=>{
    const list=owed;owed=[];
    // The grid before this one goes: its cells that were not kept would hold on to it, and it to the one before.
    from=null;claimed.clear();
    for(const {id,cell,inputs,build,again,turn,kept,slot} of list){
      const anew=()=>{cell.replaceChildren();draw(id,cell,inputs,build,again);slot.marks=cells.get(id)!.marks;slot.loose=true;};
      if(!whole(kept)){anew();continue;}
      cell.append(...kept.kids);
      if(turn&&!turn()){anew();continue;}
      Object.assign(kept,{cell,inputs,again,kids:[...cell.childNodes]});kept.link.acts=o.link.acts;cells.set(id,kept);
      for(const [node] of kept.marks)node.removeAttribute('data-lg');
      slot.marks=kept.marks;slot.loose=true;
    }
    shown={grid,view:o.view,cells};
    if(!list.length){o.shown(false);return;}
    for(const n of grid.querySelectorAll(PASSING.map(c=>'.'+c).join()))n.classList.remove(...PASSING);
    o.shown(true);};
  // The grid is a custom element: it says so at once, inside the call that puts it in the page or takes it out.
  if(o.keep)grid.addEventListener(PLANNER_BOX_CHANGE,()=>{
    if(!grid.isConnected){if(shown?.grid===grid)shown=null;}else if(shown?.grid!==grid)enterPage();});
  return {fill(id,cell,inputs,build,again,turn){
    const kept=from?.get(id);
    // Two rows can bear one name: the first takes the kept cell, the other is drawn.
    if(!kept||claimed.has(kept)||!sameInputs(kept.inputs,inputs)){draw(id,cell,inputs,build,again);return;}
    claimed.add(kept);owed.push({id,cell,inputs,build,again,turn,kept,slot:o.slot()});}};
}
