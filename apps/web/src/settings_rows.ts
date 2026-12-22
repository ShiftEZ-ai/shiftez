/** One setting per row: its name and, where the effect is not obvious, one plain line on the left; its control with the
 *  unit on the right. A value that differs from the contract's default says so and can be put back. The words come from
 *  settings_defs.ts; a control only knows how to read, write and say its value. */
import {button,el,field,iconButton,multi,plural,probeValidity,select,type Choice} from './dom.js';
import {COVER_ALERT_LEAD_TIMES} from './generated.js';
import {defOf,same,type SettingDef,type Values} from './settings_defs.js';
import type {Change} from './settings_changes.js';

type Input=HTMLInputElement|HTMLSelectElement;
export interface SettingControl{node:HTMLElement;
  /** What carries the setting's name: a field label, else the group itself (aria-labelledby). */named:HTMLElement;label?:HTMLElement;
  inputs:()=>Input[];read:()=>unknown;write:(v:unknown)=>void;say:(v:unknown)=>string;valid:()=>boolean}
const changed=(input:Input)=>{input.dispatchEvent(new Event('input',{bubbles:true}));input.dispatchEvent(new Event('change',{bubbles:true}));};
const single=(f:{wrap:HTMLElement;input:Input},o:Pick<SettingControl,'read'|'say'>&{write?:(v:unknown)=>void}):SettingControl=>({
  node:f.wrap,named:f.input,label:f.wrap.querySelector('label')!,inputs:()=>[f.input],valid:()=>f.input.disabled||probeValidity(f.input),
  write:v=>{if(o.write)o.write(v);else f.input.value=String(v??'');changed(f.input);},...o});

export function textControl(d:SettingDef,value:unknown,o:Record<string,unknown>={}):SettingControl{
  const f=field(d.label,String(o.type||'text'),String(value??''),{required:true,...o});
  return single(f,{read:()=>f.input.value,say:v=>String(v||'Empty')});
}
/** A number and its unit; an optional one left empty reads as ''. */
export function numberControl(d:SettingDef,value:unknown,o:{min:number;max?:number;required?:boolean;disabled?:boolean;none?:string}):SettingControl{
  const {none='Not set',...rules}=o,f=field(d.label,'number',value===''||value==null?'':Number(value),{required:true,step:1,...rules,...(o.required===false?{placeholder:none}:{})});
  return single(f,{read:()=>f.input.value===''?'':Number(f.input.value),say:v=>v===''||v==null?none:`${v}${d.unit==='%'?'%':d.unit?' '+d.unit:''}`});
}
export function selectControl(d:SettingDef,value:unknown,choices:Choice[],o:{required?:boolean;empty?:string;disabled?:boolean}={}):SettingControl{
  const f=select(d.label,choices,String(value??''),o.required!==false,o.empty);if(o.disabled)f.input.disabled=true;
  return single(f,{read:()=>f.input.value,say:v=>choices.find(c=>c.value===v)?.label||(v?String(v):o.empty||'Not specified')});
}
export function switchControl(d:SettingDef,value:unknown,o:{disabled?:boolean}={}):SettingControl{
  const f=field(d.label,'checkbox','on',{class:'switch',checked:value===true,...(o.disabled?{disabled:true}:{})}),input=f.input as HTMLInputElement;
  return single(f,{read:()=>input.checked,write:v=>{input.checked=v===true;},say:v=>v?'On':'Off'});
}
/** A few choices shown at once, each on or off (weekdays, swap kinds). `short`: what a chip shows when its full name is
 *  long; it is still named in full. */
export function setControl(d:SettingDef,value:unknown,choices:Choice[],none:string,short?:(label:string)=>string):SettingControl{
  const m=multi(d.label,choices,value as string[],none);m.wrap.querySelector('legend')?.remove();m.wrap.classList.add('set-chips');
  const boxes=[...m.wrap.querySelectorAll<HTMLInputElement>('input[type=checkbox]')];
  if(short)for(const b of boxes){const name=choices.find(c=>c.value===b.value)!.label,text=b.closest('label')!.querySelector('.check-text>span')!;b.setAttribute('aria-label',name);text.textContent=short(name);}
  return {node:el('div',{class:'field'},m.wrap),named:m.wrap,inputs:()=>boxes,read:m.values,valid:()=>true,
    write:v=>{for(const b of boxes)b.checked=(v as string[]).includes(b.value);changed(boxes[0]);},
    say:v=>choices.filter(c=>(v as string[]).includes(c.value)).map(c=>c.label).join(', ')||none};
}
/** Lead times as a list to add to and take from, never a line of numbers to format by hand. */
export function leadTimesControl(value:unknown):SettingControl{
  const {min_hours,max_hours,max_count}=COVER_ALERT_LEAD_TIMES;
  let hours=[...value as number[]];
  const words=(h:number)=>`${plural(h,'hour')} before`,list=el('ul',{class:'set-leads'});
  const add=field('Add a lead time','number','',{min:min_hours,max:max_hours,step:1,placeholder:'Hours','aria-label':'Hours before the duty'}),input=add.input;
  add.wrap.querySelector('label')?.remove();
  const node=el('div',{class:'set-leads-box'});
  const moved=()=>{draw();node.dispatchEvent(new Event('change',{bubbles:true}));};
  const put=(byKey=false)=>{
    if(input.value==='')return;
    const h=Number(input.value);
    input.setCustomValidity(!Number.isInteger(h)||h<min_hours||h>max_hours?`Enter whole hours from ${min_hours} to ${max_hours}.`
      :hours.includes(h)?'Use each lead time once.':hours.length>=max_count?`Up to ${max_count} lead times.`:'');
    if(!input.reportValidity())return;
    hours=[...hours,h].sort((a,b)=>b-a);input.value='';moved();if(byKey)input.focus();
  };
  input.addEventListener('input',()=>input.setCustomValidity(''));
  // Typed and left without pressing Add still counts: nothing typed here is dropped quietly at Save.
  input.addEventListener('change',e=>{e.stopPropagation();put();});
  input.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();put(true);}});
  function draw(){list.replaceChildren(...hours.map(h=>{
    const remove=iconButton(`Remove ${words(h)}`,'close',()=>{hours=hours.filter(x=>x!==h);moved();(list.querySelector<HTMLElement>('button:not(:disabled)')||input).focus();},{class:'bare'});
    if(hours.length<2){remove.disabled=true;remove.dataset.tip='At least one lead time is needed.';}
    return el('li',{},el('span',{},words(h)),remove);}));}
  draw();
  node.append(list,el('div',{class:'set-leads-add'},add.wrap,button('Add',()=>put(true),'secondary small',{'aria-label':'Add lead time'})));
  node.setAttribute('role','group');
  return {node,named:node,inputs:()=>[input],read:()=>[...hours],write:v=>{hours=[...v as number[]].sort((a,b)=>b-a);moved();},
    say:v=>(v as number[]).map(words).join(', '),valid:()=>input.value===''||probeValidity(input)};
}

export interface RowOptions{/** Said instead of the setting's own line (what this department has set up). */line?:string;
  /** Why it cannot be changed here, always shown. */locked?:string;/** The default when the server says it, not the contract. */fallback?:unknown;
  /** Beside the line: where the next step is. */link?:Node|null}
export type SettingEntry=[key:string,control:SettingControl,options?:RowOptions];
let rowIds=0;
function row(key:string,d:SettingDef,c:SettingControl,o:RowOptions){
  const id=`set-${++rowIds}`,line=o.line??d.line,fallback='fallback' in o?o.fallback:d.fallback;
  const name=c.label||el('span',{},d.label);name.classList.add('set-name');if(!name.id)name.id=id+'-name';
  if(!c.label)c.named.setAttribute('aria-labelledby',name.id);
  const says=[d.unit&&c.label?el('span',{class:'set-unit',id:id+'-unit'},d.unit):null,line?el('p',{class:'set-line',id:id+'-line'},line):null,o.locked?el('p',{class:'set-line set-locked',id:id+'-why'},o.locked):null];
  const described=[c.named.getAttribute('aria-describedby'),...says.map(n=>n?.id)].filter(Boolean).join(' ');if(described)c.named.setAttribute('aria-describedby',described);
  const back=button('Use default',()=>{c.write(fallback);(c.inputs().find(i=>!i.disabled)||c.named).focus();},'link-button',{'aria-label':`Use default for ${d.label}`});
  const was=fallback===undefined?null:el('p',{class:'set-default',hidden:true},`Default: ${c.say(fallback)} `,o.locked?null:back);
  c.node.classList.add('set-control');if(says[0])c.named.after(says[0]);
  const node=el('div',{class:'set-row','data-setting':key},el('div',{class:'set-text'},name,says[1],says[2],o.link||null),el('div',{class:'set-side'},c.node,was));
  return {key,d,c,node,sync:(edited:boolean)=>{node.classList.toggle('edited',edited);if(was)was.hidden=same(c.read(),fallback);}};
}
/** A section's rows in groups. `values()` is `saved` with what the rows hold now; `changes()` names each difference. */
export function settingRows(kind:string,saved:Values,entries:readonly SettingEntry[]){
  const rows=entries.map(([key,c,o={}])=>row(key,defOf(kind,key),c,o)),groups=new Map<string,HTMLElement[]>();
  for(const r of rows)groups.set(r.d.group||'',[...(groups.get(r.d.group||'')||[]),r.node]);
  const node=el('div',{class:'set-groups'},...[...groups].map(([name,list])=>{const id=`set-group-${++rowIds}`;
    return name?el('section',{class:'set-group','aria-labelledby':id},el('h3',{id},name),el('div',{class:'set-card'},...list)):el('div',{class:'set-group'},el('div',{class:'set-card'},...list));}));
  // Compared with what each control read when it was drawn, so a value the control itself tidies is not a change.
  const start=Object.fromEntries(rows.map(r=>[r.key,r.c.read()]));
  const edited=(r:typeof rows[number])=>!same(r.c.read(),start[r.key]);
  const sync=()=>{for(const r of rows)r.sync(edited(r));};sync();
  return {node,sync,
    values:():Values=>({...saved,...Object.fromEntries(rows.filter(edited).map(r=>[r.key,r.c.read()]))}),
    changes:():Change[]=>rows.filter(edited).map(r=>({label:r.d.label,was:r.c.say(start[r.key]),now:r.c.say(r.c.read())})),
    /** The first wrong value is shown and focused; nothing is sent while there is one. */
    valid:()=>{const bad=rows.filter(r=>!r.c.valid());for(const r of bad)for(const i of r.c.inputs())if(!i.disabled)i.reportValidity();return !bad.length;}};
}
