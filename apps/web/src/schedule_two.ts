/** Two drafts on the Schedule page: both drawn as the open view draws one (the week's cards, or the new layouts), with
 *  what differs marked. The page passes what it holds; comparing, words and marks live in schedule_compare.ts. */
import {el,keepFocus,legend} from './dom.js';
import {weekGrid,type WeekHooks} from './planner_week.js';
import {compareLayout,THEIRS,type CompareMode,type CompareSide} from './schedule_compare.js';
import {draftPairing} from './schedule_facts.js';
import {drawLayout,type LayoutsInput} from './schedule_layouts.js';
import {draftMark} from './schedule_people.js';
import type {DraftMarks} from './schedule_layout.js';
import type {Dims} from './wb_dims.js';
import type {Row,WorkspaceData} from './types.js';

/** What the reader chose for the comparison: kept by the page while it is open. */
export interface TwoState{mode:CompareMode}
export interface TwoInput extends Omit<LayoutsInput,'data'|'sessions'|'dims'|'legend'|'marks'|'open'>{
  mine:CompareSide&{shown:readonly Row[]};other:CompareSide&{shown:readonly Row[]};state:TwoState;period:Parameters<typeof weekGrid>[3];/** "this week". */said:string;
  dimsOf:(data:WorkspaceData)=>Dims;/** Opens a session of either draft to read; the page knows whose it is. */session:(s:Row,data:WorkspaceData)=>void;person:(id:string)=>void;
  close:()=>void;openOther?:()=>void;merge?:()=>void}

/** The week's cards for one draft, to read: its people pressable, nothing to change here. */
function weekOf(host:HTMLElement,i:TwoInput,data:WorkspaceData,sessions:Row[],marks:DraftMarks,key:LayoutsInput['legend'],read:(s:Row)=>void){
  const hooks:WeekHooks={name:i.name,code:i.name,details:read,open:read,view:read,dnd:n=>n,proposal:null,editable:false,fresh:true,selected:new Set(),onSelect:()=>{},refresh:async()=>{}};
  const root=weekGrid(i.ctx,data,sessions,i.period,()=>{},hooks);
  root.querySelector('.wk-nav')?.remove();
  for(const n of root.querySelectorAll<HTMLElement>('.pchip[data-shift][data-person]')){
    const m=marks.by.get(n.dataset.shift!),id=n.dataset.person!;if(!m)continue;draftMark(key,marks,m,id,n);
    const words=m.joined?.has(id)?marks.there:m.people.has(id)?marks.here:'';if(words)n.setAttribute('aria-label',`${n.getAttribute('aria-label')||''}, ${words.toLowerCase()}`);}
  host.append(root);
}
export function drawTwo(host:HTMLElement,i:TwoInput):void{
  renderTwo(host,i,i.view,draftPairing());
}
function renderTwo(host:HTMLElement,i:TwoInput,view:TwoInput['view'],pair:ReturnType<typeof draftPairing>){
  const again=(next=view)=>renderTwo(host,i,next,pair),key=legend('Key'),box=el('div',{});
  const mounted=host.isConnected,current=()=>host.firstElementChild===box&&(!mounted||host.isConnected);
  // Facts and validation projections are keyed by object identity. Give each draw fresh keys even
  // after in-place check or coverage edits, keeping the original rows for opening session details.
  const sideOf=(side:CompareSide)=>{
    const {data}=side,{workspace}=data,validation=workspace.validation;
    return {...side,data:{...data,workspace:{...workspace,validation:validation&&{...validation}}}};
  };
  const sides={mine:sideOf(i.mine),other:sideOf(i.other)};
  // A session drawn with both drafts' people opens as its own draft has it.
  const opened=(s:Row,side:'mine'|'other')=>{
    if(!current())return;
    const id=String(s.id),theirs=id.startsWith(THEIRS),find=(d:WorkspaceData)=>d.shifts.find(x=>String(x.id)===(theirs?id.slice(THEIRS.length):id));
    for(const d of theirs?[i.other.data]:side==='mine'?[i.mine.data,i.other.data]:[i.other.data]){const x=find(d);if(x){i.session(x,d);return;}}};
  compareLayout(box,{...sides,mode:i.state.mode,only:view.layers.onlyDiff,zone:i.zone,days:i.days,period:i.said,
    setMode:mode=>{if(!current())return;i.state.mode=mode;again();},
    setOnly:only=>{if(!current())return;i.change(v=>{v.layers.onlyDiff=only;});again({...view,layers:{...view.layers,onlyDiff:only}});},
    close:()=>{if(current())i.close();},open:i.openOther&&(()=>{if(current())i.openOther?.();}),merge:i.merge&&(()=>{if(current())i.merge?.();}),
    draw:(at,side,list,marks)=>{
      const own=sides[side].data,sessions=[...list],held=new Set<Row>(own.shifts),data=sessions.every(s=>held.has(s))?own:{...own,shifts:sessions as WorkspaceData['shifts']};
      if(view.layout==='grid'){weekOf(at,i,data,sessions,marks,key,s=>opened(s,side));return;}
      drawLayout(at,{...i,view,data,sessions,marks,legend:key,dims:i.dimsOf(own),
        open:(kind,id)=>{if(!current())return;const s=kind==='session'&&sessions.find(x=>String(x.id)===id);if(s)opened(s,side);else if(kind==='person')i.person(id);else if(kind==='day')i.go(id,'day');}});
    }},pair);
  keepFocus(host,()=>host.replaceChildren(box,key.root));
}
