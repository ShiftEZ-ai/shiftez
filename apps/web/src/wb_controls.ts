/** The controls of the view tabs, toolbar and settings: one look and one keyboard way for each kind of choice. They draw
 *  a value and report a change; whoever draws them again keeps the focus (dom.ts keepFocus reads `data-focus-key`). */
import {announce,COLOUR_NAMES,el,menu,popup,segmented,select,notify,type Child,type Choice} from './dom.js';
import {sessionChanged} from './api.js';
import {HUES,type Hue} from './wb_view.js';
import {ICON_CHOICES,wbIcon,type WbIcon} from './wb_icons.js';

type Press=(e:MouseEvent)=>unknown;
/** Runs what a press asks for; one that is refused says so in a message. */
export function attempt(run:()=>unknown){const r=run();if(r instanceof Promise)r.catch(e=>{if(!sessionChanged(e))notify((e as Error).message,'error',undefined,e);});}
const key=(name:string)=>({'data-focus-key':'wb:'+name});
/** An icon-only button, named and explained by `label`. */
export function wbIconButton(label:string,icon:WbIcon,press:Press,o:{size?:14|16|18;cls?:string;attrs?:Record<string,unknown>;why?:string}={}):HTMLButtonElement{
  const b=el('button',{type:'button',class:['wb-ib',o.cls].filter(Boolean).join(' '),'aria-label':label,'data-tip':o.why||label,...(o.why?{'aria-disabled':'true'}:{}),...key(label),...o.attrs},wbIcon(icon,o.size||16));
  b.addEventListener('click',e=>{if(!o.why)attempt(()=>press(e));});return b;}
/** A text button with an icon before it. */
export function wbButton(label:string,icon:WbIcon|null,press:Press,o:{kind?:'plain'|'primary'|'link'|'danger';attrs?:Record<string,unknown>}={}):HTMLButtonElement{
  const b=el('button',{type:'button',class:'wb-b '+(o.kind||'plain'),...key(label),...o.attrs},icon?wbIcon(icon,14):null,label);b.addEventListener('click',e=>attempt(()=>press(e)));return b;}

/** A row that opens a settings page: what it is and what it is set to now. */
export function settingsRow(label:string,icon:WbIcon,value:string,open:()=>void):HTMLButtonElement{
  const b=el('button',{type:'button',class:'wb-row',...key('row:'+label)},wbIcon(icon),el('span',{class:'wb-row-name'},label),value?el('em',{class:'truncate'},value):null,wbIcon('chevron-right',14));
  b.addEventListener('click',open);return b;}
/** A row that turns something on or off. */
export function toggleRow(label:string,icon:WbIcon|null,on:boolean,set:(on:boolean)=>void,o:{hint?:string;why?:string}={}):HTMLButtonElement{
  const b=el('button',{type:'button',class:'wb-row',role:'switch','aria-checked':String(on),...(o.why?{'aria-disabled':'true','data-tip':o.why}:{}),...key('toggle:'+label)},
    icon?wbIcon(icon):null,el('span',{class:'wb-row-name'},label),o.hint?el('em',{class:'truncate'},o.hint):null,el('i',{class:'wb-switch','aria-hidden':'true'}));
  b.addEventListener('click',()=>{if(!o.why)set(!on);});return b;}
/** Several on-or-off choices side by side. */
export function chipToggle(label:string,on:boolean,set:(on:boolean)=>void,o:{icon?:WbIcon;lead?:Child;why?:string}={}):HTMLButtonElement{
  const b=el('button',{type:'button',class:'wb-chip','aria-pressed':String(on),...(o.why?{'aria-disabled':'true','data-tip':o.why}:{}),...key('chip:'+label)},o.lead||(o.icon?wbIcon(o.icon,14):null),label);
  b.addEventListener('click',()=>{if(!o.why)set(!on);});return b;}
/** One of several choices, as chips. */
export function chipChoice<T extends string>(label:string,options:readonly [T,string,Child?,string?][],value:T,set:(v:T)=>void):HTMLElement{
  return el('div',{class:'wb-chips',role:'radiogroup',activation:'manual','aria-label':label},...options.map(([v,text,lead,why])=>{
    const b=el('button',{type:'button',class:'wb-chip',role:'radio','aria-checked':String(v===value),...(why?{'aria-disabled':'true','data-tip':why}:{}),...key(label+':'+v)},lead||null,text);
    b.addEventListener('click',()=>{if(!why&&v!==value)set(v);});return b;}));}
/** One of a few choices in one bar. */
export function segmentRow<T extends string>(label:string,options:readonly [T,string][],value:T,set:(v:T)=>void):HTMLElement{
  const s=segmented<T>(label,options.map(([v,t])=>[v,t]),value,set,{activation:'manual',cls:'wb-seg'});
  for(const b of s.querySelectorAll<HTMLElement>('[role=radio]'))b.dataset.focusKey=`wb:${label}:${b.dataset.value}`;return s;}
/** Pictures of what each choice looks like, with its name. */
export function tiles<T extends string>(label:string,options:readonly {key:T;label:string;icon:WbIcon;tip?:string;why?:string}[],value:T|null,pick:(key:T)=>void,o:{cls?:string;action?:boolean}={}):HTMLElement{
  return el('div',{class:'wb-tiles '+(o.cls||''),role:o.action?'group':'radiogroup',activation:'manual','aria-label':label},...options.map(x=>{
    const b=el('button',{type:'button',...(o.action?{}:{role:'radio','aria-checked':String(x.key===value)}),...(x.why?{'aria-disabled':'true'}:{}),...(x.why||x.tip?{'data-tip':x.why||x.tip}:{}),...key(label+':'+x.key)},wbIcon(x.icon,18),el('span',{},x.label));
    b.addEventListener('click',()=>{if(!x.why)pick(x.key);});return b;}));}
/** One of a longer list, in the shared picker: a held choice says why beside its name. */
export function selectRow(label:string,choices:readonly Choice[],value:string,set:(v:string)=>void,o:{hideLabel?:boolean}={}):HTMLElement{
  const f=select(label,choices.map(c=>c.value===value?{...c,disabled:false}:c),value,!choices.some(c=>c.value===''));
  f.input.classList.add('wb-select');f.input.dataset.focusKey='wb:select:'+label;f.input.addEventListener('change',()=>set(f.input.value));
  if(o.hideLabel){f.input.setAttribute('aria-label',label);return f.input;}
  f.wrap.classList.add('wb-field');return f.wrap;}
/** A size from a range. The page follows as it moves, a few times a second. */
export function sliderRow(label:string,o:{min:number;max:number;step?:number;value:number|null;/** What it is when not set. */auto?:string;unit?:string;/** Where the thumb rests while automatic. */from?:number},set:(v:number|null)=>void):HTMLElement{
  const rest=o.value??o.from??o.min,out=el('output',{class:'wb-num'}),input=el('input',{type:'range',min:o.min,max:o.max,step:o.step||1,value:rest,'aria-label':label,...key('slider:'+label)}) as HTMLInputElement;
  const say=(v:number|null)=>{const words=v===null?o.auto||'':`${v}${o.unit||''}`;out.textContent=words;input.setAttribute('aria-valuetext',words);
    input.style.setProperty('--wb-at',`${((Number(input.value)-o.min)/(o.max-o.min))*100}%`);};
  let wait=0;const send=()=>{wait=0;set(Number(input.value));};
  input.addEventListener('input',()=>{say(Number(input.value));wait||=window.setTimeout(send,120);});
  input.addEventListener('change',()=>{if(wait){clearTimeout(wait);send();}});
  say(o.value);
  const back=o.auto&&o.value!==null?wbIconButton(`${label}: back to ${o.auto.toLowerCase()}`,'rotate-ccw',()=>set(null),{size:14,cls:'small'}):null;
  return el('div',{class:'wb-slider'},el('span',{},label),input,out,back);}

/** A list to put in order: drag a handle, press it for Move up and Move down, or Alt and the arrow keys on it. */
export function dragList<K extends string>(label:string,items:readonly {key:K;name:string;row:Child[];off?:boolean;fixed?:boolean}[],move:(keys:K[])=>void):HTMLElement{
  const keys=items.map(x=>x.key),list=el('div',{class:'wb-order',role:'list','aria-label':label});
  const put=(k:K,to:number)=>{const free=items.filter(x=>!x.fixed).map(x=>x.key),from=keys.indexOf(k),at=Math.max(0,Math.min(to,free.length-1));if(at===from||from<0)return;
    const next=keys.filter(x=>x!==k);next.splice(at,0,k);announce(`${items[from].name} moved to position ${at+1} of ${free.length}.`,true);move(next);};
  let held:K|null=null;
  items.forEach((x,i)=>{
    const grip=x.fixed?el('span',{class:'wb-grip'}):el('button',{type:'button',class:'wb-grip',draggable:'true','aria-label':`Move ${x.name}`,'data-tip':'Drag, press, or Alt and arrows',...popup('menu'),'aria-keyshortcuts':'Alt+ArrowUp Alt+ArrowDown',...key('grip:'+label+':'+x.key)},wbIcon('grip-vertical',14));
    const row=el('div',{class:'wb-order-row'+(x.off?' off':''),role:'listitem'},grip,...x.row);
    if(!x.fixed){
      grip.addEventListener('click',()=>menu(grip,`Move ${x.name}`,[{label:'Move up',icon:'chevronUp',disabled:i===0,hint:i===0?'Already first':'',run:()=>put(x.key,i-1)},{label:'Move down',icon:'chevronDown',disabled:i===items.filter(y=>!y.fixed).length-1,hint:i===items.filter(y=>!y.fixed).length-1?'Already last':'',run:()=>put(x.key,i+1)}]));
      grip.addEventListener('keydown',e=>{if(e.altKey&&(e.key==='ArrowUp'||e.key==='ArrowDown')){e.preventDefault();put(x.key,i+(e.key==='ArrowUp'?-1:1));}});
      grip.addEventListener('dragstart',e=>{held=x.key;e.dataTransfer?.setData('text/plain',x.key);e.dataTransfer?.setDragImage(row,8,8);row.classList.add('held');});
      grip.addEventListener('dragend',()=>{held=null;list.querySelectorAll('.held,.over').forEach(n=>n.classList.remove('held','over'));});
      row.addEventListener('dragover',e=>{if(held===null||held===x.key)return;e.preventDefault();row.classList.add('over');});
      row.addEventListener('dragleave',()=>row.classList.remove('over'));
      row.addEventListener('drop',e=>{if(held===null)return;e.preventDefault();put(held,i);});
    }
    list.append(row);});
  return list;}
/** Shows or hides one row of a list. */
export const eyeButton=(name:string,on:boolean,set:(on:boolean)=>void,why?:string)=>wbIconButton(`${on?'Hide':'Show'} ${name}`,on?'eye':'eye-off',()=>set(!on),{size:14,cls:'small'+(on?'':' off'),why,attrs:{'data-focus-key':'wb:eye:'+name}});
/** The marks a value is shown with: its icon on its tint, or a plain dot of it. */
export const valueMark=(icon:WbIcon|null,hue:string)=>el('i',{class:`wb-mark duty-${hue}`+(icon?'':' dot'),'aria-hidden':'true'},icon?wbIcon(icon,14):null);

const HUE_NAMES:Record<Hue,string>={...COLOUR_NAMES,sky:COLOUR_NAMES.blue,green:'Green',brown:'Brown',magenta:'Magenta'};
export function colourPicker(label:string,value:string,set:(hue:Hue)=>void):HTMLElement{
  return el('div',{class:'wb-hues',role:'radiogroup',activation:'manual','aria-label':label},...HUES.map(h=>{const on=h===value||h==='sky'&&value==='blue';
    const b=el('button',{type:'button',role:'radio',class:'duty-'+h,'aria-checked':String(on),'aria-label':HUE_NAMES[h],'data-tip':HUE_NAMES[h],...key(label+':'+h)},on?wbIcon('check',12):null);
    b.addEventListener('click',()=>{if(!on)set(h);});return b;}));}
const words=(name:string)=>name.replace(/-/g,' ').replace(/ \d+$/,'');
export function iconPicker(label:string,value:string|null,set:(icon:WbIcon)=>void):HTMLElement{
  return el('div',{class:'wb-icons',role:'radiogroup',activation:'manual','aria-label':label},...ICON_CHOICES.map(n=>{
    const b=el('button',{type:'button',role:'radio','aria-checked':String(n===value),'aria-label':words(n),'data-tip':words(n),...key(label+':'+n)},wbIcon(n));
    b.addEventListener('click',()=>{if(n!==value)set(n);});return b;}));}
/** A heading inside a settings page, with what acts on all of it at its end. */
export const groupHead=(text:string,action?:Child)=>el('div',{class:'wb-head'},el('h3',{},text),action||null);
