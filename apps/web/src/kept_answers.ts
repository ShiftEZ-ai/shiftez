/** What was entered in Submit, Approve or Publish when that window closes for another one (the Fix list, Compare, Add
 *  session): kept for the signed-in person in this tab, and given back when the same window opens again. A control takes
 *  part by its `data-answer`, the name of what it answers (the note, the reason for one gap, the decision on one item). */
import {onSessionReset} from './api.js';
import {closeDialog} from './dom.js';

type Answers={/** What they were given for: the rota's revision, its check and the list shown. */given:string;by:Map<string,string|boolean>};
const answersCache=new Map<string,Answers>();
onSessionReset(()=>answersCache.clear());

const controls=(dialog:HTMLElement)=>[...dialog.querySelectorAll<HTMLInputElement>('[data-answer]')];
const isButton=(n:HTMLElement)=>n.tagName==='BUTTON',ticks=(n:HTMLInputElement)=>n.type==='checkbox'||n.type==='radio';
const answer=(n:HTMLInputElement)=>isButton(n)?n.getAttribute('aria-pressed')==='true':ticks(n)?n.checked:n.value;

/** Closes the window for the one it opens; nothing is asked, as nothing is lost. */
export function closeKeeping(form:HTMLElement,key:string,given:string){
  const dialog=form.closest('dialog');if(!dialog)return;
  // With the words this window had no field for (giveBack).
  answersCache.set(key,{given,by:new Map([...(answersCache.get(key)?.by||[]),...controls(dialog).map(n=>[n.dataset.answer!,answer(n)] as const)])});
  closeDialog(dialog);
}
/** Puts them back in the window opened again, where they are unsaved as before. Written words always come back; those
 *  whose question is not asked now (a gap that cannot be acknowledged hides them all) wait for the next window, until the
 *  person discards or sends what is here. A tick, a press or a choice is a decision about what was shown: it comes back
 *  only for the very same, and is otherwise asked again. */
export function giveBack(form:HTMLElement,key:string,given:string){
  const held=answersCache.get(key),dialog=form.closest('dialog');if(!held||!dialog)return;
  const all=controls(dialog),here=new Set(all.map(n=>n.dataset.answer)),absent=[...held.by].filter(([name,was])=>typeof was==='string'&&was&&!here.has(name));
  answersCache.delete(key);
  if(absent.length){
    answersCache.set(key,{given:'',by:new Map(absent)});
    dialog.addEventListener('rota-discarded',e=>{if(e.target===dialog)answersCache.delete(key);});
    form.addEventListener('rota-form-saved',()=>answersCache.delete(key));
  }
  const at=document.activeElement as HTMLElement|null,same=held.given===given;let back=false;
  // Fields first: a date put back chooses its own option, so what was chosen comes last.
  for(const n of all.sort((a,b)=>Number(ticks(a))-Number(ticks(b)))){
    if(!same&&n.tagName!=='TEXTAREA')continue;
    const was=held.by.get(n.dataset.answer!);
    if(was===undefined||was===answer(n)||n.disabled||was===false&&n.type!=='checkbox')continue;
    if(n.tagName==='SELECT'&&![...(n as unknown as HTMLSelectElement).options].some(o=>o.value===was))continue;  // that choice is gone
    back=true;
    if(isButton(n)){n.click();continue;}
    if(typeof was==='boolean')n.checked=was;else n.value=was;
    for(const type of ['input','change'])n.dispatchEvent(new Event(type,{bubbles:true}));
  }
  if(back)at?.focus?.();
}
