/** What a settings page would save: each changed setting with its value before and after, for the save bar (their names)
 *  and the save dialog (the whole list). */
import {button,el,unsavedSettings} from './dom.js';

export interface Change{label:string;was:string;now:string}
type Input=HTMLInputElement|HTMLSelectElement|HTMLTextAreaElement;
const NAMED=3;
/** Names the changes on the save bar (dom.ts saveBar reads `data-changes`) and enables Save only while there are any.
 *  Their new values are kept too, to give back should the page have to go (dom.ts typedWords). */
export function sayChanges(save:HTMLButtonElement,changes:readonly Change[]){
  unsavedSettings.set(save,changes.filter(c=>c.label).map(c=>`${c.label}: ${c.now}`));
  const names=[...new Set(changes.map(c=>c.label).filter(Boolean))];
  save.dataset.changes=names.slice(0,NAMED).join(', ')+(names.length>NAMED?` and ${names.length-NAMED} more`:'');
  save.disabled=!changes.length;
}
/** "Swap offer open for: 7 days → 10 days", one line each, shown in the save dialog above the reason. */
export const settingDiff=(changes:readonly Change[])=>el('ul',{class:'dn-diff span-2'},...changes.map(c=>el('li',{},`${c.label}: `,el('del',{},c.was),' → ',el('ins',{},c.now))));

const isSwitch=(c:Input):c is HTMLInputElement=>c instanceof HTMLInputElement&&(c.type==='checkbox'||c.type==='radio');
/** A control's value in words. A secret is never written out. */
const said=(c:Input)=>isSwitch(c)?c.checked?'On':'Off':c instanceof HTMLSelectElement?c.selectedOptions[0]?.textContent||'None'
  :c.type==='password'?c.value?'New value':'Unchanged':c.value||'Empty';
const text=(n:Element|null|undefined)=>(n?.textContent||'').trim();
const labelOf=(c:Input)=>c.getAttribute('aria-label')||text(c.closest('label')?.querySelector('.check-text>span'))||text(c.labels?.[0])||text(c.closest('.field')?.querySelector('label'));
/** Compares a form's own fields with what they held when it was drawn. For pages whose fields are built elsewhere (the
 *  auto-schedule options): `roots` are all their panels, shown or not. */
export function fieldChanges(roots:readonly Element[]):()=>Change[]{
  // Settings panels keep their controls for the form's lifetime, including controls in hidden tabs. Cache the list so
  // every save-bar repaint reads values without walking every panel again.
  const fields=roots.flatMap(r=>[...r.querySelectorAll<Input>('input:not([type=search],[type=file]),select,textarea')]);
  const start=new Map(fields.map(c=>[c,said(c)]));
  return ()=>fields.flatMap(c=>{const was=start.get(c)??'Empty',now=said(c);
    // Of a set of radios only the one chosen speaks, for the whole set.
    if(isSwitch(c)&&c.type==='radio'){const set=c.closest('[role=radiogroup],fieldset');
      const before=[...start].find(([o,v])=>o!==c&&(o as HTMLInputElement).name===c.name&&v==='On');
      return c.checked&&was==='Off'?[{label:set?.getAttribute('aria-label')||text(set?.querySelector('legend'))||labelOf(c),was:before?text(before[0].closest('label')?.querySelector('strong'))||text(before[0].closest('label')):'None',now:text(c.closest('label')?.querySelector('strong'))||text(c.closest('label'))}]:[];}
    return was===now?[]:[{label:labelOf(c),was,now}];});
}
/** Says which of a built form's fields differ from their default, each with a way back. `fresh` is the same form built from
 *  the defaults, so its fields pair with the shown ones in order. Returns the check to run after a change. */
export function markDefaults(shown:readonly Element[],fresh:readonly Element[]):()=>void{
  const fields=(roots:readonly Element[])=>roots.flatMap(r=>[...r.querySelectorAll<Input>('.field :is(input,select)')]);
  const defaults=fields(fresh),marks=fields(shown).flatMap((c,i)=>{
    const d=defaults[i],box=c.closest<HTMLElement>('.field');if(!d||!box||labelOf(d)!==labelOf(c))return [];
    const back=button('Use default',()=>{c.value=d.value;c.dispatchEvent(new Event('input',{bubbles:true}));c.dispatchEvent(new Event('change',{bubbles:true}));c.focus();},'link-button',{'aria-label':`Use default for ${labelOf(c)}`});
    const line=el('p',{class:'set-default'},`Default: ${said(d)} `,back);
    // A field at its default says nothing: the line is only there while it differs.
    return [()=>{if(c.value===d.value)line.remove();else if(!line.parentElement)box.append(line);}];});
  const sync=()=>marks.forEach(m=>m());sync();return sync;
}
