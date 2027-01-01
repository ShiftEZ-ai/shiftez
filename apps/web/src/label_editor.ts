/** Shared reorderable-row and Person label editor components, split from view_settings.ts so Configuration › Names & codes
 *  and Rules view settings never pull in Schedule renderers (planner_week.ts). */
import {announce,el,icon,iconButton,select} from './dom.js';
import {LABEL_HONORIFIC_MODES,LABEL_PART_DEFINITIONS,LABEL_PARTS,LABEL_SEPARATORS,type PersonLabel} from './generated.js';
import type {LabelPart} from './person_label.js';
import {segment} from './segment.js';

/** Selector for the control on moved row `k` that keeps focus after a redraw.
 *  When moving via an up/down button that hits the boundary (becomes disabled), falls back to the opposite direction
 *  button if enabled, else the row's drag handle. */
export function orderFocusSelector(k:string,via:'grip'|-1|1,canUp:boolean,canDown:boolean):string{
  if(via===-1)return canUp?`[data-part="${k}"] [data-move="-1"]`:canDown?`[data-part="${k}"] [data-move="1"]`:`[data-part="${k}"] .grip`;
  if(via===1)return canDown?`[data-part="${k}"] [data-move="1"]`:canUp?`[data-part="${k}"] [data-move="-1"]`:`[data-part="${k}"] .grip`;
  return `[data-part="${k}"] .grip`;
}
/** Rows that can be shown or hidden and put in order: a drag handle (Alt+↑/↓ on it), the name with an example, an
 *  optional control (a property's form), single-tap Move up / Move down buttons (WCAG 2.2 SC 2.5.7) and the eye.
 *  Person label parts, card properties, tag priority and totals use it. */
export function orderRows<K extends string>(b:HTMLElement,order:K[],o:{on:(k:K)=>boolean;name:(k:K)=>string;/** What it looks like, beneath its name; null where a live preview shows it. */example:(k:K)=>string|null;locked:(k:K)=>boolean;
  move:(k:K,to:number,focus:string)=>void;toggle:(k:K)=>void;control?:(k:K)=>HTMLElement|null;dot?:(k:K)=>string|null;
  bounds?:(k:K)=>[number,number]|null}){
  const spanOf=(k:K):[number,number]|null=>o.bounds?o.bounds(k):(order.length>1?[0,order.length-1]:null);
  const doMove=(k:K,to:number,via:'grip'|-1|1)=>{
    const from=order.indexOf(k),span=spanOf(k);
    if(from<0||!span||span[1]<=span[0])return;
    const at=Math.max(span[0],Math.min(to,span[1]));
    if(at===from)return;
    const label=o.name(k),pos=at-span[0]+1,total=span[1]-span[0]+1;
    announce(`${label} moved ${at<from?'up':'down'} to position ${pos} of ${total}.`,true);
    o.move(k,at,orderFocusSelector(k,via,at>span[0],at<span[1]));
  };
  for(const [i,k] of order.entries()){
    const on=o.on(k),label=o.name(k),span=spanOf(k),movable=!!span&&span[1]>span[0];
    const grip=el('button',{type:'button',class:'icon-button bare grip','aria-label':`Move ${label}`,'data-tip':'Drag, or Alt+↑/↓',draggable:String(movable),'aria-keyshortcuts':'Alt+ArrowUp Alt+ArrowDown'},icon('menu')) as HTMLButtonElement;
    grip.disabled=!movable;
    grip.addEventListener('keydown',e=>{if(e.altKey&&(e.key==='ArrowUp'||e.key==='ArrowDown')){e.preventDefault();doMove(k,i+(e.key==='ArrowUp'?-1:1),'grip');}});
    grip.addEventListener('dragstart',e=>{if(movable)e.dataTransfer?.setData('text/plain',k);else e.preventDefault();});
    const moves=movable?el('span',{class:'dt-sort-moves vs-moves'},
      iconButton(`Move ${label} up`,'chevronUp',()=>doMove(k,i-1,-1),{class:'bare','data-move':'-1',disabled:i<=span![0]}),
      iconButton(`Move ${label} down`,'chevronDown',()=>doMove(k,i+1,1),{class:'bare','data-move':'1',disabled:i>=span![1]})):null;
    const eye=el('button',{type:'button',class:'icon-button bare vs-eye','aria-pressed':String(on),'aria-label':(on?'Hide ':'Show ')+label},icon(on?'eye':'eyeOff')) as HTMLButtonElement;
    eye.disabled=o.locked(k);
    eye.addEventListener('click',()=>o.toggle(k));
    const hue=o.dot?.(k),text=el('span',{class:'vs-prop-label'},hue?el('span',{},el('span',{class:`person-dot duty-${hue}`,'aria-hidden':'true'}),label):label,o.example(k)===null?null:el('small',{},o.example(k)||'—'));
    const item=el('div',{class:'vs-prop'+(on?'':' off'),'data-part':k},grip,text,o.control?.(k)||'',moves,eye);
    item.addEventListener('dragover',e=>e.preventDefault());
    item.addEventListener('drop',e=>{e.preventDefault();const from=e.dataTransfer?.getData('text/plain') as K;if(from&&from!==k&&order.includes(from))doMove(from,i,'grip');});
    b.append(item);
  }
}
const moved=<K,>(order:K[],k:K,to:number)=>{const list=order.filter(x=>x!==k);list.splice(Math.max(0,Math.min(to,list.length)),0,k);return list;};
/** The Person label editor reviewed, one component for a view's Person label page and the department's
 *  default (Configuration › Names & codes): a preview, the name format (the contract's name parts), what is added before
 *  or after the name (its tokens and the title, in order), and the separator. `set` redraws; `focus` names what to focus. */
export function labelBody(b:HTMLElement,o:{value:()=>PersonLabel;set:(label:PersonLabel,focus:string)=>void;part:(part:LabelPart,label:PersonLabel)=>string;preview:(label:PersonLabel)=>string}){
  const now=o.value(),defs=LABEL_PART_DEFINITIONS as Record<LabelPart,{label:string;role:string}>,isName=(p:LabelPart)=>defs[p].role==='name';
  const name=now.parts.find(isName),at=name?now.parts.indexOf(name):-1;
  const before=now.parts.filter((p,i)=>!isName(p)&&i<at),after=now.parts.filter((p,i)=>!isName(p)&&i>at);
  const compose=(bef:LabelPart[],nm:LabelPart|undefined,aft:LabelPart[])=>[...bef,...(nm?[nm]:[]),...aft];
  const set=(next:Partial<PersonLabel>,focus='')=>o.set({...now,...next},focus);
  b.append(el('div',{class:'vs-preview','aria-label':'Preview'},el('small',{},'Preview'),el('span',{class:'pchip duty-teal'},el('span',{class:'pchip-name'},o.preview(now)))));
  // A label shows at least one part: "No name" only while something else is added.
  const names:[string,string][]=[...LABEL_PARTS.filter(isName).map(p=>[p,defs[p].label] as [string,string]),...(before.length+after.length?[['','No name'] as [string,string]]:[])];
  b.append(...segment('Name',names,name||'',k=>set({parts:compose(before,(k||undefined) as LabelPart|undefined,after)},'[role=radiogroup][aria-label="Name"] [aria-checked=true]')));
  const tokens=[...before,...after],rows:string[]=[...(now.honorific==='none'?[]:['title']),...tokens];
  if(rows.length)b.append(el('div',{class:'dt-pop-label'},'Added to the name'));
  const titleOffset=rows[0]==='title'?1:0;
  orderRows(b,rows,{on:()=>true,name:k=>k==='title'?'Title':defs[k as LabelPart].label,
    example:k=>k==='title'?LABEL_HONORIFIC_MODES.dr:o.part(k as LabelPart,now),locked:k=>k!=='title'&&now.parts.length===1,
    bounds:k=>{if(k==='title')return null;
      if(before.includes(k as LabelPart))return before.length>1?[titleOffset,titleOffset+before.length-1]:null;
      return after.length>1?[titleOffset+before.length,rows.length-1]:null;},
    move:(k,to,focus)=>{if(k==='title')return;const list=moved(tokens,k as LabelPart,to-titleOffset);
      set({parts:compose(list.filter(x=>before.includes(x)),name,list.filter(x=>after.includes(x)))},focus);},
    toggle:k=>k==='title'?set({honorific:'none'}):set({parts:now.parts.filter(x=>x!==k)}),
    control:k=>{if(k==='title'||!name)return null;const part=k as LabelPart,where=before.includes(part)?'before':'after';
      const f=select(`Place ${defs[part].label}`,[{value:'before',label:'Before'},{value:'after',label:'After'}],where);f.input.classList.add('vs-as');f.wrap.classList.add('vs-as-field');
      f.input.addEventListener('change',()=>{
        set({parts:f.input.value==='before'?compose([...before.filter(x=>x!==part),part],name,after.filter(x=>x!==part)):compose(before.filter(x=>x!==part),name,[...after.filter(x=>x!==part),part])},`[data-part="${k}"] select`);});return f.wrap;}});
  const hidden=[...(now.honorific==='none'?[{value:'title',label:'Title'}]:[]),...LABEL_PARTS.filter(p=>!isName(p)&&!now.parts.includes(p)).map(p=>({value:p,label:defs[p].label}))];
  if(hidden.length){const add=select('Add to the name',[{value:'',label:'Add to the name'},...hidden],'');
    add.input.addEventListener('change',()=>{const k=add.input.value;if(!k)return;
      if(k==='title')set({honorific:'dr'},'[data-part="title"] .vs-eye');else set({parts:compose(before,name,[...after,k as LabelPart])},`[data-part="${k}"] .vs-eye`);});
    b.append(el('div',{class:'vs-fields'},add.wrap));}
  const sep=select('Separator',Object.entries(LABEL_SEPARATORS).map(([value,d])=>({value,label:d.label})),now.separator||'dot');
  sep.input.addEventListener('change',()=>set({separator:sep.input.value as PersonLabel['separator']},'select[name=Separator]'));
  b.append(el('div',{class:'vs-fields'},sep.wrap));
}
