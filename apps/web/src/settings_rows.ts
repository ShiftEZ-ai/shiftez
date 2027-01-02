/** One setting per row: its name and, where the effect is not obvious, one plain line on the left; its control with the
 *  unit on the right. A value that differs from the contract's default says so and can be put back. The words come from
 *  settings_defs.ts; a control only knows how to read, write and say its value. */
import {button,duration,durationField,el,field,helpButton,iconButton,multi,plural,probeValidity,select,type Choice,type DurationField} from './dom.js';
import {COVER_ALERT_LEAD_TIMES} from './generated.js';
import {defOf,same,type SettingDef,type Values} from './settings_defs.js';
import type {Change} from './settings_changes.js';
import {hoursShort} from './settings_visuals.js';
import type {Pair,Side} from './two_editors.js';

export interface Typed{start:Values;now:Values;unanswered?:string[];/** The words for each entry, for a setting that is gone when it is put back. */said:Record<string,[label:string,entry:string]>}
/** `asks`: what both changed. `lost`: a sentence for each entry that has no place any more. */
export interface PutBack{asks:Pair[];lost:string[]}

type Input=HTMLInputElement|HTMLSelectElement;
export interface SettingControl{node:HTMLElement;
  /** What carries the setting's name: a field label, else the group itself (aria-labelledby). */named:HTMLElement;label?:HTMLElement;
  /** It needs the row's whole width, under the name (cards to choose from). */wide?:boolean;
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
export function numberControl(d:SettingDef,value:unknown,o:{min:number;max?:number;step?:number|'any';required?:boolean;disabled?:boolean;none?:string}):SettingControl{
  const {none='Not set',...rules}=o,f=field(d.label,'number',value===''||value==null?'':Number(value),{required:true,step:1,...rules,...(o.required===false?{placeholder:none}:{})});
  return single(f,{read:()=>f.input.value===''?'':Number(f.input.value),say:v=>v===''||v==null?none:`${v}${d.unit==='%'?'%':d.unit&&!/^\d/.test(d.unit)?' '+d.unit:''}`});
}
/** A length of time typed in words ("15 min", "45 s"); read in the contract's unit. */
export function durationControl(d:SettingDef,value:number,f:{unit:'minutes'|'seconds';min:number|null;max:number|null}):SettingControl&{bound:DurationField['bound']}{
  const t=durationField(d.label,f.unit,value,f);t.input.classList.add('set-time');
  return {...single(t,{read:t.value,write:v=>t.set(Number(v)),say:v=>duration(Number(v)*(f.unit==='minutes'?60:1))}),bound:t.bound};
}
/** Several numbers that only mean something beside one another (Low, Medium, High, Critical). `name`: the full name of
 *  each for a screen reader; it holds the short label shown. */
export function numbersControl(_:SettingDef,value:Record<string,number>,parts:readonly {key:string;label:string;name:string}[],o:{min:number;max:number}):SettingControl{
  const fields=parts.map(p=>({p,f:field(p.label,'number',value[p.key]??0,{required:true,step:1,...o,'aria-label':p.name})})),node=el('div',{class:'set-numbers',role:'group'},...fields.map(x=>x.f.wrap));
  const inputs=fields.map(x=>x.f.input);
  return {node,named:node,inputs:()=>inputs,read:()=>Object.fromEntries(fields.map(x=>[x.p.key,Number(x.f.input.value)])),valid:()=>inputs.every(probeValidity),
    write:v=>{for(const x of fields)x.f.input.value=String((v as Record<string,number>)[x.p.key]);changed(inputs[0]);},
    say:v=>parts.map(p=>`${p.label} ${(v as Record<string,number>)[p.key]}`).join(', ')};
}
/** A choice whose consequences should be read before it is made: each option a card with what it leads to. */
export interface CardChoice{value:string;label:string;line:string;/** Shown in place of the line, which stays its description. */picture?:Node}
let cardSets=0;
export function cardChoices(choices:readonly CardChoice[],value:string,pick:(value:string)=>void){
  const name=`set-cards-${++cardSets}`;
  const cards=choices.map(c=>{const input=el('input',{type:'radio',name,value:c.value,checked:c.value===value,'aria-label':c.label,'aria-describedby':`${name}-${c.value}`}) as HTMLInputElement;
    input.addEventListener('change',()=>pick(c.value));
    return {input,node:el('label',{class:'set-card-choice'},input,el('span',{},el('strong',{},c.label),c.picture||null,el('small',{id:`${name}-${c.value}`,...(c.picture?{class:'sr-only'}:{})},c.line)))};});
  return {node:el('div',{class:'set-cards',role:'radiogroup'},...cards.map(c=>c.node)),inputs:cards.map(c=>c.input),
    chosen:()=>cards.find(c=>c.input.checked)?.input.value||'',set:(v:string)=>{for(const c of cards)c.input.checked=c.input.value===v;}};
}
export function choiceControl(_:SettingDef,value:unknown,choices:readonly CardChoice[]):SettingControl{
  const cards=cardChoices(choices,String(value),()=>{});
  return {node:cards.node,named:cards.node,wide:true,inputs:()=>cards.inputs,read:cards.chosen,valid:()=>true,
    write:v=>{cards.set(String(v));changed(cards.inputs.find(i=>i.checked)||cards.inputs[0]);},say:v=>choices.find(c=>c.value===v)?.label||String(v)};
}
export function selectControl(d:SettingDef,value:unknown,choices:Choice[],o:{required?:boolean;empty?:string;disabled?:boolean}={}):SettingControl{
  const f=select(d.label,choices,String(value??''),o.required!==false,o.empty);if(o.disabled)f.input.disabled=true;
  return single(f,{read:()=>f.input.value,say:v=>choices.find(c=>c.value===v)?.label||(v?String(v):o.empty||'Not specified')});
}
export function switchControl(d:SettingDef,value:unknown,o:{disabled?:boolean;labels?:readonly [string,string]}={}):SettingControl{
  const [on,off]=o.labels||['On','Off'];
  const f=field(d.label,'checkbox','on',{class:'switch',checked:value===true,...(o.disabled?{disabled:true}:{})}),input=f.input as HTMLInputElement;
  return single(f,{read:()=>input.checked,write:v=>{input.checked=v===true;changed(input);},say:v=>v?on:off});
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
/** Lead times as marks on a line that ends at the duty, to add to and take from; never numbers to format by hand. */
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
    return el('li',{},el('span',{'aria-hidden':'true'},hoursShort(h)),el('span',{class:'sr-only'},words(h)),remove);}));}
  draw();
  node.append(el('div',{class:'set-leads-line'},list,el('span',{class:'set-leads-end'},'Duty starts')),el('div',{class:'set-leads-add'},add.wrap,button('Add',()=>put(true),'secondary small',{'aria-label':'Add lead time'})));
  node.setAttribute('role','group');
  return {node,named:node,inputs:()=>[input],read:()=>[...hours],write:v=>{hours=[...v as number[]].sort((a,b)=>b-a);moved();},
    say:v=>(v as number[]).map(words).join(', '),valid:()=>input.value===''||probeValidity(input)};
}

export interface RowOptions{/** Said instead of the setting's own line (what this department has set up). */line?:string;
  /** Why it cannot be changed here, always shown. */locked?:string;/** The default when the server says it, not the contract. */fallback?:unknown;
  /** The default is itself one of the choices shown, by name: no line says it a second time. */shown?:boolean;
  /** Beside the line: where the next step is. */link?:Node|null}
export type SettingEntry=[key:string,control:SettingControl,options?:RowOptions];
let rowIds=0;
function row(key:string,d:SettingDef,c:SettingControl,o:RowOptions){
  const id=`set-${++rowIds}`,line=o.line??d.line,fallback='fallback' in o?o.fallback:d.fallback;
  const name=c.label||el('span',{},d.label);name.classList.add('set-name');if(!name.id)name.id=id+'-name';
  if(!c.label)c.named.setAttribute('aria-labelledby',name.id);
  // The short line is all that shows; the whole meaning is behind the "?", in the control's description and, at the moment
  // it matters, on screen while the setting is changed.
  const more=o.line===undefined&&d.more?el('p',{class:'set-line set-more',id:id+'-more',hidden:true},d.more):null;
  const says=[d.unit&&c.label?el('span',{class:'set-unit',id:id+'-unit'},d.unit):null,line?el('p',{class:'set-line',id:id+'-line'},line):null,o.locked?el('p',{class:'set-line set-locked',id:id+'-why'},o.locked):null];
  const described=[c.named.getAttribute('aria-describedby'),says[0]?.id,more?.id||says[1]?.id,says[2]?.id].filter(Boolean).join(' ');if(described)c.named.setAttribute('aria-describedby',described);
  const back=button('Use default',()=>{c.write(fallback);(c.inputs().find(i=>!i.disabled&&(i.type!=='radio'||(i as HTMLInputElement).checked))||c.named).focus();},'link-button',{'aria-label':`Use default for ${d.label}`});
  const was=fallback===undefined||o.shown?null:el('p',{class:'set-default',hidden:true},`Default: ${c.say(fallback)} `,o.locked?null:back);
  c.node.classList.add('set-control');if(says[0])c.named.after(says[0]);
  const node=el('div',{class:'set-row'+(c.wide?' set-wide':''),'data-setting':key},el('div',{class:'set-text'},name,more?helpButton(`About ${d.label}`,d.more!,'set-help'):null,says[1],more,says[2],o.link||null),el('div',{class:'set-side'},c.node,was));
  return {key,d,c,node,fallback,locked:!!o.locked,sync:(edited:boolean)=>{node.classList.toggle('edited',edited);if(more){more.hidden=!edited;if(says[1])says[1].hidden=edited;}if(was)was.hidden=same(c.read(),fallback);}};
}
/** A section's rows in groups. `values()` is `saved` with what the rows hold now; `changes()` names each difference.
 *  `leads`: under a group's heading, what its settings lead to. A page with tabs places each tab's groups (`panel`). */
export function settingRows(kind:string,saved:Values,entries:readonly SettingEntry[],leads:Record<string,Node>={}){
  const rows=entries.map(([key,c,o={}])=>row(key,defOf(kind,key),c,o)),panels=new Map<string,Map<string,HTMLElement[]>>();
  for(const {d,node,c} of rows){
    // A setting that only qualifies another sits in its row ("No inactivity limit" beside the limit).
    const host=d.joins&&rows.find(r=>r.key===d.joins);
    if(host){node.className='set-joined';c.node.append(node.querySelector('.set-name')!);node.replaceChildren(c.node);host.node.querySelector('.set-side')!.append(node);continue;}
    const tab=d.tab||'',name=d.group||'',groups=panels.get(tab)||new Map<string,HTMLElement[]>();
    panels.set(tab,groups.set(name,[...(groups.get(name)||[]),node]));}
  const panel=(tab='')=>el('div',{class:'set-groups'},...[...(panels.get(tab)||[])].map(([name,list])=>{const id=`set-group-${++rowIds}`;
    return name?el('section',{class:'set-group','aria-labelledby':id,'data-group':name},el('h3',{id},name),leads[name]||null,el('div',{class:'set-card'},...list)):el('div',{class:'set-group'},el('div',{class:'set-card'},...list));}));
  // Compared with what each control read when it was drawn, so a value the control itself tidies is not a change.
  const start=Object.fromEntries(rows.map(r=>[r.key,r.c.read()]));
  // Until answered, a comparison holds the typed values while the controls show the server's version.
  const pending=new Map<string,unknown>();
  const edited=(r:typeof rows[number])=>!same(r.c.read(),start[r.key]);
  const sync=()=>{for(const r of rows)r.sync(edited(r));};sync();
  return {panel,sync,
    values:():Values=>({...saved,...Object.fromEntries(rows.filter(edited).map(r=>[r.key,r.c.read()]))}),
    /** What was typed, and what each setting held before. */
    typed:():Typed=>{
      const mine=rows.filter(r=>pending.has(r.key)||edited(r));
      const now=Object.fromEntries(mine.map(r=>[r.key,edited(r)?r.c.read():pending.get(r.key)]));
      return {start,now,said:Object.fromEntries(mine.map(r=>[r.key,[r.d.label,r.c.say(now[r.key])]])),unanswered:[...pending.keys()]};},
    /** Puts back what was typed before a newer version was read. What both changed keeps the newer value and is asked
     *  about; an entry whose setting or choice is gone is named, never dropped without a word. */
    putBack:(k:Typed):PutBack=>{
      const lost=Object.keys(k.now).filter(key=>!rows.some(r=>r.key===key)).map(key=>`“${k.said[key][0]}” is no longer here; your entry “${k.said[key][1]}” was not saved.`);
      const mine=new Map<string,unknown>();  // what this person's version of each setting is
      for(const {key,c,d,locked} of rows){
        const theirs=c.read(),value=k.now[key],entry=k.said[key]?.[1];mine.set(key,theirs);
        if(!(key in k.now)){if(key in k.start)mine.set(key,k.start[key]);continue;}
        if(same(theirs,value))continue;
        if(locked){lost.push(`“${d.label}” can no longer be changed here; your entry “${entry}” was not saved.`);continue;}
        // Tried on the control: a list whose choice was removed meanwhile cannot hold it.
        c.write(value);const held=same(c.read(),value);c.write(theirs);
        if(held)mine.set(key,value);else lost.push(`“${d.label}” no longer offers your entry “${entry}”; it was not saved.`);}
      const subject=({d,key}:typeof rows[number])=>d.joins||d.with||key,asks:Pair[]=[];
      for(const name of new Set(rows.map(subject))){
        const part=rows.filter(r=>subject(r)===name).map(r=>({r,theirs:r.c.read(),mine:mine.get(r.key)})).filter(x=>!same(x.theirs,x.mine));
        if(!part.some(x=>x.r.key in k.now))continue;  // only the other person changed it
        const put=(side:Side)=>{for(const x of part){pending.delete(x.r.key);x.r.c.write(x[side]);}};
        if(part.every(x=>!k.unanswered?.includes(x.r.key)&&same(x.theirs,k.start[x.r.key]))){put('mine');continue;}
        for(const x of part)pending.set(x.r.key,x.mine);
        asks.push({lines:part.map(x=>({label:x.r.d.label,mine:k.said[x.r.key]?.[1]??x.r.c.say(x.mine),theirs:x.r.c.say(x.theirs)})),pick:put});}
      return {asks,lost};},
    changes:():Change[]=>rows.filter(edited).map(r=>({label:r.d.label,was:r.c.say(start[r.key]),now:r.c.say(r.c.read())})),
    /** Puts every setting that has one back to its default; nothing is saved. */
    reset:()=>{for(const r of rows)if(r.fallback!==undefined&&!same(r.c.read(),r.fallback))r.c.write(r.fallback);},
    /** Every wrong value says so and the first is focused, its tab opened; nothing is sent while there is one. */
    valid:(open?:(tab:string)=>void)=>{const bad=rows.filter(r=>!r.c.valid()),first=bad[0];if(!first)return true;
      open?.(first.d.tab||'');
      const wrong=(r:typeof first)=>r.c.inputs().filter(i=>!i.disabled&&!i.validity.valid);
      for(const r of bad)for(const i of wrong(r))if(i.isConnected)i.checkValidity();
      wrong(first)[0]?.reportValidity();return false;}};
}
